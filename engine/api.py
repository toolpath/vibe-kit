"""A minimal client for the Toolpath Engine API, standard library only (Python 3.9+).

Started from a copy of toolpath/f360-experiments, addin/ToolpathAddIn/toolpath_api.py
(main @ 666be90), and extended with query parameters, an Idempotency-Key, binary reads, feature
datasheets, and waiting for a job on its event stream (GET /v1/jobs/{id}/events) rather than by
polling.

The key comes from TOOLPATH_API_KEY, or the file named by TOOLPATH_API_KEY_FILE; the base URL from
TOOLPATH_API_URL. The key is sent only in the Authorization header and never appears in a message.
"""

from __future__ import annotations

import gzip
import json
import os
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from typing import Any, Callable, Dict, Iterator, Optional

Json = Dict[str, Any]

DEFAULT_URL = "https://api.toolpath.com"
FINAL = ("succeeded", "failed")
# Waits between event streams when one is lost; the last repeats (the SDKs' `reconnect: true`).
RECONNECT_DELAYS_S = (1, 2, 4, 8)
# Reconnecting gives up once streams have failed for this long without a job event.
GIVE_UP_S = 600


class ApiError(Exception):
    def __init__(self, message: str, status: Optional[int] = None) -> None:
        super().__init__(message)
        # The HTTP status, where the API answered with one.
        self.status = status


class MissingKey(ApiError):
    """No API key in the environment."""


class JobFailed(ApiError):
    """A job that ended `failed`; `job` is the job as the API last served it."""

    def __init__(self, job: Json) -> None:
        super().__init__(f"job {job.get('jobUuid')} failed: {job.get('error')}")
        self.job = job


def api_key() -> str:
    """The key from TOOLPATH_API_KEY, else from the file TOOLPATH_API_KEY_FILE names."""
    key = os.environ.get("TOOLPATH_API_KEY", "").strip()
    if key:
        return key
    path = os.environ.get("TOOLPATH_API_KEY_FILE", "").strip()
    if path:
        try:
            with open(os.path.expanduser(path), encoding="utf-8") as f:
                key = f.read().strip()
        except OSError as e:
            raise MissingKey(f"cannot read TOOLPATH_API_KEY_FILE: {e.strerror}") from None
        if key:
            return key
        raise MissingKey("TOOLPATH_API_KEY_FILE names an empty file")
    raise MissingKey("no API key: set TOOLPATH_API_KEY, or TOOLPATH_API_KEY_FILE to a file holding it")


class Client:
    def __init__(self, api_key: str, base_url: Optional[str] = None) -> None:
        self.api_key = api_key
        self.base_url = (base_url or os.environ.get("TOOLPATH_API_URL") or DEFAULT_URL).rstrip("/")

    def _open(
        self,
        method: str,
        path: str,
        body: Optional[Json] = None,
        query: Optional[Dict[str, str]] = None,
        idempotency_key: Optional[str] = None,
        timeout: float = 60,
    ) -> Any:
        """The open response to an API request; an HTTP error becomes an ApiError."""
        headers = {"Authorization": f"Bearer {self.api_key}"}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        url = f"{self.base_url}/v1{path}"
        if query:
            url += "?" + urllib.parse.urlencode(query)
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            return urllib.request.urlopen(req, timeout=timeout)
        except urllib.error.HTTPError as e:
            raise ApiError(f"{method} {path}: {e.code} {problem(e)}", e.code) from None
        except urllib.error.URLError as e:
            raise ApiError(f"{method} {path}: {e.reason}") from None

    def _json(self, method: str, path: str, body: Optional[Json] = None, **kw: Any) -> Json:
        with self._open(method, path, body, **kw) as r:
            return json.load(r)

    def _bytes(self, path: str, **kw: Any) -> bytes:
        with self._open("GET", path, **kw) as r:
            return r.read()

    def _upload(self, collection: str, path: str) -> Json:
        """Create one of `collection` from the file at `path` and upload it; returns what the API
        answered with, the new one's id among it."""
        created = self._json("POST", f"/{collection}", query={"filename": os.path.basename(path)})
        with open(path, "rb") as f:
            req = urllib.request.Request(created["uploadUrl"], data=f.read(), method="PUT")
        try:
            urllib.request.urlopen(req, timeout=300).close()
        except urllib.error.HTTPError as e:
            raise ApiError(f"upload: {e.code} {e.reason}", e.code) from None
        return created

    def upload_part(self, path: str) -> str:
        """Create a part from a CAD file and upload its source; returns the part id. The file's
        extension tells the API which reader to use."""
        return self._upload("parts", path)["partId"]

    def upload_tool_library(self, path: str) -> str:
        """Upload a Fusion tool library, the JSON Fusion writes for one; returns its id, which a
        tool crib names it by. Nothing reads it until a job does."""
        return self._upload("tool-libraries", path)["toolLibraryId"]

    def analyze(
        self, part_id: str, feature_details: bool = True, idempotency_key: Optional[str] = None,
        directions: Optional[list] = None, max_tilt_deg: Optional[float] = None,
    ) -> Json:
        """Queue analysis of the part, with feature datasheets when `feature_details`; returns
        `{jobId, partId, status}`. `directions` (unit `{x, y, z}`) are added to the part for good:
        it is analyzed from them from now on, and a plan can state a setup in one. `max_tilt_deg`
        (0 to 180, 0 clears it) is kept on the part too: the analysis also lists the directions a
        machine tilting that far reaches (`tiltDirections`) and their features."""
        query = {"featureDetails": "true" if feature_details else "false"}
        body: Json = {"directions": directions} if directions else {}
        if max_tilt_deg is not None:
            body["maxTiltDeg"] = max_tilt_deg
        return self._json("PATCH", f"/parts/{part_id}", body, query=query, idempotency_key=idempotency_key)

    def part(self, part_id: str, job_id: Optional[str] = None) -> Json:
        """The part as its latest analysis (or the one `job_id` names) read it, with fresh URLs."""
        return self._json("GET", f"/parts/{part_id}", query={"jobId": job_id} if job_id else None)

    def features(self, part_id: str, ids: list[str]) -> Json:
        """Datasheets for at most 50 feature ids: `{datasheets, notFound}`."""
        return self._json("GET", f"/parts/{part_id}/features", query={"ids": ",".join(ids)})

    def thumbnail(self, part_id: str, job_id: Optional[str] = None) -> bytes:
        """The part's PNG thumbnail."""
        return self._bytes(f"/parts/{part_id}/thumbnail", query={"jobId": job_id} if job_id else None)

    def calculate_toolpaths(self, part_id: str, request: Json, idempotency_key: Optional[str] = None) -> Json:
        """Plan the part and calculate its toolpaths; returns `{jobId, partId, planId, ...}`."""
        return self._json("POST", f"/parts/{part_id}/toolpaths", request, idempotency_key=idempotency_key)

    def create_plan(self, part_id: str, request: Json, idempotency_key: Optional[str] = None) -> Json:
        """Plan the part without calculating toolpaths; returns `{jobId, partId, planId, ...}`."""
        return self._json("POST", f"/parts/{part_id}/plans", request, idempotency_key=idempotency_key)

    def calculate_plan_toolpaths(self, plan_id: str, idempotency_key: Optional[str] = None) -> Json:
        """Calculate the toolpaths of a plan as it stands, with its own material, crib, machine
        and stock; returns `{jobId, partId, planId, ...}`."""
        return self._json("POST", f"/plans/{plan_id}/toolpaths", {}, idempotency_key=idempotency_key)

    def plan(self, plan_id: str) -> Json:
        """The plan: its setups, their actions, and its `issues`, how it falls short."""
        return self._json("GET", f"/plans/{plan_id}")

    def machining_time(self, plan_id: str) -> Json:
        return self._json("GET", f"/plans/{plan_id}/machining-time")

    def toolpaths(self, plan_id: str) -> Json:
        """The plan's toolpaths, with fresh links to its CAM export and initial stock."""
        return self._json("GET", f"/plans/{plan_id}/toolpaths")

    def job(self, job_id: str) -> Json:
        """The job as it stands: `{status, progress, error, ...}`, `succeeded` and `failed` final."""
        return self._json("GET", f"/jobs/{job_id}")

    def _events(self, job_id: str) -> Iterator[Json]:
        """The jobs one event stream sends, until it closes."""
        with self._open("GET", f"/jobs/{job_id}/events", timeout=60) as r:
            event, data = "message", []
            for raw in r:
                line = raw.decode("utf-8").rstrip("\r\n")
                if not line:
                    if event == "job" and data:
                        yield json.loads("\n".join(data))
                    event, data = "message", []
                elif line.startswith(":"):
                    continue
                else:
                    field, _, value = line.partition(":")
                    value = value[1:] if value.startswith(" ") else value
                    if field == "event":
                        event = value
                    elif field == "data":
                        data.append(value)

    def wait_for_job(self, job_id: str, on_update: Callable[[Json], None] = lambda job: None) -> Json:
        """Wait for a job on its event stream; returns it once succeeded, raises JobFailed once
        failed. A lost stream is opened again after a look at the job, as the docs advise; a
        refused key or a job the key cannot reach ends the wait."""
        attempt, lost_since = 0, time.monotonic()
        while True:
            try:
                for job in self._events(job_id):
                    attempt, lost_since = 0, time.monotonic()
                    on_update(job)
                    if job["status"] in FINAL:
                        return settled(job)
            except JobFailed:
                raise  # the job's own failure, not a lost stream: JobFailed is an ApiError too
            except ApiError as e:
                if e.status is not None and e.status != 429 and e.status < 500:
                    raise
            except OSError:
                pass  # a dropped or timed-out connection: look, then open another stream
            try:
                job = self.job(job_id)
                if job["status"] in FINAL:
                    return settled(job)
            except JobFailed:
                raise
            except ApiError as e:
                if e.status is not None and e.status != 429 and e.status < 500:
                    raise
            if time.monotonic() - lost_since > GIVE_UP_S:
                raise ApiError(f"job {job_id}: its event stream kept failing for {GIVE_UP_S} s")
            time.sleep(RECONNECT_DELAYS_S[min(attempt, len(RECONNECT_DELAYS_S) - 1)])
            attempt += 1


def settled(job: Json) -> Json:
    if job["status"] == "failed":
        raise JobFailed(job)
    return job


def problem(e: urllib.error.HTTPError) -> str:
    """The detail of an RFC 9457 problem response, or its raw body."""
    body = e.read().decode(errors="replace")
    try:
        p = json.loads(body)
        return p.get("detail") or p.get("title") or body
    except ValueError:
        return body or str(e.reason)


def download(url: str, path: str) -> None:
    """A presigned file, which needs no key, saved to `path` whole or not at all: a connection
    closed early leaves a short file without an error, so its length is checked. One served with
    `Content-Encoding: gzip` (or x-gzip), which urllib leaves encoded, is saved decoded; one that
    does not decode is an ApiError. Errors name the file, not the signed URL."""
    part = path + ".part"
    name = os.path.basename(path)
    try:
        with urllib.request.urlopen(url, timeout=300) as r, open(part, "wb") as f:
            shutil.copyfileobj(r, f)
            expected = r.headers.get("Content-Length")
            gzipped = (r.headers.get("Content-Encoding") or "").strip().lower() in ("gzip", "x-gzip")
            written = f.tell()
    except urllib.error.HTTPError as e:
        raise ApiError(f"download {name}: {e.code} {e.reason}", e.code) from None
    except urllib.error.URLError as e:
        raise ApiError(f"download {name}: {e.reason}") from None
    if expected is not None and int(expected) != written:
        os.remove(part)
        raise OSError(f"download {name} stopped at {written} of {expected} bytes")
    if gzipped:
        encoded = part + ".gz"
        os.replace(part, encoded)
        try:
            with gzip.open(encoded) as src, open(part, "wb") as f:
                shutil.copyfileobj(src, f)
        except (OSError, EOFError, zlib.error) as e:
            if os.path.exists(part):
                os.remove(part)
            raise ApiError(f"download {name}: does not decode as gzip: {e}") from None
        finally:
            os.remove(encoded)
    os.replace(part, path)


def progress(job: Json) -> None:
    """Report a job event on stderr."""
    print(f"job {job.get('jobUuid')}: {job.get('status')} {job.get('progress') or ''}".rstrip(), file=sys.stderr)
