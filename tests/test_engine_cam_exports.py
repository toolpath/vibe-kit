"""Saving a plan's CAM exports: one planning job keeps the plain names, several are numbered.

    python3 -m unittest discover tests
"""

from __future__ import annotations

import contextlib
import io
import os
import sys
import tempfile
import unittest
import zipfile
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "engine"))

import api  # noqa: E402
import toolpath  # noqa: E402


class Served(api.Client):
    """A client whose toolpaths response and plan setups are given."""

    def __init__(self, toolpaths: api.Json, setups: tuple[int, ...]) -> None:
        super().__init__("key", "http://localhost:0")
        self.served, self.setups = toolpaths, setups

    def machining_time(self, plan_id: str) -> api.Json:
        return {"setups": [{"idx": i} for i in self.setups]}

    def toolpaths(self, plan_id: str) -> api.Json:
        return self.served


def fake_download(url: str, path: str) -> None:
    """A small real zip whose one file names the URL it came from."""
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("job.json", url)


class CamExports(unittest.TestCase):
    def save(self, exports: list | None, setups: tuple[int, ...] = (0, 1, 2)) -> tuple[str, str]:
        run = tempfile.mkdtemp()
        served = {"planId": "p"} if exports is None else {"planId": "p", "camExports": exports}
        err = io.StringIO()
        with mock.patch.object(api, "download", fake_download), contextlib.redirect_stderr(err):
            toolpath.save_toolpaths(Served(served, setups), run, "p")
        return run, err.getvalue()

    def job(self, run: str, folder: str) -> str:
        with open(os.path.join(run, folder, "job.json"), encoding="utf-8") as f:
            return f.read()

    def test_one_export_keeps_the_plain_names(self) -> None:
        run, err = self.save([{"url": "u1", "setups": [0, 1]}], setups=(0, 1))
        self.assertNotIn("no CAM export", err)
        self.assertTrue(os.path.isfile(os.path.join(run, "cam-export.zip")))
        self.assertEqual(self.job(run, "cam-export"), "u1")
        self.assertFalse(os.path.exists(os.path.join(run, "cam-export-1.zip")))

    def test_several_exports_are_numbered_in_order(self) -> None:
        run, err = self.save([{"url": "u1", "setups": [0, 1]}, {"url": "u2", "setups": [2]}])
        self.assertEqual(self.job(run, "cam-export-1"), "u1")
        self.assertEqual(self.job(run, "cam-export-2"), "u2")
        self.assertTrue(os.path.isfile(os.path.join(run, "cam-export-2.zip")))
        self.assertFalse(os.path.exists(os.path.join(run, "cam-export.zip")))
        self.assertFalse(os.path.exists(os.path.join(run, "cam-export")))
        self.assertIn("cam-export-1.zip: setups 0, 1", err)
        self.assertIn("cam-export-2.zip: setups 2", err)
        self.assertNotIn("no CAM export", err)

    def test_setups_without_an_export_are_named(self) -> None:
        run, err = self.save([{"url": "u1", "setups": [0]}], setups=(0, 1))
        self.assertEqual(self.job(run, "cam-export"), "u1")
        self.assertIn("no CAM export for setups 1\n", err)

    def test_no_exports_says_so_and_saves_none(self) -> None:
        for exports in (None, []):
            run, err = self.save(exports)
            self.assertIn("no camExports on this plan", err)
            self.assertFalse([f for f in os.listdir(run) if f.startswith("cam-export")])


if __name__ == "__main__":
    unittest.main()
