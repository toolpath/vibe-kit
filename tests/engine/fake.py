"""A small in-process fake of the Engine routes the kit uses.

It is an ``httpx.MockTransport`` handler, injected through the private
``Engine.open(_transport=...)`` hook. All data is synthetic.
"""

from __future__ import annotations

import json
import uuid
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import httpx

from camkit.ids import FeatureId, FeatureTag

ORG_ID = "00000000-0000-4000-8000-0000000000a1"
KEY_ID = "00000000-0000-4000-8000-0000000000b2"
API_KEY = "tp_test_secret_key_123456"
UPLOAD_HOST = "uploads.example.test"
DOWNLOAD_HOST = "downloads.example.test"
KERNEL = "0.42.0"
PREPARATION = "abc123"
TOP = {"x": 0.0, "y": 0.0, "z": 1.0}
SIDE = {"x": 1.0, "y": 0.0, "z": 0.0}
BOTTOM = {"x": 0.0, "y": 0.0, "z": -1.0}
FRONT = {"x": 0.0, "y": -1.0, "z": 0.0}
"""Found on the part but not a candidate until added."""
NOW = "2026-11-27T00:00:00+00:00"


class Crash(BaseException):
    """Simulates the client process dying mid-request."""


type Step = httpx.Response | BaseException | Callable[[httpx.Request], httpx.Response]


@dataclass
class Seen:
    route: str
    method: str
    path: str
    query: dict[str, str]
    headers: httpx.Headers
    body: bytes

    def json(self) -> object:
        return json.loads(self.body)


def feature_id(i: int) -> FeatureId:
    return FeatureId(str(uuid.UUID(int=0xF0000000_0000_4000_8000_000000000000 + i)))


def feature_tag(i: int) -> FeatureTag:
    return FeatureTag(f"{i + 1:04x}")


def problem(status: int, code: str, title: str = "Problem") -> httpx.Response:
    return httpx.Response(
        status,
        json={"type": "about:blank", "title": title, "status": status, "code": code},
        headers={"content-type": "application/problem+json"},
    )


def hole_datasheet(i: int) -> dict[str, object]:
    return {
        "featureType": "BlindHole",
        "zMin": -8.0,
        "zMax": 0.0,
        "extendedZMin": -8.0,
        "extendedZMax": 0.0,
        "reachCurve": {"horizontalOffset": [], "verticalOffset": []},
        "axialStockToLeave": 0.0,
        "radialStockToLeave": 0.0,
        "toleranceBand": {"atolIgnore": 0.0, "atolDeviate": 0.01, "atolMax": 0.05},
        "hasFloor": True,
        "hasWall": True,
        "projectedFloorArea": 12.5,
        "projectedWallArea": 100.0,
        "facts": {
            "kind": "Hole",
            "diameter": 6.0,
            "fullConeDeg": 118.0,
            "isCounterbore": False,
            "holeProcess": "Automatic",
            "cd": {"ignore": {}, "deviate": {}, "effectiveAdaptive": {}},
            "maxDrillDiameter": 6.05,
            "maxEndmillDiameter": 6.0,
            "filletRadius": 0.0,
            "filletHeight": 0.0,
            "maxSpotDiameter": None,
            "topCenter": {"x": 10.0 + i, "y": 5.0, "z": 0.0},
        },
    }


@dataclass
class FakeEngine:
    n_features: int = 3
    kernel: str = KERNEL
    preparation: str | None = PREPARATION
    job_error: str | None = None
    library_expired: bool = False
    seen: list[Seen] = field(default_factory=list)
    script: dict[str, list[Step]] = field(default_factory=dict)
    datasheet_override: dict[str, object] = field(default_factory=dict)
    not_found: set[str] = field(default_factory=set)
    extra_entries: list[dict[str, object]] = field(default_factory=list)
    parts: dict[str, bytes | None] = field(default_factory=dict)
    jobs: dict[str, dict[str, object]] = field(default_factory=dict)
    plans: dict[str, dict[str, object]] = field(default_factory=dict)
    libraries: dict[str, bool] = field(default_factory=dict)
    idempotent: dict[str, httpx.Response] = field(default_factory=dict)
    toolpaths: dict[str, str] = field(default_factory=dict)  # plan -> job
    cam_export: bytes | None = b"PK-synthetic-export"
    added: dict[str, list[dict[str, float]]] = field(default_factory=dict)  # part
    job_added: dict[str, list[dict[str, float]]] = field(default_factory=dict)

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def count(self, route: str) -> int:
        return Counter(s.route for s in self.seen)[route]

    def of(self, route: str) -> list[Seen]:
        return [s for s in self.seen if s.route == route]

    def on(self, route: str, *steps: Step) -> None:
        self.script.setdefault(route, []).extend(steps)

    # ------------------------------------------------------------------ routing

    def route_of(self, request: httpx.Request) -> tuple[str, list[str]]:
        url = request.url
        if url.host == UPLOAD_HOST:
            return "upload", [url.path.rsplit("/", 1)[-1]]
        if url.host == DOWNLOAD_HOST:
            return "download", [url.path.rsplit("/", 1)[-1]]
        p = url.path.strip("/").split("/")
        m = request.method
        if p == ["v1", "keys", "validate"]:
            return "validate", []
        if p == ["v1", "parts"] and m == "POST":
            return "create_part", []
        if len(p) == 3 and p[1] == "parts":
            return ("update_part" if m == "PATCH" else "get_part"), [p[2]]
        if len(p) == 4 and p[1] == "parts" and p[3] == "features":
            return "features", [p[2]]
        if len(p) == 4 and p[1] == "parts" and p[3] == "plans":
            return "create_plan", [p[2]]
        if len(p) == 3 and p[1] == "plans":
            return "get_plan", [p[2]]
        if len(p) == 4 and p[1] == "plans" and p[3] == "toolpaths":
            return ("create_toolpaths" if m == "POST" else "get_toolpaths"), [p[2]]
        if len(p) == 4 and p[1] == "jobs" and p[3] == "events":
            return "events", [p[2]]
        if len(p) == 3 and p[1] == "jobs":
            return "job", [p[2]]
        if p == ["v1", "tool-libraries"]:
            return "create_library", []
        if len(p) == 3 and p[1] == "tool-libraries":
            return "get_library", [p[2]]
        raise AssertionError(f"unrouted {m} {url}")

    def handle(self, request: httpx.Request) -> httpx.Response:
        route, args = self.route_of(request)
        query = {k: v[0] for k, v in parse_qs(urlsplit(str(request.url)).query).items()}
        body = request.read()
        self.seen.append(
            Seen(route, request.method, request.url.path, query, request.headers, body)
        )
        steps = self.script.get(route)
        if steps:
            step = steps.pop(0)
            if isinstance(step, BaseException):
                raise step
            if isinstance(step, httpx.Response):
                return step
            return step(request)
        if route not in ("upload", "download") and request.headers.get(
            "authorization"
        ) != (f"Bearer {API_KEY}"):
            return problem(401, "invalid_api_key")
        handler: Callable[
            [httpx.Request, list[str], dict[str, str]], httpx.Response
        ] = getattr(self, f"r_{route}")
        return handler(request, args, query)

    # ------------------------------------------------------------------- routes

    def r_validate(
        self, _r: httpx.Request, _a: list[str], _q: dict[str, str]
    ) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "valid": True,
                "status": "active",
                "orgId": ORG_ID,
                "keyId": KEY_ID,
                "keyPrefix": "tp_test",
            },
        )

    def r_create_part(
        self, _r: httpx.Request, _a: list[str], q: dict[str, str]
    ) -> httpx.Response:
        assert q.get("filename")
        pid = str(uuid.uuid4())
        self.parts[pid] = None
        return httpx.Response(
            201,
            json={
                "partId": pid,
                "uploadUrl": f"https://{UPLOAD_HOST}/p/{pid}?X-Amz-Signature=s3cr3t",
                "sourceBucket": "b",
                "sourceS3Key": f"k/{pid}",
            },
        )

    def r_upload(
        self, r: httpx.Request, a: list[str], _q: dict[str, str]
    ) -> httpx.Response:
        assert "authorization" not in r.headers
        if a[0] in self.parts:
            self.parts[a[0]] = r.content
        else:
            self.libraries[a[0]] = True
        return httpx.Response(200)

    def _job(self, job_id: str, part_id: str, *, product: str) -> dict[str, object]:
        failed = self.job_error is not None
        return {
            "partUuid": part_id,
            "holderUuid": None,
            "fileUuid": None,
            "jobUuid": job_id,
            "productType": product,
            "status": "failed" if failed else "succeeded",
            "progress": 100,
            "retriesRemaining": 0,
            "error": self.job_error,
            "reportId": None if failed else str(uuid.uuid5(uuid.NAMESPACE_OID, job_id)),
            "importId": None,
            "createdAt": NOW,
            "updatedAt": NOW,
            "durationMs": 1000,
        }

    def _idempotent(
        self, r: httpx.Request, make: Callable[[], httpx.Response]
    ) -> httpx.Response:
        key = r.headers.get("idempotency-key")
        if key is None:
            return make()
        if key not in self.idempotent:
            self.idempotent[key] = make()
        return self.idempotent[key]

    def r_update_part(
        self, r: httpx.Request, a: list[str], q: dict[str, str]
    ) -> httpx.Response:
        assert q.get("featureDetails") == "true"
        pid = a[0]
        if self.parts.get(pid) is None:
            return problem(409, "part_source_not_uploaded")

        def make() -> httpx.Response:
            # Like the Engine: the part keeps every direction added, once.
            asked = json.loads(r.content).get("directions", []) if r.content else []
            have = self.added.setdefault(pid, [])
            have += [d for d in asked if d not in have]
            jid = str(uuid.uuid4())
            self.jobs[jid] = self._job(jid, pid, product="part")
            self.job_added[jid] = list(have)
            return httpx.Response(
                202, json={"jobId": jid, "partId": pid, "status": "queued"}
            )

        return self._idempotent(r, make)

    def r_events(
        self, _r: httpx.Request, a: list[str], _q: dict[str, str]
    ) -> httpx.Response:
        job = self.jobs.get(a[0])
        if job is None:
            return problem(404, "job_not_found")
        text = f": keep-alive\n\nevent: job\ndata: {json.dumps(job)}\n\n"
        return httpx.Response(
            200, content=text.encode(), headers={"content-type": "text/event-stream"}
        )

    def r_job(
        self, _r: httpx.Request, a: list[str], _q: dict[str, str]
    ) -> httpx.Response:
        job = self.jobs.get(a[0])
        return httpx.Response(200, json=job) if job else problem(404, "job_not_found")

    def part_json(self, pid: str, job_id: str) -> dict[str, object]:
        job = self.jobs[job_id]
        added = self.job_added.get(job_id, [])
        # A direction the part has already adds nothing to the candidates.
        candidates = [TOP, SIDE, BOTTOM]
        candidates += [d for d in added if d not in candidates]
        feats = []
        for i in range(self.n_features):
            direction = SIDE if i == 2 else TOP
            feats.append(
                {
                    "featureId": feature_id(i),
                    "featureTag": feature_tag(i),
                    "regionIdxs": [2 * i, 2 * i + 1],
                    "featureType": "Pocket" if i == 1 else "BlindHole",
                    "machiningDirection": direction,
                    "axis": direction,
                }
            )
        regions = [
            {
                "idx": k,
                "splitOrigin": k,
                "shapeKind": "Plane",
                "area": 10.0,
                "triangleStart": 0,
                "triangleEnd": 0,
            }
            for k in range(2 * self.n_features + 2)
        ]
        return {
            "partId": pid,
            "reportId": job["reportId"],
            "jobId": job_id,
            "kernelVersion": self.kernel,
            "preparationId": self.preparation,
            "units": {"length": "mm", "angle": "deg"},
            "regions": regions,
            "features": feats,
            "candidateDirections": candidates,
            "discoveredDirections": [TOP, SIDE, BOTTOM, FRONT],
            "addedDirections": added,
            "directionZBounds": None,
            "boundingBox": {
                "lower": {"x": 0, "y": 0, "z": -10},
                "upper": {"x": 50, "y": 40, "z": 0},
            },
            "turnability": None,
            "turning": None,
            "meshPointCount": 0,
            "meshTriangleCount": 0,
            "thumbnailUrl": "https://cdn.example.test/t.png?sig=x",
            "meshStlUrl": None,
            "meshGlbUrl": None,
            "filename": "plate.step",
        }

    def r_get_part(
        self, _r: httpx.Request, a: list[str], q: dict[str, str]
    ) -> httpx.Response:
        job_id = q.get("jobId")
        if job_id is None or job_id not in self.jobs:
            return problem(404, "part_result_not_found")
        return httpx.Response(200, json=self.part_json(a[0], job_id))

    def r_features(
        self, _r: httpx.Request, _a: list[str], q: dict[str, str]
    ) -> httpx.Response:
        ids = q["ids"].split(",")
        entries: list[dict[str, object]] = []
        nf = []
        for fid in ids:
            if fid in self.not_found:
                nf.append(fid)
                continue
            i = next(k for k in range(self.n_features) if feature_id(k) == fid)
            entry: dict[str, object] = {
                "featureId": fid,
                "featureTag": feature_tag(i),
                "featureType": "BlindHole",
                "datasheet": self.datasheet_override.get(fid, hole_datasheet(i)),
            }
            if q.get("include") == "contours":
                entry["contours"] = [
                    [
                        {
                            "kind": "Segment",
                            "start": {"x": 0, "y": 0},
                            "end": {"x": 3, "y": 0},
                        },
                        {
                            "kind": "Arc",
                            "center": {"x": 0, "y": 0},
                            "radius": 3,
                            "startDeg": 0,
                            "sweepDeg": 360,
                        },
                    ]
                ]
                entry["wallContours"] = None
                entry["toolFrame"] = {
                    "location": {"x": 10, "y": 5, "z": 0},
                    "axis": TOP,
                    "refDirection": {"x": 1, "y": 0, "z": 0},
                }
            entries.append(entry)
        entries += self.extra_entries
        return httpx.Response(200, json={"datasheets": entries, "notFound": nf})

    def r_create_library(
        self, _r: httpx.Request, _a: list[str], _q: dict[str, str]
    ) -> httpx.Response:
        lid = str(uuid.uuid4())
        self.libraries[lid] = False
        return httpx.Response(
            201,
            json={
                "toolLibraryId": lid,
                "uploadUrl": f"https://{UPLOAD_HOST}/l/{lid}?X-Amz-Signature=s3cr3t",
                "sourceBucket": "b",
                "sourceS3Key": f"l/{lid}",
                "expiresAt": (datetime.now(UTC) + timedelta(days=15)).isoformat(),
            },
        )

    def r_get_library(
        self, _r: httpx.Request, a: list[str], _q: dict[str, str]
    ) -> httpx.Response:
        if self.library_expired:
            return problem(410, "tool_library_expired")
        return httpx.Response(
            200,
            json={
                "toolLibraryId": a[0],
                "filename": "lib.json",
                "createdAt": NOW,
                "expiresAt": (datetime.now(UTC) + timedelta(days=10)).isoformat(),
                "downloadUrl": None,
            },
        )

    def r_create_plan(
        self, r: httpx.Request, a: list[str], _q: dict[str, str]
    ) -> httpx.Response:
        pid = a[0]
        body = json.loads(r.content)

        def make() -> httpx.Response:
            jid, plan_id = str(uuid.uuid4()), str(uuid.uuid4())
            self.jobs[jid] = self._job(jid, pid, product="plan")
            self.plans[plan_id] = {"part": pid, "job": jid, "body": body}
            return httpx.Response(
                202,
                json={
                    "jobId": jid,
                    "partId": pid,
                    "planId": plan_id,
                    "material": body["material"],
                    "toolCrib": body["toolCrib"],
                    "machine": body.get("machine"),
                    "setupPlan": None,
                    "doneRegions": None,
                    "planSpec": body.get("planSpec"),
                    "stock": {"input": body["stock"], "resolved": None},
                    "fallbackTools": body["fallbackTools"],
                    "workholding": body["workholding"],
                    "spoilboardHeight": body.get("spoilboardHeight"),
                    "status": "queued",
                },
            )

        return self._idempotent(r, make)

    def r_get_plan(
        self, _r: httpx.Request, a: list[str], _q: dict[str, str]
    ) -> httpx.Response:
        rec = self.plans[a[0]]
        body = rec["body"]
        assert isinstance(body, dict)
        spec = body.get("planSpec")
        if spec is None:
            dirs = [TOP, SIDE]
        else:
            dirs = [s["direction"] for s in spec["setups"]]
            if "additionalDirections" not in spec:
                dirs.append(SIDE)
        lib = body["toolCrib"][0]["toolLibraryId"]
        setups = []
        for n, d in enumerate(dirs):
            tags = [feature_tag(0), feature_tag(1)] if d == TOP else [feature_tag(2)]
            if d == TOP:
                tags.append(FeatureTag("beef"))  # a trimmed feature
            setups.append(
                {
                    "idx": n,
                    "direction": d,
                    "actions": [
                        {
                            "actionId": str(uuid.uuid4()),
                            "idx": k,
                            "intent": "Rough" if k == 0 else "Finish",
                            "toolName": "6mm drill",
                            "featureTags": [t],
                            "toolKey": "t1",
                            "tool": None,
                            "feedSpeed": {
                                "spindleSpeed": 8000,
                                "cuttingFeedRate": 600.0,
                            },
                        }
                        for k, t in enumerate(tags)
                    ],
                    "unmachined": [feature_tag(1)] if d == TOP else [],
                }
            )
        two = len(dirs) > 1
        issues = [
            {
                "kind": "OutOfPlay",
                "area": 4.0 if two else 20.0,
                "regionCount": 1 if two else 4,
                "features": [
                    {
                        "featureTag": feature_tag(2),
                        "cause": "ToolsRefused",
                        "owed": ["Rough"],
                        "rejections": [],
                    }
                ],
                "unattributedRegionCount": 0 if two else 2,
            }
        ]
        return httpx.Response(
            200,
            json={
                "partId": rec["part"],
                "planId": a[0],
                "jobId": rec["job"],
                "kernelVersion": self.kernel,
                "material": body["material"],
                "stock": {"input": body["stock"], "resolved": None},
                "workholding": body["workholding"],
                "spoilboardHeight": None,
                "toolLibraries": [{"toolLibraryId": lib}],
                "tools": {
                    "t1": {
                        "key": "t1",
                        "source": {
                            "kind": "fusion",
                            "toolLibraryId": lib,
                            "entry": 3,
                            "guid": "g-1",
                        },
                        "assembly": {
                            "tool": {
                                "type": "solid",
                                "kind": "drill",
                                "name": "6mm drill",
                                "diameter": 6.0,
                                "fluteLength": 30.0,
                                "fluteCount": 2,
                            },
                            "holder": None,
                            "collet": None,
                            "stickout": 40.0,
                        },
                    }
                },
                "level": "planned",
                "issues": issues,
                "setups": setups,
                "setupPlan": None,
                "planSpec": {
                    "preparationId": self.preparation,
                    "skippedRegions": [],
                    "setups": [{"direction": d} for d in dirs],
                },
                "doneRegions": None,
                "trimmedFeatures": [
                    {
                        "featureTag": "beef",
                        "featureType": "Pocket",
                        "machiningDirection": TOP,
                        "regionIdxs": [2 * self.n_features],
                        "fromFeatureTag": feature_tag(1),
                    }
                ],
            },
        )

    # -------------------------------------------------------------- toolpaths

    def r_create_toolpaths(
        self, r: httpx.Request, a: list[str], _q: dict[str, str]
    ) -> httpx.Response:
        plan_id = a[0]
        rec = self.plans[plan_id]

        def make() -> httpx.Response:
            jid = str(uuid.uuid4())
            self.jobs[jid] = self._job(jid, str(rec["part"]), product="toolpaths")
            self.toolpaths[plan_id] = jid
            body = rec["body"]
            assert isinstance(body, dict)
            return httpx.Response(
                202,
                json={
                    "jobId": jid,
                    "partId": rec["part"],
                    "planId": plan_id,
                    "material": body["material"],
                    "toolCrib": body["toolCrib"],
                    "machine": body.get("machine"),
                    "setupPlan": None,
                    "doneRegions": None,
                    "planSpec": body.get("planSpec"),
                    "stock": {"input": body["stock"], "resolved": None},
                    "fallbackTools": body["fallbackTools"],
                    "workholding": body["workholding"],
                    "spoilboardHeight": body.get("spoilboardHeight"),
                    "status": "queued",
                },
            )

        return self._idempotent(r, make)

    def r_get_toolpaths(
        self, _r: httpx.Request, a: list[str], _q: dict[str, str]
    ) -> httpx.Response:
        plan_id = a[0]
        jid = self.toolpaths.get(plan_id)
        if jid is None:
            return httpx.Response(
                409,
                json={
                    "type": "about:blank",
                    "title": "Toolpaths have not been calculated",
                    "status": 409,
                    "code": "calculate_toolpaths_required",
                    "requiredStep": "calculate-toolpaths",
                    "jobStatus": None,
                },
                headers={"content-type": "application/problem+json"},
            )
        url = (
            None
            if self.cam_export is None
            else f"https://{DOWNLOAD_HOST}/x/{jid}.zip?X-Amz-Signature=s3cr3t"
        )
        action = {
            "actionId": str(uuid.uuid5(uuid.NAMESPACE_OID, jid)),
            "idx": 0,
            "intent": "Rough",
            "toolName": "6mm drill",
            "featureTags": [feature_tag(0)],
            "machiningTime": 12.5,
            "cuttingLength": 30.0,
            "pathLength": 80.0,
            "empty": False,
            "feedSpeed": None,
            "refusedReason": None,
            "toolpathUrl": None,
            "stockAfterUrl": None,
        }
        return httpx.Response(
            200,
            json={
                "partId": self.plans[plan_id]["part"],
                "planId": plan_id,
                "jobId": jid,
                "kernelVersion": self.kernel,
                "setups": [{"idx": 0, "actions": [action]}],
                "initialStockUrl": None,
                "camExportUrl": url,
            },
        )

    def r_download(
        self, r: httpx.Request, _a: list[str], _q: dict[str, str]
    ) -> httpx.Response:
        assert "authorization" not in r.headers
        assert self.cam_export is not None
        return httpx.Response(200, content=self.cam_export)
