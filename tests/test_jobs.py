"""Phase 1 tests: job registry + multi-job engine.

These cover the two things the old design could not do — hold more than one
download, and survive a resume — plus the invariant that a job always ends in
exactly one terminal state.
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
from unittest import mock

import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fg import engine as enginemod, fast, jobs as jobsmod


class JobsRegistryTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp(prefix="fg-jobs-")

    def tearDown(self) -> None:
        import shutil

        shutil.rmtree(self.dir, ignore_errors=True)

    def test_missing_file_is_empty_not_error(self):
        data = jobsmod.load(self.dir)
        self.assertEqual(data["jobs"], [])
        self.assertEqual(data["version"], jobsmod.VERSION)

    def test_corrupt_file_does_not_raise(self):
        with open(jobsmod.jobs_path(self.dir), "w", encoding="utf-8") as fh:
            fh.write("{not json at all")
        data = jobsmod.load(self.dir)
        self.assertEqual(data["jobs"], [])

    def test_non_dict_entries_are_dropped(self):
        with open(jobsmod.jobs_path(self.dir), "w", encoding="utf-8") as fh:
            json.dump({"version": 1, "jobs": [{"id": "ok"}, "junk", 3, {"no": "id"}]}, fh)
        data = jobsmod.load(self.dir)
        self.assertEqual([j["id"] for j in data["jobs"]], ["ok"])

    def test_save_is_atomic_and_roundtrips(self):
        data = jobsmod.load(self.dir)
        job = jobsmod.new_job(slug="hollow-knight", title="HK", lane="fast", dest="/tmp/hk")
        jobsmod.upsert(data, job)
        jobsmod.save(self.dir, data)
        again = jobsmod.load(self.dir)
        self.assertEqual(len(again["jobs"]), 1)
        self.assertEqual(again["jobs"][0]["slug"], "hollow-knight")
        # no temp files left behind
        leftovers = [f for f in os.listdir(self.dir) if f.endswith(".tmp")]
        self.assertEqual(leftovers, [])

    def test_id_is_stable_per_game_and_lane(self):
        a = jobsmod.make_id("bloodborne", "fast")
        b = jobsmod.make_id("bloodborne", "fast")
        c = jobsmod.make_id("bloodborne", "torrent")
        self.assertEqual(a, b)
        self.assertNotEqual(a, c)

    def test_two_games_share_one_folder(self):
        """The whole point of phase 1: no folder/game welding any more."""
        data = jobsmod.load(self.dir)
        for slug in ("hollow-knight", "bloodborne"):
            jobsmod.upsert(
                data,
                jobsmod.new_job(
                    slug=slug, title=slug, lane="fast", dest="/tmp/one-folder"
                ),
            )
        jobsmod.save(self.dir, data)
        again = jobsmod.load(self.dir)
        self.assertEqual(len(again["jobs"]), 2)

    def test_upsert_preserves_created_and_progress(self):
        data = jobsmod.load(self.dir)
        job = jobsmod.new_job(
            slug="hk", title="HK", lane="fast", dest="/tmp/hk", now=1000.0
        )
        jobsmod.upsert(data, job)
        jobsmod.set_progress(data, job["id"], done=50, total=100)
        again = jobsmod.new_job(slug="hk", title="HK v2", lane="fast", dest="/tmp/hk")
        merged = jobsmod.upsert(data, again)
        self.assertEqual(merged["created"], 1000.0)
        self.assertEqual(len(data["jobs"]), 1)

    def test_progress_total_never_shrinks_to_zero(self):
        data = jobsmod.load(self.dir)
        job = jobsmod.new_job(slug="hk", title="HK", lane="fast", dest="/tmp/hk")
        jobsmod.upsert(data, job)
        jobsmod.set_progress(data, job["id"], done=10, total=100)
        jobsmod.set_progress(data, job["id"], done=20, total=0)  # failed probe
        prog = jobsmod.get(data, job["id"])["progress"]
        self.assertEqual(prog["total"], 100)
        self.assertEqual(prog["done"], 20)

    def test_percent(self):
        job = {"status": "running", "progress": {"done": 25, "total": 100}}
        self.assertAlmostEqual(jobsmod.percent(job), 25.0)
        self.assertEqual(jobsmod.percent({"status": "done", "progress": {}}), 100.0)
        self.assertEqual(jobsmod.percent({"status": "queued", "progress": {}}), 0.0)

    def test_ordered_newest_first(self):
        data = jobsmod.load(self.dir)
        for i, slug in enumerate(("a", "b", "c")):
            jobsmod.upsert(
                data,
                jobsmod.new_job(
                    slug=slug, title=slug, lane="fast", dest="/tmp/x", now=100 + i
                ),
            )
        self.assertEqual([j["slug"] for j in jobsmod.ordered(data)], ["c", "b", "a"])

    def test_reconcile_marks_missing_dest_error(self):
        data = jobsmod.load(self.dir)
        job = jobsmod.new_job(
            slug="gone", title="Gone", lane="fast", dest="/definitely/not/here"
        )
        jobsmod.upsert(data, job)
        jobsmod.reconcile_dirs(data)
        self.assertEqual(jobsmod.get(data, job["id"])["status"], "error")


class EngineTest(unittest.TestCase):
    """Engine behaviour with the network layer stubbed out."""

    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp(prefix="fg-eng-")
        self.dest = tempfile.mkdtemp(prefix="fg-dest-")
        self.events: list[tuple[str, object]] = []

        def capture(kind: str, payload: object) -> None:
            # Snapshot here, at capture time. _set_status sends a copy, but
            # jobsmod.set_progress mutates the *live* job dict that later
            # snapshots are derived from — so a raw append leaves older
            # payloads pointing at newer state.
            self.events.append(
                (kind, dict(payload) if isinstance(payload, dict) else payload)
            )

        self.engine = enginemod.Engine(
            self.dir, on_event=capture, connections=2
        )

    def tearDown(self) -> None:
        import shutil

        self.engine.shutdown()
        shutil.rmtree(self.dir, ignore_errors=True)
        shutil.rmtree(self.dest, ignore_errors=True)

    def _wait(self, job_id: str, status: str, timeout: float = 5.0) -> dict:
        deadline = time.time() + timeout
        while time.time() < deadline:
            job = self.engine.job(job_id)
            if job and job.get("status") == status:
                return job
            time.sleep(0.02)
        self.fail(f"{job_id} never reached {status}; last={self.engine.job(job_id)}")

    def test_two_jobs_run_at_once(self):
        """Both downloads must be live in the same window of time."""
        live = {"now": 0, "peak": 0}
        lock = threading.Lock()

        class FakeDL(threading.Thread):
            def __init__(self, session, url, dest_dir, on_progress, stop_event,
                         log=None, known=None):
                super().__init__(daemon=True)
                self.url = url
                self.name = fast.filename_from_url(url)
                self.dest = os.path.join(dest_dir, self.name)
                self.status = "waiting"
                self.total = 1024
                self.on_total = lambda t: None
                self._stop = stop_event

            def run(self):
                with lock:
                    live["now"] += 1
                    live["peak"] = max(live["peak"], live["now"])
                time.sleep(0.25)
                with open(self.dest, "wb") as fh:
                    fh.write(b"x" * 1024)
                self.status = "done"
                with lock:
                    live["now"] -= 1

        with mock.patch.object(fast, "PartDownloader", FakeDL):
            ids = []
            for slug in ("hollow-knight", "bloodborne"):
                job = self.engine.add(
                    slug=slug, title=slug, lane="fast",
                    dest=os.path.join(self.dest, slug),
                )
                job["_parts"] = [f"https://fuckingfast.co/{slug}1#p1.rar"]
                ids.append(job["id"])
            for jid in ids:
                self.assertTrue(self.engine.start(jid))
            for jid in ids:
                self._wait(jid, "done")
        self.assertEqual(live["peak"], 2, "jobs did not overlap in time")

    def test_pause_then_resume_keeps_partial_files(self):
        written = {"n": 0}

        class SlowDL(threading.Thread):
            def __init__(self, session, url, dest_dir, on_progress, stop_event,
                         log=None, known=None):
                super().__init__(daemon=True)
                self.name = fast.filename_from_url(url)
                self.dest = os.path.join(dest_dir, self.name)
                self.status = "waiting"
                self.total = 4096
                self.on_total = lambda t: None
                self._stop = stop_event

            def run(self):
                os.makedirs(os.path.dirname(self.dest), exist_ok=True)
                # Write in chunks like curl does, so that a pause mid-transfer
                # leaves a *partially written* file. Writing 1024 bytes once and
                # then idling tested nothing: the file was complete before the
                # stop flag was ever set.
                written = 0
                with open(self.dest, "wb") as fh:
                    while written < 4096:
                        if self._stop.is_set():
                            self.status = "cancelled"
                            return
                        fh.write(b"x" * 128)
                        fh.flush()
                        written += 128
                        time.sleep(0.01)
                self.status = "done"

        with mock.patch.object(fast, "PartDownloader", SlowDL):
            job = self.engine.add(slug="hk", title="HK", lane="fast", dest=self.dest)
            job["_parts"] = ["https://fuckingfast.co/abc#part1.rar"]
            self.engine.start(job["id"])
            time.sleep(0.15)
            self.assertTrue(self.engine.pause(job["id"]))
            self._wait(job["id"], "paused")
            part = os.path.join(self.dest, "part1.rar")
            self.assertTrue(os.path.exists(part), "partial file was lost on pause")
            size = os.path.getsize(part)
            self.assertGreater(size, 0, "pause produced an empty file")
            self.assertLess(size, 4096, "pause did not interrupt the transfer")

            # Resume must actually continue. Without this the test passed even
            # when resume() was deleted, because nothing called it.
            self.assertTrue(
                self.engine.resume(job["id"]),
                "resume() refused to restart a paused job",
            )
            self._wait(job["id"], "done", timeout=10)
            self.assertEqual(os.path.getsize(part), 4096)
            self.assertEqual(self.engine.job(job["id"])["status"], "done")

    def test_job_ends_in_exactly_one_terminal_state(self):
        class OkDL(threading.Thread):
            def __init__(self, session, url, dest_dir, on_progress, stop_event,
                         log=None, known=None):
                super().__init__(daemon=True)
                self.name = fast.filename_from_url(url)
                self.dest = os.path.join(dest_dir, self.name)
                self.status = "waiting"
                self.total = 16
                self.on_total = lambda t: None

            def run(self):
                with open(self.dest, "wb") as fh:
                    fh.write(b"y" * 16)
                self.status = "done"

        with mock.patch.object(fast, "PartDownloader", OkDL):
            job = self.engine.add(slug="hk2", title="HK2", lane="fast", dest=self.dest)
            job["_parts"] = [
                "https://fuckingfast.co/a#part1.rar",
                "https://fuckingfast.co/b#part2.rar",
            ]
            self.engine.start(job["id"])
            self._wait(job["id"], "done")
        time.sleep(0.2)

        terminal = [
            p for k, p in self.events
            if k == "job" and isinstance(p, dict)
            and p.get("id") == job["id"]
            and p.get("status") in ("done", "error", "cancelled")
        ]
        self.assertEqual(len(terminal), 1, f"expected one terminal event, got {terminal}")

    def test_two_games_in_one_folder_keep_separate_state(self):
        """Registry alone is not enough: the part records must not collide."""
        class OkDL(threading.Thread):
            def __init__(self, session, url, dest_dir, on_progress, stop_event,
                         log=None, known=None):
                super().__init__(daemon=True)
                self.name = fast.filename_from_url(url)
                self.dest = os.path.join(dest_dir, self.name)
                self.status = "waiting"
                self.total = 8
                self.on_total = lambda t: None

            def run(self):
                time.sleep(0.05)   # overlap the two jobs
                with open(self.dest, "wb") as fh:
                    fh.write(b"z" * 8)
                self.status = "done"

        with mock.patch.object(fast, "PartDownloader", OkDL):
            a = self.engine.add(slug="same-a", title="A", lane="fast", dest=self.dest)
            b = self.engine.add(slug="same-b", title="B", lane="fast", dest=self.dest)
            a["_parts"] = ["https://fuckingfast.co/aaa#a1.rar"]
            b["_parts"] = ["https://fuckingfast.co/bbb#b1.rar"]
            self.assertTrue(self.engine.start(a["id"]))
            self.assertTrue(self.engine.start(b["id"]))
            self._wait(a["id"], "done")
            self._wait(b["id"], "done")

        # The file name comes from `state.state_path`, not from the id shape:
        # ids now carry a destination hash and must not be retyped here.
        from fg import state as fgstate

        with open(fgstate.state_path(self.dest, a["id"]), encoding="utf-8") as fh:
            sa = json.load(fh)
        with open(fgstate.state_path(self.dest, b["id"]), encoding="utf-8") as fh:
            sb = json.load(fh)
        self.assertEqual(len(sa["parts"]), 1)
        self.assertEqual(len(sb["parts"]), 1)
        self.assertEqual(sa["slug"], "same-a")
        self.assertEqual(sb["slug"], "same-b")
        # Each job counts only its own bytes — 8, not 16.
        self.assertEqual(self.engine.job(a["id"])["progress"]["total"], 8)
        self.assertEqual(self.engine.job(b["id"])["progress"]["total"], 8)

    def test_concurrent_start_spawns_one_worker_set(self):
        """Two clicks in the same millisecond must not download the parts twice."""
        seen = {"n": 0}
        lock = threading.Lock()

        class CountingDL(threading.Thread):
            def __init__(self, session, url, dest_dir, on_progress, stop_event,
                         log=None, known=None):
                super().__init__(daemon=True)
                with lock:
                    seen["n"] += 1
                self.name = fast.filename_from_url(url)
                self.dest = os.path.join(dest_dir, self.name)
                self.status = "waiting"
                self.total = 4
                self.on_total = lambda t: None
                self._stop = stop_event

            def run(self):
                time.sleep(0.05)
                with open(self.dest, "wb") as fh:
                    fh.write(b"w" * 4)
                self.status = "done"

        with mock.patch.object(fast, "PartDownloader", CountingDL):
            job = self.engine.add(slug="race", title="Race", lane="fast", dest=self.dest)
            job["_parts"] = ["https://fuckingfast.co/race#r1.rar"]

            results = []
            barrier = threading.Barrier(8)

            def click():
                barrier.wait()
                results.append(self.engine.start(job["id"]))

            threads = [threading.Thread(target=click) for _ in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self._wait(job["id"], "done")

        self.assertEqual(results.count(True), 1, f"start() accepted {results.count(True)} times")
        self.assertEqual(seen["n"], 1, "the part was fetched more than once")

    def test_pause_during_transfer_does_not_report_done(self):
        """A user who pauses at 90% must not see the job flip to done."""
        class SlowDL(threading.Thread):
            def __init__(self, session, url, dest_dir, on_progress, stop_event,
                         log=None, known=None):
                super().__init__(daemon=True)
                self.name = fast.filename_from_url(url)
                self.dest = os.path.join(dest_dir, self.name)
                self.status = "waiting"
                self.total = 2048
                self.on_total = lambda t: None
                self._stop = stop_event

            def run(self):
                written = 0
                with open(self.dest, "wb") as fh:
                    while written < 2048:
                        if self._stop.is_set():
                            self.status = "cancelled"
                            return
                        fh.write(b"q" * 128)
                        fh.flush()
                        written += 128
                        # 2048/128 * 0.03s ≈ half a second, so the pause below
                        # lands mid-transfer even on a fast machine.
                        time.sleep(0.03)
                self.status = "done"

        with mock.patch.object(fast, "PartDownloader", SlowDL):
            job = self.engine.add(slug="pz", title="PZ", lane="fast", dest=self.dest)
            job["_parts"] = ["https://fuckingfast.co/pz#pz1.rar"]
            self.engine.start(job["id"])
            time.sleep(0.08)
            self.assertTrue(self.engine.pause(job["id"]))
            time.sleep(0.4)

        status = self.engine.job(job["id"])["status"]
        self.assertEqual(status, "paused", f"pause was overwritten by {status}")
        terminal = [
            p.get("status") for k, p in self.events
            if k == "job" and isinstance(p, dict) and p.get("id") == job["id"]
            and p.get("status") in ("done", "cancelled", "error")
        ]
        self.assertEqual(terminal, [], f"pause emitted a terminal state: {terminal}")

    def test_cancel_emits_cancelled_last(self):
        job = self.engine.add(slug="cx", title="CX", lane="fast", dest=self.dest)
        job["_parts"] = ["https://fuckingfast.co/cx#c1.rar"]
        self.engine.cancel(job["id"])
        statuses = [
            p.get("status") for k, p in self.events
            if k == "job" and isinstance(p, dict) and p.get("id") == job["id"]
        ]
        self.assertEqual(statuses[-1], "cancelled")
        self.assertEqual(statuses.count("cancelled"), 1)

    def test_failed_thread_start_does_not_leak_a_handle(self):
        """A start that explodes must not block every later start."""
        class OkDL(threading.Thread):
            def __init__(self, session, url, dest_dir, on_progress, stop_event,
                         log=None, known=None):
                super().__init__(daemon=True)
                self.name = fast.filename_from_url(url)
                self.dest = os.path.join(dest_dir, self.name)
                self.status = "waiting"
                self.total = 4
                self.on_total = lambda t: None

            def run(self):
                with open(self.dest, "wb") as fh:
                    fh.write(b"k" * 4)
                self.status = "done"

        with mock.patch.object(fast, "PartDownloader", OkDL):
            job = self.engine.add(slug="boom", title="Boom", lane="fast", dest=self.dest)
            job["_parts"] = ["https://fuckingfast.co/boom#b1.rar"]
            real_start = threading.Thread.start

            def explode(self, *a, **kw):
                raise RuntimeError("thread start failed")

            with mock.patch.object(threading.Thread, "start", explode):
                with self.assertRaises(RuntimeError):
                    self.engine.start(job["id"])
            self.assertNotIn(job["id"], self.engine._fast, "dead handle left registered")

            # The same job must still be startable afterwards.
            self.assertTrue(self.engine.start(job["id"]))
            self._wait(job["id"], "done")
            # shutdown() must not raise "cannot join thread before it is started".
            self.engine.shutdown()

    def test_legacy_state_is_not_adopted_by_a_different_game(self):
        """`~/Games` with an old single-game .fgstate.json must not poison a new job."""
        legacy = {
            "version": 1, "slug": "hollow-knight", "lane": "fast",
            "parts": {"aaa": {"name": "part1.rar", "total": 100, "done": 100, "status": "done"}},
        }
        with open(os.path.join(self.dest, ".fgstate.json"), "w", encoding="utf-8") as fh:
            json.dump(legacy, fh)

        from fg import state as fgstate

        adopted = fgstate.load(self.dest, "hollow-knight-fast", slug="hollow-knight")
        self.assertEqual(len(adopted["parts"]), 1, "own legacy state was not adopted")

        foreign = fgstate.load(self.dest, "bloodborne-fast", slug="bloodborne")
        self.assertEqual(foreign["parts"], {}, "other game's legacy state was adopted")

    def test_pause_asked_while_starting_is_not_lost(self):
        """A pause that lands during start() must not be silently dropped."""
        class SlowDL(threading.Thread):
            def __init__(self, session, url, dest_dir, on_progress, stop_event,
                         log=None, known=None):
                super().__init__(daemon=True)
                self.name = fast.filename_from_url(url)
                self.dest = os.path.join(dest_dir, self.name)
                self.status = "waiting"
                self.total = 4096
                self.on_total = lambda t: None
                self._stop = stop_event

            def run(self):
                with open(self.dest, "wb") as fh:
                    for _ in range(32):
                        if self._stop.is_set():
                            self.status = "cancelled"
                            return
                        fh.write(b"m" * 128)
                        fh.flush()
                        time.sleep(0.01)
                self.status = "done"

        with mock.patch.object(fast, "PartDownloader", SlowDL):
            job = self.engine.add(slug="pnd", title="PND", lane="fast", dest=self.dest)
            job["_parts"] = ["https://fuckingfast.co/pnd#p1.rar"]
            # Simulate the window: the start slot is taken, no handle exists yet.
            with self.engine._lock:
                self.engine._starting.add(job["id"])
            self.assertFalse(self.engine.pause(job["id"]))
            with self.engine._lock:
                self.engine._starting.discard(job["id"])

            self.assertFalse(
                self.engine.start(job["id"]),
                "start() ignored the pause that arrived first",
            )
            self.assertEqual(self.engine.job(job["id"])["status"], "paused")
            # Only the (empty) state file may exist — no part file was fetched.
            downloaded = [f for f in os.listdir(self.dest) if not f.startswith(".fgstate")]
            self.assertEqual(downloaded, [])

    def test_pause_with_a_stuck_worker_refuses_resume(self):
        """A worker that ignores stop_event must not get a second writer."""
        class StuckDL(threading.Thread):
            def __init__(self, session, url, dest_dir, on_progress, stop_event,
                         log=None, known=None):
                super().__init__(daemon=True)
                self.name = fast.filename_from_url(url)
                self.dest = os.path.join(dest_dir, self.name)
                self.status = "waiting"
                self.total = 999
                self.on_total = lambda t: None

            def run(self):
                with open(self.dest, "wb") as fh:
                    fh.write(b"s" * 16)
                time.sleep(30)      # deliberately deaf to stop_event
                self.status = "done"

        with mock.patch.object(fast, "PartDownloader", StuckDL):
            job = self.engine.add(slug="stuck", title="Stuck", lane="fast", dest=self.dest)
            job["_parts"] = ["https://fuckingfast.co/stuck#s1.rar"]
            self.assertTrue(self.engine.start(job["id"]))
            time.sleep(0.1)
            with mock.patch.object(enginemod, "_join_threads", lambda ts, t: None):
                self.assertTrue(self.engine.pause(job["id"]))
            self.assertTrue(
                self.engine._fast[job["id"]].orphaned,
                "pause pretended the worker had stopped",
            )
            self.assertFalse(self.engine.resume(job["id"]),
                             "resume started a second writer on the same part")

    def test_dead_orphan_handle_is_reaped_on_next_start(self):
        """An orphan whose worker died on its own must not block the job forever."""
        class OkDL(threading.Thread):
            def __init__(self, session, url, dest_dir, on_progress, stop_event,
                         log=None, known=None):
                super().__init__(daemon=True)
                self.name = fast.filename_from_url(url)
                self.dest = os.path.join(dest_dir, self.name)
                self.status = "waiting"
                self.total = 4
                self.on_total = lambda t: None

            def run(self):
                with open(self.dest, "wb") as fh:
                    fh.write(b"r" * 4)
                self.status = "done"

        with mock.patch.object(fast, "PartDownloader", OkDL):
            job = self.engine.add(slug="reap", title="Reap", lane="fast", dest=self.dest)
            job["_parts"] = ["https://fuckingfast.co/reap#r1.rar"]

            # A handle flagged orphaned, whose threads have all exited.
            dead = enginemod._FastJob(job_id=job["id"], dest=self.dest)
            dead.orphaned = True
            dead.gate_open = False      # every worker of that set has returned
            with self.engine._lock:
                self.engine._fast[job["id"]] = dead

            self.assertTrue(self.engine.start(job["id"]), "dead orphan blocked the start")
            self._wait(job["id"], "done")

    def test_pause_pending_does_not_swallow_a_later_start(self):
        """A pause that lands during a start which then aborts must not stick."""
        class OkDL(threading.Thread):
            def __init__(self, session, url, dest_dir, on_progress, stop_event,
                         log=None, known=None):
                super().__init__(daemon=True)
                self.name = fast.filename_from_url(url)
                self.dest = os.path.join(dest_dir, self.name)
                self.status = "waiting"
                self.total = 4
                self.on_total = lambda t: None

            def run(self):
                with open(self.dest, "wb") as fh:
                    fh.write(b"t" * 4)
                self.status = "done"

        with mock.patch.object(fast, "PartDownloader", OkDL):
            job = self.engine.add(slug="leak", title="Leak", lane="fast", dest=self.dest)
            # First start aborts: no links yet. A pause arrives during it.
            with self.engine._lock:
                self.engine._starting.add(job["id"])
            self.engine.pause(job["id"])
            with self.engine._lock:
                self.engine._starting.discard(job["id"])
            self.assertFalse(self.engine.start(job["id"]))
            self.assertEqual(self.engine.job(job["id"])["status"], "error"
                             if self.engine.job(job["id"])["status"] == "error" else "paused")

            # Links resolved later: the stale flag must not force a pause again.
            self.engine.set_parts(job["id"], ["https://fuckingfast.co/leak#l1.rar"])
            self.assertTrue(self.engine.start(job["id"]),
                            "a stale pause flag swallowed the real start")
            self._wait(job["id"], "done")

    def test_remove_refuses_while_an_orphan_worker_is_alive(self):
        """A job whose worker is still writing must not vanish from the list."""
        class StuckDL(threading.Thread):
            def __init__(self, session, url, dest_dir, on_progress, stop_event,
                         log=None, known=None):
                super().__init__(daemon=True)
                self.name = fast.filename_from_url(url)
                self.dest = os.path.join(dest_dir, self.name)
                self.status = "waiting"
                self.total = 9
                self.on_total = lambda t: None

            def run(self):
                with open(self.dest, "wb") as fh:
                    fh.write(b"u" * 8)
                time.sleep(30)
                self.status = "done"

        with mock.patch.object(fast, "PartDownloader", StuckDL):
            job = self.engine.add(slug="keep", title="Keep", lane="fast", dest=self.dest)
            job["_parts"] = ["https://fuckingfast.co/keep#k1.rar"]
            self.assertTrue(self.engine.start(job["id"]))
            time.sleep(0.1)
            with mock.patch.object(enginemod, "_join_threads", lambda ts, t: None):
                self.engine.pause(job["id"])
            self.assertFalse(self.engine.remove(job["id"]),
                             "remove() dropped a job that was still writing files")
            self.assertIsNotNone(self.engine.job(job["id"]))

    def test_one_failed_part_marks_the_whole_set(self):
        """Mixed outcome: one dead part must not report a partial .rar set as done."""
        class MixedDL(threading.Thread):
            def __init__(self, session, url, dest_dir, on_progress, stop_event,
                         log=None, known=None):
                super().__init__(daemon=True)
                self.name = fast.filename_from_url(url)
                self.dest = os.path.join(dest_dir, self.name)
                self.status = "waiting"
                self.total = 4
                self.on_total = lambda t: None
                self._bad = "bad" in url

            def run(self):
                if self._bad:
                    self.status = "error"
                    return
                # Only the good part sleeps, so the failure lands while it is
                # still transferring — the real shape of this bug.
                time.sleep(0.2)
                with open(self.dest, "wb") as fh:
                    fh.write(b"v" * 4)
                self.status = "done"

        with mock.patch.object(fast, "PartDownloader", MixedDL):
            job = self.engine.add(slug="mix", title="Mix", lane="fast", dest=self.dest)
            job["_parts"] = [
                "https://fuckingfast.co/good#g1.rar",
                "https://fuckingfast.co/bad#b1.rar",
            ]
            self.engine.start(job["id"])
            # The error lands while the good part is still transferring, so the
            # job would stay "running" if the closing condition only fired when
            # `finished == total_parts`.
            time.sleep(0.5)
            self.assertEqual(self.engine.job(job["id"])["status"], "error",
                             "a failed part did not stop the job")
            # Nothing may still be registered for this job once it ended.
            self.assertNotIn(job["id"], self.engine._fast)

        self.assertEqual(self.engine.job(job["id"])["status"], "error")
        self.assertTrue(os.path.exists(os.path.join(self.dest, "g1.rar")),
                        "the good part was thrown away")

    def test_a_part_that_fails_early_still_ends_the_job(self):
        """The failure lands first; the survivor must not keep it "running"."""
        class EarlyFailDL(threading.Thread):
            def __init__(self, session, url, dest_dir, on_progress, stop_event,
                         log=None, known=None):
                super().__init__(daemon=True)
                self.name = fast.filename_from_url(url)
                self.dest = os.path.join(dest_dir, self.name)
                self.status = "waiting"
                self.total = 4
                self.on_total = lambda t: None
                self._bad = "bad" in url
                self._stop = stop_event

            def run(self):
                if self._bad:
                    self.status = "error"
                    return
                # Long enough that the failure is definitely recorded first.
                for _ in range(40):
                    if self._stop.is_set():
                        self.status = "cancelled"
                        return
                    time.sleep(0.01)
                with open(self.dest, "wb") as fh:
                    fh.write(b"w" * 4)
                self.status = "done"

        with mock.patch.object(fast, "PartDownloader", EarlyFailDL):
            job = self.engine.add(slug="early", title="Early", lane="fast", dest=self.dest)
            job["_parts"] = [
                "https://fuckingfast.co/bad#b1.rar",
                "https://fuckingfast.co/good#g1.rar",
            ]
            self.engine.start(job["id"])
            deadline = time.time() + 5
            while time.time() < deadline:
                if self.engine.job(job["id"])["status"] == "error":
                    break
                time.sleep(0.02)
            self.assertEqual(
                self.engine.job(job["id"])["status"], "error",
                "the job never closed after an early part failure",
            )
            self.assertNotIn(job["id"], self.engine._fast)

    def test_more_parts_than_connections_all_get_fetched(self):
        """Every worker must keep pulling from the queue, not exit after one part.

        With 5 parts and 2 connections, a worker that returns after its first
        part leaves parts 3-5 untouched and the job stuck at "running".
        """
        fetched: list[str] = []

        class OkDL(threading.Thread):
            def __init__(self, session, url, dest_dir, on_progress, stop_event,
                         log=None, known=None):
                super().__init__(daemon=True)
                self.name = fast.filename_from_url(url)
                self.dest = os.path.join(dest_dir, self.name)
                self.status = "waiting"
                self.total = 4
                self.on_total = lambda t: None
                fetched.append(self.name)

            def run(self):
                time.sleep(0.02)
                with open(self.dest, "wb") as fh:
                    fh.write(b"x" * 4)
                self.status = "done"

        with mock.patch.object(fast, "PartDownloader", OkDL):
            job = self.engine.add(slug="many", title="Many", lane="fast", dest=self.dest)
            job["_parts"] = [
                f"https://fuckingfast.co/p{i}#p{i}.rar" for i in range(5)
            ]
            self.engine.start(job["id"])
            self._wait(job["id"], "done", timeout=10)

        self.assertEqual(len(fetched), 5, f"only {len(fetched)} of 5 parts were fetched")
        self.assertNotIn(job["id"], self.engine._fast)

    def test_pause_does_not_overwrite_an_abort_error(self):
        """A job that died mid-transfer stays "error" even if pause is called."""
        class SlowFailDL(threading.Thread):
            def __init__(self, session, url, dest_dir, on_progress, stop_event,
                         log=None, known=None):
                super().__init__(daemon=True)
                self.name = fast.filename_from_url(url)
                self.dest = os.path.join(dest_dir, self.name)
                self.status = "waiting"
                self.total = 4
                self.on_total = lambda t: None
                self._stop = stop_event
                self._bad = "bad" in url

            def run(self):
                if self._bad:
                    self.status = "error"
                    return
                for _ in range(30):
                    if self._stop.is_set():
                        self.status = "cancelled"
                        return
                    time.sleep(0.01)
                with open(self.dest, "wb") as fh:
                    fh.write(b"y" * 4)
                self.status = "done"

        with mock.patch.object(fast, "PartDownloader", SlowFailDL):
            job = self.engine.add(slug="ab", title="AB", lane="fast", dest=self.dest)
            job["_parts"] = [
                "https://fuckingfast.co/bad#b1.rar",
                "https://fuckingfast.co/good#g1.rar",
            ]
            self.engine.start(job["id"])
            time.sleep(0.05)
            # The user hits pause while the job is already failing.
            self.engine.pause(job["id"])
            time.sleep(0.6)

        self.assertEqual(self.engine.job(job["id"])["status"], "error",
                         "pause overwrote the abort verdict")

    def _failing_job(self, dl_cls, *, parts=3, connections=1):
        with mock.patch.object(fast, "PartDownloader", dl_cls):
            engine = enginemod.Engine(self.dir, on_event=lambda k, p: None,
                                      connections=connections)
            job = engine.add(slug="fail", title="Fail", lane="fast", dest=self.dest)
            job["_parts"] = [
                f"https://fuckingfast.co/p{i}#p{i}.rar" for i in range(parts)
            ]
            engine.start(job["id"])
            deadline = time.time() + 5
            while time.time() < deadline:
                if engine.job(job["id"])["status"] in ("done", "error", "cancelled"):
                    break
                time.sleep(0.02)
            status = engine.job(job["id"])["status"]
            registered = job["id"] in engine._fast
            engine.shutdown()
        return status, registered

    def test_a_downloader_that_raises_ends_the_job(self):
        """An exception before/inside start() must not leave the job "running".

        Note: raising inside run() would NOT reach the engine's except block —
        the thread machinery swallows it and join() simply returns — so the
        raise has to happen in the constructor or in start().
        """
        class CtorRaiseDL(threading.Thread):
            def __init__(self, *a, **kw):
                raise RuntimeError("ctr boom")

        status, registered = self._failing_job(CtorRaiseDL, parts=3)
        self.assertEqual(status, "error")
        self.assertFalse(registered, "a dead failed job stayed registered")

        class StartRaiseDL(threading.Thread):
            def __init__(self, session, url, dest_dir, on_progress, stop_event,
                         log=None, known=None):
                super().__init__(daemon=True)
                self.name = fast.filename_from_url(url)
                self.dest = os.path.join(dest_dir, self.name)
                self.status = "waiting"
                self.total = 4
                self.on_total = lambda t: None

            def start(self):
                raise RuntimeError("start boom")

            def join(self, timeout=None):
                return None

        status, registered = self._failing_job(StartRaiseDL, parts=3)
        self.assertEqual(status, "error")
        self.assertFalse(registered)

    def test_a_done_with_nothing_written_is_not_success(self):
        """'done' with no bytes on disk must not count as a finished part."""
        class ClaimedDoneDL(threading.Thread):
            def __init__(self, session, url, dest_dir, on_progress, stop_event,
                         log=None, known=None):
                super().__init__(daemon=True)
                self.name = fast.filename_from_url(url)
                self.dest = os.path.join(dest_dir, self.name)
                self.status = "waiting"
                self.total = 0
                self.on_total = lambda t: None

            def run(self):
                self.status = "done"      # writes no file at all

        status, registered = self._failing_job(ClaimedDoneDL, parts=1)
        self.assertEqual(status, "error", "an empty part was accepted as done")
        self.assertFalse(registered)

    def test_a_part_with_a_non_terminal_status_is_not_a_success(self):
        """A downloader that gives up silently must not be counted as a tick."""
        class SilentDL(threading.Thread):
            def __init__(self, session, url, dest_dir, on_progress, stop_event,
                         log=None, known=None):
                super().__init__(daemon=True)
                self.name = fast.filename_from_url(url)
                self.dest = os.path.join(dest_dir, self.name)
                self.status = "waiting"
                self.total = 4
                self.on_total = lambda t: None

            def run(self):
                self.status = "downloading"   # never terminal, writes nothing
                time.sleep(0.02)

        status, registered = self._failing_job(SilentDL)
        self.assertEqual(status, "error", "an unfinished part was reported as done")
        self.assertFalse(registered)

    def test_a_short_file_is_not_a_finished_part(self):
        """A part shorter than its recorded size is truncation, not success."""
        class ShortDL(threading.Thread):
            def __init__(self, session, url, dest_dir, on_progress, stop_event,
                         log=None, known=None):
                super().__init__(daemon=True)
                self.name = fast.filename_from_url(url)
                self.dest = os.path.join(dest_dir, self.name)
                self.status = "waiting"
                self.total = 100
                self.on_total = lambda t: None

            def run(self):
                with open(self.dest, "wb") as fh:
                    fh.write(b"z" * 10)      # 10 of 100 bytes
                self.status = "done"

        status, registered = self._failing_job(ShortDL)
        self.assertEqual(status, "error", "a truncated part was reported as done")
        self.assertFalse(registered)

    def test_an_unmeasurable_part_never_writes_a_negative_byte_count(self):
        """`size = -1` is an internal "unknown" marker, not a byte count."""
        class VanishingDL(threading.Thread):
            def __init__(self, session, url, dest_dir, on_progress, stop_event,
                         log=None, known=None):
                super().__init__(daemon=True)
                self.name = fast.filename_from_url(url)
                self.dest = os.path.join(dest_dir, self.name)
                self.status = "waiting"
                self.total = 4
                self.on_total = lambda t: None

            def run(self):
                with open(self.dest, "wb") as fh:
                    fh.write(b"q" * 4)
                self.status = "done"

        real_getsize = os.path.getsize

        def exploding_getsize(path):
            if str(path).endswith("g1.rar"):
                raise OSError("measure failed")
            return real_getsize(path)

        with mock.patch.object(fast, "PartDownloader", VanishingDL):
            with mock.patch.object(enginemod.os.path, "getsize", exploding_getsize):
                job = self.engine.add(slug="neg", title="Neg", lane="fast", dest=self.dest)
                job["_parts"] = [
                    "https://fuckingfast.co/good#g1.rar",
                    "https://fuckingfast.co/ok#g2.rar",
                ]
                self.engine.start(job["id"])
                self._wait(job["id"], "error", timeout=8)

        with open(os.path.join(self.dest, f".fgstate-{job['id']}.json"), encoding="utf-8") as fh:
            parts = json.load(fh)["parts"]
        self.assertTrue(all(v["done"] >= 0 for v in parts.values()),
                        f"a negative byte count reached the state file: {parts}")
        self.assertGreaterEqual(self.engine.job(job["id"])["progress"]["done"], 0)

    def test_state_record_clamps_a_negative_done(self):
        """Defence in depth: no caller may store a negative byte count."""
        from fg import state as fgstate

        data = {"version": 1, "slug": "x", "lane": "fast", "parts": {}}
        fgstate.record(data, "k", name="a.rar", total=10, done=-1, status="error")
        self.assertEqual(data["parts"]["k"]["done"], 0)

    def test_reconcile_survives_a_file_that_vanishes_mid_stat(self):
        """exists() then getsize() can still fail: that must not crash the engine."""
        from fg import state as fgstate

        for name in ("a.rar", "b.rar", "c.rar"):
            with open(os.path.join(self.dest, name), "wb") as fh:
                fh.write(b"1234567")
        data = {"parts": {n: {"name": n, "done": 7, "total": 7} for n in ("a.rar", "b.rar", "c.rar")}}
        real_getsize = os.path.getsize

        def exploding(path):
            if str(path).endswith("b.rar"):
                raise OSError("gone")
            return real_getsize(path)

        with mock.patch.object(fgstate.os.path, "getsize", exploding):
            out = fgstate.reconcile(self.dest, data)
        self.assertEqual(out["parts"]["b.rar"]["done"], 7, "the vanished part was mangled")

    def test_a_half_started_worker_set_is_reaped_once_its_worker_exits(self):
        """A partial Thread.start() must not wedge the job into permanent refusal.

        Reproduces the real sequence at the engine level: two workers are
        created, the first runs, the second refuses to start. `active` must
        count the one that really ran, and once it returns the handle must be
        closed and dropped so the job can be started again.
        """
        gate = threading.Event()
        real_thread = threading.Thread
        real_start = real_thread.start

        class SlowDL(real_thread):
            def __init__(self, session, url, dest_dir, on_progress, stop_event,
                         log=None, known=None):
                super().__init__(daemon=True)
                self.name = fast.filename_from_url(url)
                self.dest = os.path.join(dest_dir, self.name)
                self.status = "waiting"
                self.total = 4
                self.on_total = lambda t: None

            def run(self):
                time.sleep(0.2)          # still winding down when start fails
                gate.wait(5)

        # Only the *second* engine worker is made to refuse to start. The
        # engine's workers are the only threads created with target=worker and
        # daemon=True inside a running start().
        def start_then_fail(thread, *a, **kw):
            if getattr(thread, "_alita_ban", False):
                raise RuntimeError("resource limit")
            return real_start(thread, *a, **kw)

        with mock.patch.object(fast, "PartDownloader", SlowDL), \
                mock.patch.object(real_thread, "start", start_then_fail):
            job = self.engine.add(slug="half", title="Half", lane="fast", dest=self.dest)
            job["_parts"] = [
                "https://fuckingfast.co/a#a1.rar",
                "https://fuckingfast.co/b#b1.rar",
            ]
            self.engine.connections = 2
            # Ban the engine's *second* worker thread. Threads are created in
            # start(), so the ban is applied by wrapping the factory.
            created = []
            original_thread = threading.Thread

            def factory(*a, **kw):
                t = original_thread(*a, **kw)
                if kw.get("target") is not None and not isinstance(t, SlowDL):
                    created.append(t)
                    if len(created) == 2:
                        t._alita_ban = True
                return t

            with mock.patch.object(threading, "Thread", factory):
                with self.assertRaises(RuntimeError):
                    self.engine.start(job["id"])

            handle = self.engine._fast.get(job["id"])
            self.assertIsNotNone(handle, "the half-started handle was not kept")
            self.assertTrue(handle.orphaned, "the survivor was not flagged")
            self.assertEqual(handle.active, 1,
                             "active counted more workers than really started")

            gate.set()
            deadline = time.time() + 10
            while time.time() < deadline:
                if self.engine._fast.get(job["id"]) is None:
                    break
                time.sleep(0.01)
            self.assertIsNone(self.engine._fast.get(job["id"]),
                              "the job never recovered after its survivor exited")

    def test_a_failed_start_never_reports_done_and_never_blocks_forever(self):
        """A partial start must end "error", and the survivors must not wedge it.

        Two shapes are covered: one where the launched worker already
        returned (`active == 0`) and one where it is still unwinding when the
        next start() fails. The job must publish "error" in both, and must be
        startable again once the survivor has stopped.
        """
        gate = threading.Event()

        class InstantDL(threading.Thread):
            def __init__(self, session, url, dest_dir, on_progress, stop_event,
                         log=None, known=None):
                super().__init__(daemon=True)
                self.name = fast.filename_from_url(url)
                self.dest = os.path.join(dest_dir, self.name)
                self.status = "waiting"
                self.total = 4
                self.on_total = lambda t: None

            def run(self):
                with open(self.dest, "wb") as fh:
                    fh.write(b"x" * 4)
                self.status = "done"

        class SlowDL(InstantDL):
            def run(self):
                gate.wait(5)
                with open(self.dest, "wb") as fh:
                    fh.write(b"x" * 4)
                self.status = "done"

        def run_case(downloader, wait_before_fail: float):
            real_thread = threading.Thread
            created = []

            def factory(*a, **kw):
                t = real_thread(*a, **kw)
                if kw.get("target") is not None:
                    created.append(t)
                    if len(created) == 2:
                        t._alita_ban = True
                return t

            real_start = real_thread.start

            def start_then_fail(thread, *a, **kw):
                if getattr(thread, "_alita_ban", False):
                    time.sleep(wait_before_fail)
                    raise RuntimeError("resource limit")
                return real_start(thread, *a, **kw)

            with mock.patch.object(fast, "PartDownloader", downloader), \
                    mock.patch.object(threading, "Thread", factory), \
                    mock.patch.object(real_thread, "start", start_then_fail):
                engine = enginemod.Engine(self.dir, on_event=lambda k, p: None,
                                          connections=4)
                job = engine.add(slug="half", title="Half", lane="fast", dest=self.dest)
                job["_parts"] = [
                    f"https://fuckingfast.co/p{i}#p{i}.rar" for i in range(6)
                ]
                with self.assertRaises(RuntimeError):
                    engine.start(job["id"])
                gate.set()          # let any survivor finish promptly
                deadline = time.time() + 20
                while time.time() < deadline:
                    if engine._fast.get(job["id"]) is None:
                        break
                    time.sleep(0.02)
                status = engine.job(job["id"])["status"]
                self.assertIsNone(engine._fast.get(job["id"]),
                                  "the job never recovered after a failed start")
                self.assertTrue(engine.start(job["id"]),
                                "start() still refused after the survivor stopped")
                engine.shutdown()
            return status

        self.assertEqual(run_case(InstantDL, 0.0), "error",
                         "a failed start was reported as success")
        gate.clear()
        self.assertEqual(run_case(SlowDL, 0.2), "error",
                         "a failed start with a live worker was left non-terminal")

    def test_a_failed_last_launch_is_not_reported_as_done(self):
        """`launched` must count only start() calls that returned.

        With 2 parts and 2 connections, an instant first worker finished its
        part while the second start() failed. Counting the attempt before it
        succeeded made the set look complete, and the job was published as
        "done" with one part missing.
        """
        class InstantDL(threading.Thread):
            def __init__(self, session, url, dest_dir, on_progress, stop_event,
                         log=None, known=None):
                super().__init__(daemon=True)
                self.name = fast.filename_from_url(url)
                self.dest = os.path.join(dest_dir, self.name)
                self.status = "waiting"
                self.total = 4
                self.on_total = lambda t: None

            def run(self):
                with open(self.dest, "wb") as fh:
                    fh.write(b"x" * 4)
                self.status = "done"

        real_thread = threading.Thread
        created = []

        def factory(*a, **kw):
            t = real_thread(*a, **kw)
            if kw.get("target") is not None and not isinstance(t, InstantDL):
                created.append(t)
                if len(created) == 2:
                    t._alita_ban = True
            return t

        real_start = real_thread.start

        def start_then_fail(thread, *a, **kw):
            if getattr(thread, "_alita_ban", False):
                raise RuntimeError("resource limit")
            return real_start(thread, *a, **kw)

        with mock.patch.object(fast, "PartDownloader", InstantDL), \
                mock.patch.object(threading, "Thread", factory), \
                mock.patch.object(real_thread, "start", start_then_fail):
            engine = enginemod.Engine(self.dir, on_event=lambda k, p: None,
                                      connections=2)
            job = engine.add(slug="last", title="Last", lane="fast", dest=self.dest)
            job["_parts"] = [
                "https://fuckingfast.co/a#a1.rar",
                "https://fuckingfast.co/b#b1.rar",
            ]
            with self.assertRaises(RuntimeError):
                engine.start(job["id"])
            deadline = time.time() + 10
            while time.time() < deadline:
                if engine.job(job["id"])["status"] not in ("queued", "running"):
                    break
                time.sleep(0.02)
            status = engine.job(job["id"])["status"]
            engine.shutdown()
        self.assertEqual(status, "error", "a missing part was reported as success")

    def test_a_lane_that_raises_before_registering_still_ends_terminal(self):
        """A crash in load/reconcile must not leave the job "queued" forever."""
        from fg import state as fgstate

        job = self.engine.add(slug="boom", title="Boom", lane="fast", dest=self.dest)
        job["_parts"] = ["https://fuckingfast.co/a#a1.rar"]
        with mock.patch.object(fgstate, "reconcile", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                self.engine.start(job["id"])
        self.assertEqual(self.engine.job(job["id"])["status"], "error")
        self.assertIn("boom", self.engine.job(job["id"]).get("error", ""))

    def test_a_finishing_attempt_cannot_overwrite_a_retry_started_in_the_gap(self):
        """The terminal status is claimed under the engine lock, not after.

        Popping the handle and writing the status later left a window where a
        retry could register and start, and then be overwritten by the older
        attempt's terminal state.
        """
        job = self.engine.add(slug="gap", title="Gap", lane="fast", dest=self.dest)
        handle = enginemod._FastJob(job_id=job["id"], dest=self.dest)
        handle.failed = 0
        handle.total_parts = 1
        self.engine._fast[job["id"]] = handle

        # A retry slips in as soon as the old handle stops owning the job:
        # simulate by replacing the registry entry between pop and write.
        real_set_status = self.engine._set_status
        started_new = {"done": False}

        def set_status(job_id, status, **fields):
            # Called from inside the engine lock now, so the retry has to be
            # injected here and must survive: if the claim were made outside
            # the lock, this newer owner would be overwritten afterwards.
            if status == "done" and not started_new["done"]:
                started_new["done"] = True
                newer = enginemod._FastJob(job_id=job_id, dest=self.dest)
                self.engine._fast[job_id] = newer
            return real_set_status(job_id, status, **fields)

        with mock.patch.object(self.engine, "_set_status", side_effect=set_status):
            self.engine._finish_fast(handle)

        self.assertTrue(started_new["done"], "the terminal status was never written")
        self.assertIn(job["id"], self.engine._fast,
                      "the retry's handle was dropped by the older attempt")
        self.assertEqual(self.engine._terminal_emitted.get(job["id"]), True)

    def test_removing_an_idle_job_does_not_pause_the_next_start(self):
        """remove() claims the start slot; pause() must not leave a queued pause."""
        job = self.engine.add(slug="idle", title="Idle", lane="fast", dest=self.dest)
        self.assertTrue(self.engine.remove(job["id"]))
        again = self.engine.add(slug="idle", title="Idle", lane="fast", dest=self.dest)
        self.assertNotIn(job["id"], self.engine._pause_pending,
                         "remove() left a queued pause that would block the next start")
        self.assertIsNotNone(again)

    def test_a_retry_after_a_terminal_status_can_reach_its_own_terminal_state(self):
        """The once-only guard is per attempt, not per job id.

        Job ids are deterministic (`<slug>-<lane>`), so a retry reuses the id.
        Leaving the guard set made the second attempt publish nothing at all.
        """
        from fg import state as fgstate

        class InstantDL(threading.Thread):
            def __init__(self, session, url, dest_dir, on_progress, stop_event,
                         log=None, known=None):
                super().__init__(daemon=True)
                self.name = fast.filename_from_url(url)
                self.dest = os.path.join(dest_dir, self.name)
                self.status = "waiting"
                self.total = 4
                self.on_total = lambda t: None

            def run(self):
                with open(self.dest, "wb") as fh:
                    fh.write(b"x" * 4)
                self.status = "done"

        job = self.engine.add(slug="retry", title="Retry", lane="fast", dest=self.dest)
        job["_parts"] = ["https://fuckingfast.co/a#a1.rar"]

        with mock.patch.object(fgstate, "reconcile", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                self.engine.start(job["id"])
        self.assertEqual(self.engine.job(job["id"])["status"], "error")

        with mock.patch.object(fast, "PartDownloader", InstantDL):
            self.assertTrue(self.engine.start(job["id"]), "the retry was refused")
            deadline = time.time() + 10
            while time.time() < deadline:
                if self.engine.job(job["id"])["status"] in ("done", "error", "cancelled"):
                    break
                time.sleep(0.02)
            status = self.engine.job(job["id"])["status"]
        self.assertEqual(status, "done", "the retried job never reached a terminal state")
        self.assertEqual(self.engine.job(job["id"]).get("error", ""), "",
                         "a stale error message survived a successful retry")

    def test_a_failed_start_publishes_exactly_one_terminal_event(self):
        """The engine promises one terminal status per job — even when start() re-raises.

        `_start_fast` closes the job itself and then raises; `start()`'s error
        fallback must not publish a second one.
        """
        from fg import state as fgstate

        events: list = []
        engine = enginemod.Engine(self.dir, on_event=lambda k, p: events.append((k, p)),
                                  connections=2)
        job = engine.add(slug="once", title="Once", lane="fast", dest=self.dest)
        job["_parts"] = ["https://fuckingfast.co/a#a1.rar"]
        events.clear()
        with mock.patch.object(fgstate, "reconcile", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                engine.start(job["id"])
        time.sleep(0.2)
        terminal = [p for k, p in events
                    if k == "job" and isinstance(p, dict)
                    and p.get("status") in ("done", "error", "cancelled")]
        self.assertEqual(len(terminal), 1,
                         f"expected exactly one terminal event, got {len(terminal)}")
        self.assertEqual(engine.job(job["id"])["status"], "error")
        engine.shutdown()

    def test_one_worker_draining_the_queue_does_not_orphan_its_siblings(self):
        """If t1 finishes every part alone, later threads must not start into a closed job.

        Closing on `active == 0` alone let a single instant worker publish a
        terminal status before t2..tN had even been launched, which allowed a
        second handle (and a second writer) on the same files.
        """
        fetched: list[str] = []

        class InstantDL(threading.Thread):
            def __init__(self, session, url, dest_dir, on_progress, stop_event,
                         log=None, known=None):
                super().__init__(daemon=True)
                self.name = fast.filename_from_url(url)
                self.dest = os.path.join(dest_dir, self.name)
                self.status = "waiting"
                self.total = 4
                self.on_total = lambda t: None
                fetched.append(self.name)

            def run(self):
                with open(self.dest, "wb") as fh:
                    fh.write(b"x" * 4)
                self.status = "done"

        with mock.patch.object(fast, "PartDownloader", InstantDL):
            engine = enginemod.Engine(self.dir, on_event=lambda k, p: None,
                                      connections=4)
            job = engine.add(slug="drain", title="Drain", lane="fast", dest=self.dest)
            job["_parts"] = [f"https://fuckingfast.co/p{i}#p{i}.rar" for i in range(6)]
            engine.start(job["id"])
            deadline = time.time() + 10
            while time.time() < deadline:
                if engine.job(job["id"])["status"] not in ("running", "queued"):
                    break
                time.sleep(0.02)
            status = engine.job(job["id"])["status"]
            engine.shutdown()

        self.assertEqual(status, "done")
        self.assertEqual(len(fetched), 6, f"only {len(fetched)} of 6 parts were fetched")
        from fg import state as fgstate

        with open(fgstate.state_path(self.dest, job["id"]), encoding="utf-8") as fh:
            parts = json.load(fh)["parts"]
        self.assertTrue(all(v["status"] == "done" for v in parts.values()))

    def test_a_corrupt_state_file_cannot_strand_a_worker(self):
        """Non-numeric done/total in .fgstate must not raise inside the worker."""
        from fg import state as fgstate

        path = os.path.join(self.dest, ".fgstate-junk-fast.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({
                "version": 1, "slug": "junk", "lane": "fast",
                "parts": {
                    "a": {"name": "a.rar", "total": "n/a", "done": "banyak", "status": "??"},
                    "b": "not-a-dict",
                },
            }, fh)
        data = fgstate.load(self.dest, "junk-fast", slug="junk")
        self.assertNotIn("b", data["parts"])
        self.assertEqual(data["parts"]["a"]["done"], 0)
        self.assertEqual(data["parts"]["a"]["total"], 0)
        self.assertEqual(data["parts"]["a"]["status"], "partial")

    def test_probe_total_rejects_non_positive_values(self):
        """`bytes 0-0/-1` or garbage must read as "unknown", not as a byte count."""
        self.assertEqual(fast._positive_or_zero("-1"), 0)
        self.assertEqual(fast._positive_or_zero("abc"), 0)
        self.assertEqual(fast._positive_or_zero(""), 0)
        self.assertEqual(fast._positive_or_zero("524288000"), 524288000)

    def test_reported_error_when_all_parts_fail(self):
        class BadDL(threading.Thread):
            def __init__(self, session, url, dest_dir, on_progress, stop_event,
                         log=None, known=None):
                super().__init__(daemon=True)
                self.name = fast.filename_from_url(url)
                self.dest = os.path.join(dest_dir, self.name)
                self.status = "waiting"
                self.total = 0
                self.on_total = lambda t: None

            def run(self):
                self.status = "error"

        with mock.patch.object(fast, "PartDownloader", BadDL):
            job = self.engine.add(slug="bad", title="Bad", lane="fast", dest=self.dest)
            job["_parts"] = ["https://fuckingfast.co/z#part1.rar"]
            self.engine.start(job["id"])
            self._wait(job["id"], "error")

    def test_readd_does_not_reset_a_finished_job(self):
        """Re-adding a game must not turn its 100% row back into 0% "queued"."""
        job = self.engine.add(slug="hk3", title="HK3", lane="fast", dest=self.dest)
        jobsmod.set_progress(self.engine.data, job["id"], done=500, total=500)
        self.engine._set_status(job["id"], "done")

        again = self.engine.add(slug="hk3", title="HK3 v2", lane="fast", dest=self.dest)
        self.assertEqual(again["status"], "done", "re-add reset the status")
        self.assertEqual(again["progress"], {"done": 500, "total": 500})
        self.assertEqual(again["title"], "HK3 v2")
        self.assertEqual(len(self.engine.all_jobs()), 1)

    def test_resume_after_restart_without_links_stays_resumable(self):
        """A job restored from disk lost its expiring links — that is paused, not broken."""
        job = self.engine.add(slug="hk4", title="HK4", lane="fast", dest=self.dest)
        jobsmod.set_progress(self.engine.data, job["id"], done=2048, total=8192)
        self.engine._set_status(job["id"], "paused")

        revived = enginemod.Engine(self.dir, on_event=lambda k, p: None, connections=2)
        restored = revived.job(job["id"])
        self.assertEqual(restored["status"], "paused")
        self.assertEqual(restored["progress"]["total"], 8192, "total lost on restart")
        self.assertNotIn("_parts", restored, "resolve links leaked into jobs.json")

        self.assertFalse(revived.start(job["id"]))
        self.assertEqual(revived.job(job["id"])["status"], "paused")
        revived.shutdown()
        self.engine.all_jobs()

    def test_transient_links_never_reach_disk(self):
        """jobs.json must not carry resolved URLs whose tokens expire in minutes."""
        job = self.engine.add(slug="hk5", title="HK5", lane="fast", dest=self.dest)
        job["_parts"] = ["https://fuckingfast.co/secret#p1.rar"]
        job["_magnet"] = "magnet:?xt=urn:btih:deadbeef"
        self.engine.save()

        with open(jobsmod.jobs_path(self.dir), encoding="utf-8") as fh:
            raw = fh.read()
        self.assertNotIn("secret", raw, "_parts was written to jobs.json")
        self.assertNotIn("deadbeef", raw, "_magnet was written to jobs.json")
        self.assertIn("hk5", raw)

    def test_shutdown_marks_running_jobs_paused(self):
        class HangingDL(threading.Thread):
            def __init__(self, session, url, dest_dir, on_progress, stop_event,
                         log=None, known=None):
                super().__init__(daemon=True)
                self.name = fast.filename_from_url(url)
                self.dest = os.path.join(dest_dir, self.name)
                self.status = "waiting"
                self.total = 0
                self.on_total = lambda t: None
                self._stop = stop_event

            def run(self):
                for _ in range(200):
                    if self._stop.is_set():
                        self.status = "cancelled"
                        return
                    time.sleep(0.02)

        with mock.patch.object(fast, "PartDownloader", HangingDL):
            job = self.engine.add(slug="hk4", title="HK4", lane="fast", dest=self.dest)
            job["_parts"] = ["https://fuckingfast.co/q#part1.rar"]
            self.engine.start(job["id"])
            time.sleep(0.1)
            self.engine.shutdown()
            self._wait(job["id"], "paused")


if __name__ == "__main__":
    unittest.main()


class TorrentProgressTests(unittest.TestCase):
    """Regression: the torrent row reported fabricated bytes.

    A 140 GB repack at 1% showed "1.4 GB downloaded" because the engine
    multiplied the repack size by the percentage instead of reading aria2c's
    counters. Byte counts must come from aria2c or not be shown at all.
    """

    def test_summary_line_keeps_real_byte_counts(self) -> None:
        from fg import torrent

        p = torrent.TorrentProgress()
        torrent._apply_line(p, "[#2089cf 30MiB/2.7GiB(1%) CN:4 SD:2 DL:1.2MiB ETA:40m]")
        self.assertEqual(p.pct, 1)
        self.assertEqual(p.total_bytes, int(2.7 * 1024 ** 3))
        self.assertEqual(p.done_bytes, 30 * 1024 ** 2)

    def test_terabyte_sizes_are_parsed(self) -> None:
        from fg import torrent

        p = torrent.TorrentProgress()
        torrent._apply_line(p, "[#a1 1.5TiB/1.5TiB(100%) CN:8 DL:0B]")
        self.assertEqual(p.pct, 100)
        self.assertGreater(p.total_bytes, 1024 ** 4)

    def test_metadata_line_keeps_known_bytes(self) -> None:
        """A "0B/0B" line carries no payload size, so it must not erase one.

        Zeroing the counters here made the row fall back to a percentage guess
        right after it had been showing real byte counts.
        """
        from fg import torrent

        p = torrent.TorrentProgress()
        torrent._apply_line(p, "[#a1 30MiB/2.7GiB(1%) CN:4 DL:1.2MiB]")
        before = (p.done_bytes, p.total_bytes)
        torrent._apply_line(p, "[#a1 0B/0B(0%) CN:0 DL:0B]")
        self.assertEqual((p.done_bytes, p.total_bytes), before)
        self.assertGreater(p.total_bytes, 0)

    def test_engine_never_multiplies_size_by_percent(self) -> None:
        """Bytes come from aria2c, so a fresh torrent shows zero, not 1.4 GB."""
        import inspect

        from fg import engine

        src = inspect.getsource(engine.Engine._torrent_tick)
        self.assertNotIn("total * pct", src)
        self.assertIn("done_bytes", src)


class TorrentDetailTests(unittest.TestCase):
    """Torrents have files and trackers, not HTTP parts."""

    SAMPLE = (
        "*** BitTorrent File Information ***\n"
        "Announce:\n"
        " udp://tracker.opentrackr.org:1337/announce\n"
        " udp://tracker.torrent.eu.org:451/announce\n"
        "Files:\n"
        "idx|path/length\n"
        "===+===========================================================================\n"
        "  1|./Big Buck Bunny/Big Buck Bunny.en.srt\n"
        "   |140B (140)\n"
        "---+---------------------------------------------------------------------------\n"
        "  2|./Big Buck Bunny/Big Buck Bunny.mp4\n"
        "   |263MiB (276,134,947)\n"
    )

    def test_files_and_sizes_parsed(self) -> None:
        from fg import torrent

        files = torrent.parse_show_files(self.SAMPLE)
        self.assertEqual(len(files), 2)
        names = [n for n, _ in files]
        self.assertTrue(any(n.endswith(".mp4") for n in names))
        sizes = dict(files)
        self.assertEqual(sizes["./Big Buck Bunny/Big Buck Bunny.mp4"], 276134947)

    def test_trackers_parsed_despite_indent(self) -> None:
        from fg import torrent

        hosts = torrent.parse_trackers(self.SAMPLE)
        self.assertIn("tracker.opentrackr.org:1337", hosts)
        self.assertIn("tracker.torrent.eu.org:451", hosts)

    def test_control_file_prefers_torrent_over_control(self) -> None:
        """--show-files rejects `.aria2`; picking it kept the panel empty."""
        import os
        import tempfile

        from fg import torrent

        d = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(d, ignore_errors=True))
        aria = os.path.join(d, "Some Game.aria2")
        tor = os.path.join(d, "info.torrent")
        open(aria, "w").close()
        open(tor, "w").close()
        # The control file is newer; it must still lose.
        os.utime(aria, None)
        self.assertEqual(torrent._control_file(d), tor)


class HostSelectionTests(unittest.TestCase):
    """Mirrors must never offer a hoster the lane cannot download from.

    FitGirl publishes datanodes/filekeeper copies too. Those pages need a
    JS-driven two-step form, so every part failed with "not a fuckingfast url"
    once the picker started offering them.
    """

    def test_only_supported_hosts_are_collected(self) -> None:
        from fg import site

        text = ("https://datanodes.to/aa/x.part1.rar "
                "https://fuckingfast.co/bb#x.part1.rar "
                "https://filekeeper.net/cc/x.part1.rar")
        hosts = site.parts_by_host(text)
        self.assertEqual(list(hosts), ["fuckingfast"])
        self.assertEqual(len(hosts["fuckingfast"]), 1)

    def test_supported_host_matches_what_fast_can_parse(self) -> None:
        from fg import fast, site

        for host in site.HOSTS:
            self.assertEqual(site.find_host_parts(f"https://{host}.co/abc#n.rar", host),
                             [f"https://{host}.co/abc#n.rar"])
        # Every offered link must resolve through the download lane.
        self.assertEqual(fast.file_id("https://fuckingfast.co/abc#n.rar"), "abc")


class ProgressHintTests(unittest.TestCase):
    """A full bar has to mean finished."""

    def test_hint_is_capped_below_complete(self) -> None:
        from fg import downloads

        job = {"lane": "torrent", "_pct": 100}
        self.assertLess(downloads._pct("running", 0, 0, job), 100)
        self.assertEqual(downloads._pct("done", 0, 0, job), 100)

    def test_real_bytes_win_over_hint(self) -> None:
        from fg import downloads

        job = {"lane": "torrent", "_pct": 90}
        self.assertAlmostEqual(downloads._pct("running", 50, 100, job), 50.0)


class DescribeRetryTests(unittest.TestCase):
    """--show-files must be retried without spawning a process every tick.

    An empty parse was cached as final, so a torrent whose metadata arrived
    late never showed its file table. Retrying every poll tick was the earlier
    bug (one aria2c every 400 ms). Both are covered here.
    """

    SAMPLE = ("Announce:\n udp://tracker.opentrackr.org:1337/announce\nFiles:\n"
              "idx|path/length\n  1|./big.mp4\n   |263MiB (276,134,947)\n")

    def test_empty_then_success_then_cached(self) -> None:
        import fg.torrent as mod

        calls = {"n": 0}

        def fake(_path, timeout=15):
            calls["n"] += 1
            return "" if calls["n"] == 1 else self.SAMPLE

        old_run, old_ctl = mod._run_show_files, mod._control_file
        mod._run_show_files = fake
        mod._control_file = lambda _dest: "/tmp/info.torrent"
        self.addCleanup(setattr, mod, "_run_show_files", old_run)
        self.addCleanup(setattr, mod, "_control_file", old_ctl)

        h = mod.TorrentJob.__new__(mod.TorrentJob)
        h.dest = "/tmp"
        h._described = False
        h._describe_next = 0.0
        h._describe_backoff = 3.0
        h.progress = mod.TorrentProgress()

        self.assertEqual(h.describe(), ([], []))
        self.assertFalse(h._described, "empty parse must not lock the cache")

        # Second call inside the backoff window must not spawn anything.
        h.describe()
        self.assertEqual(calls["n"], 1)

        h._describe_next = 0.0
        files, trackers = h.describe()
        self.assertEqual(len(files), 1)
        self.assertEqual(len(trackers), 1)
        self.assertTrue(h._described)

        h.describe()  # served from cache
        self.assertEqual(calls["n"], 2)
