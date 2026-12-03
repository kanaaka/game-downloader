"""Tests for the resume / part-select / torrent-progress work.

No network: every test builds its own temp dir and fake state. The GUI dialog
is exercised only for row construction, since a Tk window needs a display.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fg import state as fgstate  # noqa: E402
from fg import torrent  # noqa: E402


class StateTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp()

    def test_record_keeps_total_when_probe_returns_zero(self) -> None:
        """A later failed probe must not erase a size we already learned."""
        s = fgstate.load(self.dir)
        fgstate.record(s, "k1", name="p1.rar", total=500, done=100, status="partial")
        fgstate.record(s, "k1", name="p1.rar", total=0, done=120, status="partial")
        self.assertEqual(s["parts"]["k1"]["total"], 500)
        self.assertEqual(s["parts"]["k1"]["done"], 120)

    def test_save_load_roundtrip(self) -> None:
        s = fgstate.load(self.dir)
        fgstate.record(s, "k1", name="p1.rar", total=1000, done=1000, status="done")
        fgstate.save(self.dir, s)
        again = fgstate.load(self.dir)
        self.assertEqual(again["parts"]["k1"]["total"], 1000)
        self.assertEqual(again["parts"]["k1"]["status"], "done")

    def test_corrupt_state_does_not_raise(self) -> None:
        with open(fgstate.state_path(self.dir), "w", encoding="utf-8") as fh:
            fh.write("{not json")
        s = fgstate.load(self.dir)
        self.assertEqual(s["parts"], {})

    def test_reconcile_trusts_filesystem(self) -> None:
        """A file deleted behind our back must be re-marked as partial."""
        s = fgstate.load(self.dir)
        fgstate.record(s, "k1", name="gone.rar", total=100, done=100, status="done")
        fgstate.reconcile(self.dir, s)
        self.assertEqual(s["parts"]["k1"]["done"], 0)
        self.assertEqual(s["parts"]["k1"]["status"], "partial")

    def test_reconcile_marks_truncated_file_partial(self) -> None:
        path = os.path.join(self.dir, "short.rar")
        with open(path, "wb") as fh:
            fh.write(b"x" * 30)
        s = fgstate.load(self.dir)
        fgstate.record(s, "k1", name="short.rar", total=100, done=100, status="done")
        fgstate.reconcile(self.dir, s)
        self.assertEqual(s["parts"]["k1"]["done"], 30)
        self.assertEqual(s["parts"]["k1"]["status"], "partial")

    def test_save_is_atomic_no_tmp_left(self) -> None:
        s = fgstate.load(self.dir)
        fgstate.record(s, "k1", name="p.rar", total=10, done=5)
        fgstate.save(self.dir, s)
        leftovers = [f for f in os.listdir(self.dir) if f.startswith(".fgstate-")]
        self.assertEqual(leftovers, [])
        with open(fgstate.state_path(self.dir), encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["parts"]["k1"]["total"], 10)


class PartSelectTest(unittest.TestCase):
    def test_complete_requires_known_total(self) -> None:
        """An unknown-size file is never assumed complete."""
        from fg.partselect import PartRow

        r = PartRow(key="k", name="n", url="u", total=0, done=100, on_disk=True)
        self.assertFalse(r.complete)
        r.total = 100
        self.assertTrue(r.complete)

    def test_build_rows_default_selection_is_unfinished(self) -> None:
        from fg import fast, partselect

        d = tempfile.mkdtemp()
        urls = [
            "https://fuckingfast.co/AAAA#done.rar",
            "https://fuckingfast.co/BBBB#partial.rar",
            "https://fuckingfast.co/CCCC#new.rar",
        ]
        with open(os.path.join(d, "done.rar"), "wb") as fh:
            fh.write(b"x" * 50)
        with open(os.path.join(d, "partial.rar"), "wb") as fh:
            fh.write(b"x" * 20)
        st = {
            "AAAA": {"name": "done.rar", "total": 50, "done": 50, "status": "done"},
            "BBBB": {"name": "partial.rar", "total": 50, "done": 50, "status": "done"},
            "CCCC": {"name": "new.rar", "total": 50, "done": 0, "status": ""},
        }
        rows = partselect.build_rows(urls, d, st)
        self.assertEqual(len(rows), 3)
        self.assertTrue(rows[0].complete)      # matches recorded size
        self.assertFalse(rows[1].complete)     # truncated on disk -> not complete
        self.assertEqual(rows[1].done, 20)     # filesystem wins over state
        self.assertFalse(rows[2].complete)
        # keys are stable ids, independent of filename
        self.assertEqual([r.key for r in rows], [fast.file_id(u) for u in urls])


class TorrentTest(unittest.TestCase):
    def test_parse_summary(self) -> None:
        p = torrent.TorrentProgress()
        ok = torrent._parse_summary(
            "[#1b2c3d 45MiB/1.2GiB(3%) CN:8 DL:2.1MiB ETA:4m32s]", p
        )
        self.assertTrue(ok)
        self.assertEqual(p.pct, 3)
        self.assertEqual(p.eta, "4m32s")

    def test_percent_line(self) -> None:
        self.assertEqual(torrent.parse_progress_line("[#x 1MiB/2MiB(50%)]"), 50)
        self.assertIsNone(torrent.parse_progress_line("no percent here"))

    def test_exit_codes_are_explained(self) -> None:
        self.assertIn("overwrite", torrent.explain_exit(13))
        self.assertIn("checksum", torrent.explain_exit(32))
        self.assertTrue(torrent.explain_exit(999))

    def test_final_status_never_reports_success_on_failure(self) -> None:
        """The old bug: a failed aria2c printed 'SELESAI'. It must not."""

        class FakeProc:
            def __init__(self, rc: int) -> None:
                self.returncode = rc
                self.stdout = None

        job = torrent.TorrentJob.__new__(torrent.TorrentJob)
        job.proc = FakeProc(13)
        job.dest = "/tmp"
        job.progress = torrent.TorrentProgress()
        final = torrent.final_status(job)
        self.assertEqual(final.status, "error")
        self.assertTrue(final.error)


if __name__ == "__main__":
    unittest.main(verbosity=2)
