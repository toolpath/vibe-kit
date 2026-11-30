"""Waiting for a job: a failed job ends the wait, however it is learned of."""

import os
import sys
import unittest
from typing import Any, Iterator

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "engine"))

import api  # noqa: E402

FAILED = {"jobUuid": "j1", "status": "failed", "error": "refused_plan_spec: setup 5"}


class Scripted(api.Client):
    """A client whose event stream and job read are given, and which counts its reads."""

    def __init__(self, events: list[Any], job: dict[str, Any]) -> None:
        super().__init__("key", "http://localhost:0")
        self.events, self.served, self.reads = events, job, 0

    def _events(self, job_id: str) -> Iterator[dict[str, Any]]:
        for event in self.events:
            if isinstance(event, Exception):
                raise event
            yield event

    def job(self, job_id: str) -> dict[str, Any]:
        self.reads += 1
        return self.served


class WaitForJob(unittest.TestCase):
    def test_a_failure_on_the_stream_ends_the_wait(self) -> None:
        # JobFailed is an ApiError with no HTTP status; the reconnect handlers once took it for a
        # lost stream and waited for good on a job that had already failed.
        client = Scripted([FAILED], FAILED)
        with self.assertRaises(api.JobFailed) as raised:
            client.wait_for_job("j1")
        self.assertEqual(raised.exception.job["error"], FAILED["error"])
        self.assertEqual(client.reads, 0)

    def test_a_failure_found_after_a_lost_stream_ends_the_wait(self) -> None:
        client = Scripted([OSError("reset")], FAILED)
        with self.assertRaises(api.JobFailed):
            client.wait_for_job("j1")
        self.assertEqual(client.reads, 1)

    def test_a_success_is_returned(self) -> None:
        done = {"jobUuid": "j1", "status": "succeeded"}
        self.assertEqual(Scripted([{"jobUuid": "j1", "status": "running"}, done], done).wait_for_job("j1"), done)


if __name__ == "__main__":
    unittest.main()
