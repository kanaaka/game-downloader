"""Persistent download state, so a crashed or interrupted session can resume.

The whole point is that the *total* size of a part must survive the process.
The original code learned `total` from a ranged probe against the CDN url, and
that url dies with the resolve token — so after a dropped connection the app
had no idea how big the file was and the progress bar went indeterminate.
Recording `total` the first time we see it fixes that permanently.

Layout of `<dest>/.fgstate.json` (legacy, single game per folder):

    {
      "version": 1,
      "slug": "red-dead-redemption",
      "lane": "fast",
      "parts": {
        "<fuckingfast id>": {
          "name": "Red_Dead_..._part01.rar",
          "total": 524288000,
          "done": 524288000,
          "status": "done"        # done | partial | error | skipped
        }
      }
    }

Two games can now be downloaded into the same destination folder, so the file
name is scoped per job:

    <dest>/.fgstate.json            legacy single-game file (still read)
    <dest>/.fgstate-<job_id>.json   one per job, what multi-job mode writes

`job_id` is `<slug>-<lane>`, so `hollow-knight-fast` and `bloodborne-torrent`
each get their own file inside `~/Games` and cannot overwrite each other's part
records. Writes are atomic (tmp file + os.replace) so a kill -9 mid-save cannot
leave half a JSON behind, which would make the whole state unreadable and lose
every part's total at once.
"""
from __future__ import annotations

import json
import math
import os
import tempfile
from typing import Any

STATE_NAME = ".fgstate.json"
VERSION = 1


def _owner_of(path: str) -> str:
    """Slug recorded in a state file, or "" when unknown.

    `owner` must be a real string: `"slug": []` used to read as "" and let any
    game adopt a state file that was not its own.
    """
    try:
        with open(path, "r", encoding="utf-8") as fh:
            owner = json.load(fh).get("slug")
    except (OSError, ValueError, RecursionError, OverflowError, AttributeError):
        return ""
    return owner if isinstance(owner, str) else ""


def state_path(dest_dir: str, job_id: str = "") -> str:
    """Path of a job's state file. No job id means the legacy folder-wide file."""
    if not job_id:
        return os.path.join(dest_dir, STATE_NAME)
    safe = "".join(ch for ch in job_id if ch.isalnum() or ch in "-_.")
    return os.path.join(dest_dir, f".fgstate-{safe}.json")


def load(dest_dir: str, job_id: str = "", slug: str = "",
         old_ids: list[str] | None = None) -> dict[str, Any]:
    """Return the state dict, or a fresh one. Never raises.

    With a `job_id` the per-job file is preferred. An empty result falls back
    to the legacy folder-wide file so a download started before multi-job mode
    is adopted instead of restarted from zero — but only when that file really
    belongs to this game. Adopting it by folder alone handed game B the part
    list of game A, and their byte counters then counted each other.
    """
    path = state_path(dest_dir, job_id)
    if not isinstance(old_ids, (list, tuple)):
        old_ids = ()
    if job_id and not os.path.exists(path) and old_ids:
        # The job id changed twice (destination became part of it, then the
        # slug gained a raw hash). The part records still live under a previous
        # name; look for them before reporting "no progress" and re-downloading
        # finished parts. Each candidate is checked for OWNERSHIP: two games in
        # one folder must never adopt each other's part table.
        for old in old_ids:
            if not isinstance(old, str) or not old:
                continue
            cand = state_path(dest_dir, old)
            if not os.path.exists(cand):
                continue
            owner = _owner_of(cand)
            if owner and owner == slug:
                path = cand
                break
    if job_id and not os.path.exists(path):
        legacy = state_path(dest_dir)
        if os.path.exists(legacy):
            owner = _owner_of(legacy)
            if owner and owner == slug:
                path = legacy
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError, RecursionError, OverflowError):
        # ValueError covers JSONDecodeError AND UnicodeDecodeError: a half-
        # written or wrongly-encoded file used to raise past this handler and
        # crash do_download() *after* the Unduh button was disabled, leaving
        # the UI stuck on "Berjalan…" until a restart.
        data = {}
    if not isinstance(data, dict):
        data = {}
    data.setdefault("version", VERSION)
    data.setdefault("slug", "")
    data.setdefault("lane", "")
    parts = data.get("parts")
    if not isinstance(parts, dict):
        parts = {}
    # A corrupted or hand-edited state file must not be able to raise inside
    # the engine's worker: `int(entry["done"])` blowing up there killed the
    # thread without decrementing `active`, and the job sat at "running".
    for key, ent in list(parts.items()):
        if not isinstance(ent, dict):
            parts.pop(key, None)
            continue
        for field in ("total", "done"):
            try:
                raw = ent.get(field) or 0
                # `json` happily parses Infinity/NaN; int() on either raises
                # OverflowError, which is not a ValueError.
                value = int(raw) if not isinstance(raw, float) or math.isfinite(raw) else 0
            except (TypeError, ValueError, OverflowError):
                value = 0
            ent[field] = max(0, value)
        if ent.get("status") not in ("partial", "done", "error", "cancelled"):
            ent["status"] = "partial"
    data["parts"] = parts
    return data


def save(dest_dir: str, data: dict[str, Any], job_id: str = "") -> None:
    """Atomically write the state file. Failures are logged by the caller."""
    os.makedirs(dest_dir, exist_ok=True)
    path = state_path(dest_dir, job_id)
    fd, tmp = tempfile.mkstemp(dir=dest_dir, prefix=".fgstate-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, ensure_ascii=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def part_entry(data: dict[str, Any], key: str) -> dict[str, Any]:
    parts = data.setdefault("parts", {})
    ent = parts.get(key)
    if not isinstance(ent, dict):
        ent = {}
        parts[key] = ent
    return ent


def record(
    data: dict[str, Any],
    key: str,
    *,
    name: str,
    total: int = 0,
    done: int = 0,
    status: str = "partial",
) -> dict[str, Any]:
    """Update one part's entry in place and return it.

    `total` only ever grows: a later probe that returns 0 must not erase the
    size we already learned, otherwise a resume loses the progress denominator.
    """
    ent = part_entry(data, key)
    ent["name"] = name or ent.get("name", "")
    if total:
        ent["total"] = int(total)
    else:
        ent.setdefault("total", 0)
    # Clamped, not trusted: the engine uses a negative `done` internally to
    # mean "the file could not be measured", and letting that reach the file
    # made the byte sum shorter than the parts it had already finished.
    ent["done"] = max(0, int(done))
    ent["status"] = status
    return ent


def is_complete(ent: dict[str, Any], actual_size: int) -> bool:
    """True when the file on disk matches the size we recorded for it.

    Exact equality, not `>=`: an over-size file is a double-appended stitch
    (two resume runs against the same partial), which is corrupt and must not
    be reported as complete. A missing total means we never learned the size,
    so we cannot claim the file is done.
    """
    total = int(ent.get("total") or 0)
    return bool(total) and actual_size == total


def reconcile(dest_dir: str, data: dict[str, Any]) -> dict[str, Any]:
    """Fix up recorded state against what is actually on disk.

    A file can be deleted behind our back, or truncated by a crash. Trust the
    filesystem over the state file: that is the whole reason to reconcile.
    """
    for key, ent in list(data.get("parts", {}).items()):
        if not isinstance(ent, dict):
            data["parts"].pop(key, None)
            continue
        name = ent.get("name")
        # A hand-edited `"name": 5` reached os.path.join, which raises TypeError
        # outside any handler, and engine.start() then failed outright.
        if not isinstance(name, str) or not name:
            data["parts"].pop(key, None)
            continue
        path = os.path.join(dest_dir, name)
        if not os.path.exists(path):
            if ent.get("done"):
                ent["done"] = 0
            if ent.get("status") == "done":
                ent["status"] = "partial"
            continue
        try:
            size = os.path.getsize(path)
        except OSError:
            continue      # vanished between exists() and stat()
        if size != ent.get("done"):
            ent["done"] = size
        if is_complete(ent, size):
            ent["status"] = "done"
        elif ent.get("status") == "done":
            ent["status"] = "partial"
    return data
