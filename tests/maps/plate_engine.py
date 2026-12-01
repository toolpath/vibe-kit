"""The fake Engine serving plate A's recorded part result and analysis mesh."""

from __future__ import annotations

from dataclasses import dataclass

import httpx
from engine.fake import DOWNLOAD_HOST, FakeEngine

from . import plate


@dataclass
class PlateEngine(FakeEngine):
    """Plate A's regions, features and mesh behind the fake Engine's ids."""

    serve_stl: bool = True
    serve_glb: bool = True
    mesh_downloads: int = 0

    def part_json(self, pid: str, job_id: str) -> dict[str, object]:
        d = plate.part_dict()
        job = self.jobs[job_id]
        signed = "?X-Amz-Signature=s3cr3t"
        d.update(
            partId=pid,
            jobId=job_id,
            reportId=job["reportId"],
            meshStlUrl=f"https://{DOWNLOAD_HOST}/mesh/{job_id}.stl{signed}"
            if self.serve_stl
            else None,
            meshGlbUrl=f"https://{DOWNLOAD_HOST}/mesh/{job_id}.glb{signed}"
            if self.serve_glb
            else None,
        )
        return d

    def r_download(
        self, r: httpx.Request, a: list[str], q: dict[str, str]
    ) -> httpx.Response:
        assert "authorization" not in r.headers
        name = r.url.path.rsplit("/", 1)[-1]
        if name.endswith((".stl", ".glb")):
            self.mesh_downloads += 1
            data = (plate.MAPS / f"plate_a_analysis{name[-4:]}").read_bytes()
            return httpx.Response(200, content=data)
        return super().r_download(r, a, q)
