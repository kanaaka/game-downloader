"""Download job registry — the backbone of multi-game downloading.

The old design kept one `.fgstate.json` per destination folder, which welded
one folder to one game: a second download into the same folder overwrote the
first one's slug and part table. That is fine for a single-download app and
useless for a download manager, so jobs move up a level.

Layout of `<config>/jobs.json`:

    {
      "version": 1,
      "jobs": [
        {
          "id": "bloodborne-fast-1733...",   # stable, derived from slug+lane
          "slug": "bloodborne",
          "title": "Bloodborne: GOTY Edition, v1.09",
          "lane": "fast",                    # 'fast' | 'torrent'
          "dest": "/home/u/Games/Bloodborne",
          "size": 32000000000,               # repack size, bytes, 0 if unknown
          "parts_expected": 8,               # how many parts the site listed
          "created": 1733...,                # epoch seconds
          "updated": 1733...,
          "status": "queued",                # queued|running|paused|done|error|cancelled
          "progress": {"done": 0, "total": 0} # bytes, best effort mirror of part state
        }
      ]
    }

Part-level detail stays where it already lives and works: `<dest>/.fgstate.json`.
This module only owns the *list* of jobs and their coarse status, so the part
resume logic in `fg/state.py` keeps operating byte-for-byte as before.

Writes are atomic (tmp + os.replace) for the same reason the part state is:
a kill -9 in the middle of a save must not cost the whole job list.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import tempfile
import time
from typing import Any

VERSION = 1
JOBS_NAME = "jobs.json"

# Statuses that mean "the worker is not supposed to be running right now".
IDLE = ("queued", "paused", "done", "error", "cancelled")


# --------------------------------------------------------------------------- #
# storage
# --------------------------------------------------------------------------- #
def jobs_path(config_dir: str | os.PathLike[str]) -> str:
    return os.path.join(str(config_dir), JOBS_NAME)


def _empty() -> dict[str, Any]:
    return {"version": VERSION, "jobs": []}


def migrate(data: dict[str, Any]) -> dict[str, Any]:
    """Rewrite pre-destination ids (`<slug>-<lane>`) to the current scheme.

    Jobs written by an earlier build carry an id without the destination. Left
    alone they stay usable but never match a newly built id, so pressing
    Download again would add a second job for the same folder — the exact
    duplicate this scheme exists to prevent. The stored `dest` is enough to
    rebuild a matching id; progress lives in the folder's state file, which is
    unaffected.
    """
    jobs = data.get("jobs")
    if not isinstance(jobs, list):
        return data
    # `load()` promises never to raise: an id that is not a string (a list in a
    # hand-edited or half-written file) used to blow up here and take the whole
    # registry — and therefore every page — with it.
    jobs = [j for j in jobs if isinstance(j, dict) and isinstance(j.get("id"), str)]
    data["jobs"] = jobs
    for job in jobs:
        if not isinstance(job.get("dest"), str):
            job["dest"] = ""
        _norm_progress(job)
        for field in ("created", "updated"):
            job[field] = _stamp(job.get(field))
        job["size"] = _count(job.get("size"))
    ids = {j["id"] for j in jobs}
    for job in jobs:
        slug, lane, dest = job.get("slug"), job.get("lane"), job.get("dest")
        if not (isinstance(slug, str) and isinstance(lane, str) and isinstance(dest, str)):
            continue
        if not (slug and lane and dest):
            continue
        want = make_id(slug, lane, dest)
        if job.get("id") == want:
            # Normalise even when the id already matches: `old_ids: 5` in a
            # hand-edited file used to sail straight through to state.load(),
            # where iterating it raised TypeError.
            previous = job.get("old_ids")
            if not isinstance(previous, list):
                previous = []
            job["old_ids"] = [x for x in previous if isinstance(x, str) and x]
            job["dest_key"] = dest_key(dest)
            continue
        if want in ids:
            continue          # a migrated twin already exists: leave both
        # Only real strings: a hand-edited `old_ids: 5` used to raise here and
        # break the promise that load() never throws.
        previous = job.get("old_ids")
        if not isinstance(previous, list):
            previous = []
        kept = [x for x in previous if isinstance(x, str) and x]
        job["old_ids"] = kept + [job["id"]]
        job["id"] = want
        job["dest_key"] = dest_key(dest)
        ids.add(want)
    return data


def load(config_dir: str | os.PathLike[str]) -> dict[str, Any]:
    """Return the registry. Never raises: a broken file yields an empty list."""
    try:
        with open(jobs_path(config_dir), "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError, RecursionError):
        # RecursionError: `json` gives up on deeply nested input (a truncated
        # write cannot do this, but a corrupt/hostile file can), and that
        # escaped `load()` and stopped the whole app from starting.
        return _empty()
    if not isinstance(data, dict):
        return _empty()
    data.setdefault("version", VERSION)
    jobs = data.get("jobs")
    if not isinstance(jobs, list):
        jobs = []
    # Drop anything that is not a job dict, so one corrupt entry cannot break
    # every page that iterates the list.
    data["jobs"] = [j for j in jobs if isinstance(j, dict) and j.get("id")]
    # A file written by an older build may still carry the transient cache.
    for job in data["jobs"]:
        for key in PERSIST_DROP:
            job.pop(key, None)
    return migrate(data)


PERSIST_DROP = ("_parts", "_magnet")


def serializable(data: dict[str, Any]) -> dict[str, Any]:
    """Copy of the registry with transient keys stripped.

    `_parts` and `_magnet` hold resolve URLs whose tokens expire in minutes.
    Writing them to disk both leaks the transient cache into a file the UI
    reads back and resurrects dead links after a restart, so the copy is taken
    here rather than trusting every caller to keep them off the job dict.
    """
    out = dict(data)
    jobs = []
    for job in data.get("jobs", []):
        if not isinstance(job, dict):
            continue
        jobs.append({k: v for k, v in job.items() if k not in PERSIST_DROP})
    out["jobs"] = jobs
    return out


def save(config_dir: str | os.PathLike[str], data: dict[str, Any]) -> None:
    """Atomic write. Raises OSError so the caller can surface the failure."""
    directory = str(config_dir)
    os.makedirs(directory, exist_ok=True)
    path = jobs_path(directory)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".jobs-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(serializable(data), fh, indent=2, ensure_ascii=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# --------------------------------------------------------------------------- #
# job construction
# --------------------------------------------------------------------------- #
def dest_key(dest: str) -> str:
    """Fold a destination path into something stable and filesystem-free."""
    try:
        norm = os.path.realpath(os.path.abspath(os.path.expanduser(str(dest))))
    except (AttributeError, OSError, ValueError):
        norm = os.path.abspath(str(dest) or ".")
    digest = hashlib.sha1(norm.encode("utf-8", "surrogatepass")).hexdigest()
    tail = re.sub(r"[^a-z0-9]+", "-", os.path.basename(norm).lower()).strip("-")
    return f"{tail[:24]}-{digest[:8]}" if tail else digest[:8]


def make_id(slug: str, lane: str, dest: str = "") -> str:
    """Stable id for (game, lane, destination).

    Not `uuid4`: the same game downloaded by torrent after a cancelled fast
    attempt must be a *different* job (the artifacts are different), while a
    restart must *not* duplicate the existing one. Deriving the id from those
    three gives all of it for free.

    The destination is part of the id because a job owns exactly one folder:
    without it, choosing another folder for the same game reused the id, the
    registry pointed at the new folder while the old worker kept writing to the
    old one, and a later resume looked for its state in the wrong place.
    """
    # Sanitising the slug for the id is not enough on its own: `a/b` and `a-b`
    # both clean to `a-b`, and two DIFFERENT games would then share one
    # registry entry. The short hash of the RAW slug keeps them apart, exactly
    # like `detail.folder_for` does for the folder name.
    raw = str(slug or "")
    safe_slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", raw).strip("-") or "game"
    tag = hashlib.sha1(raw.encode("utf-8", "surrogatepass")).hexdigest()[:8]
    safe_lane = re.sub(r"[^a-z]+", "", str(lane or "").lower()) or "fast"
    base = f"{safe_slug[:48]}-{tag}-{safe_lane}"
    return f"{base}-{dest_key(dest)}" if dest else base


def new_job(
    *,
    slug: str,
    title: str,
    lane: str,
    dest: str,
    size: int = 0,
    parts_expected: int = 0,
    now: float | None = None,
) -> dict[str, Any]:
    ts = time.time() if now is None else now
    return {
        "id": make_id(slug, lane, dest),
        "dest_key": dest_key(dest),
        "slug": slug,
        "title": title,
        "lane": lane,
        "dest": dest,
        "size": int(size or 0),
        "parts_expected": int(parts_expected or 0),
        "created": ts,
        "updated": ts,
        "status": "queued",
        "progress": {"done": 0, "total": 0},
    }


def get(data: dict[str, Any], job_id: str) -> dict[str, Any] | None:
    for job in data.get("jobs", []):
        if job.get("id") == job_id:
            return job
    return None


def upsert(data: dict[str, Any], job: dict[str, Any]) -> dict[str, Any]:
    """Insert or replace a job by id, carrying live state forward on a match.

    A re-add must not look like a fresh download: resetting `status` to
    "queued" and `progress` to 0 made a finished or half-downloaded game sit
    in the list at 0% the moment the caller touched it again. `created` is kept
    so the list order does not jump, and transient keys on the *existing* entry
    survive because they are the ones a running worker is using.
    """
    existing = get(data, job["id"])
    now = time.time()
    if existing is None:
        job.setdefault("created", now)
        job["updated"] = now
        data.setdefault("jobs", []).append(job)
        return job
    # `keep` lists the keys taken from the EXISTING entry rather than from the
    # re-added one. Adding `old_ids` here without also copying it back (below)
    # silently dropped the pointer to the state file the progress lives in, so
    # a re-add re-downloaded finished parts from zero.
    keep = {"created", "status", "progress", "error", "started", "finished",
            "old_ids", "dest_key"}
    merged = {k: v for k, v in job.items() if k not in keep}
    merged["created"] = existing.get("created", now)
    merged["updated"] = now
    for field in ("status", "progress", "error", "started", "finished"):
        if field in existing:
            merged[field] = existing[field]
    # Union of previous ids: whichever side first recorded them, they survive.
    # `dest_key` is a pure function of `dest`, so the re-added value wins.
    ids = [x for x in (existing.get("old_ids") or []) if isinstance(x, str) and x]
    for extra in job.get("old_ids") or []:
        if isinstance(extra, str) and extra and extra not in ids:
            ids.append(extra)
    merged["old_ids"] = ids
    merged["dest_key"] = job.get("dest_key") or existing.get("dest_key") or dest_key(
        merged.get("dest") or existing.get("dest") or ""
    )
    for key in PERSIST_DROP:
        if key in existing:
            merged[key] = existing[key]
    existing.clear()
    existing.update(merged)
    return existing


def update(data: dict[str, Any], job_id: str, **fields: Any) -> dict[str, Any] | None:
    job = get(data, job_id)
    if job is None:
        return None
    job.update(fields)
    job["updated"] = time.time()
    return job


def remove(data: dict[str, Any], job_id: str) -> bool:
    jobs = data.get("jobs", [])
    for i, job in enumerate(jobs):
        if job.get("id") == job_id:
            del jobs[i]
            return True
    return False


# Largest integer that survives a round trip through a float. Sizes and byte
# counters are compared and multiplied as floats elsewhere, so anything above
# this cannot be represented and is useless — and a 400-digit value in
# jobs.json raised OverflowError deep inside the torrent poller.
MAX_COUNT = 2 ** 53


def _count(value: Any) -> int:
    """A non-negative, representable int from anything `jobs.json` might hold.

    Values read off disk can be hand-edited or corrupt-but-valid JSON
    (`Infinity`, "abc", a list). `set_progress` runs inside the worker's write
    lock, so an exception there killed the worker and left the job "running".
    """
    if isinstance(value, bool):
        return 0
    if isinstance(value, float) and not math.isfinite(value):
        return 0
    try:
        num = int(value or 0)
    except (TypeError, ValueError, OverflowError):
        return 0
    return min(max(0, num), MAX_COUNT)


def _stamp(value: Any) -> float:
    """A finite float timestamp; NaN/inf/"abc"/10**400 all collapse to 0."""
    if isinstance(value, bool):
        return 0.0
    try:
        num = float(value)     # OverflowError for a 400-digit integer
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return num if math.isfinite(num) else 0.0


def set_progress(
    data: dict[str, Any], job_id: str, *, done: int, total: int
) -> dict[str, Any] | None:
    """Mirror byte progress onto the job, never letting `total` shrink to 0.

    Same rule as fg/state.py: a later probe that fails returns 0, and adopting
    it would wipe the denominator the user is watching.
    """
    job = get(data, job_id)
    if job is None:
        return None
    prog = job.get("progress")
    if not isinstance(prog, dict):
        prog = {}
        job["progress"] = prog
    prev_total = _count(prog.get("total"))
    prog["done"] = _count(done)
    prog["total"] = _count(total) or prev_total
    job["updated"] = time.time()
    return job


# --------------------------------------------------------------------------- #
# queries used by the UI
# --------------------------------------------------------------------------- #
def ordered(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Newest job first — the row a user just added is the one they look at.

    `created` comes from disk: a hand-edited string made this raise, and
    `all_jobs()` is called on every Download click, so one bad job stopped
    every game from starting.
    """
    return sorted(
        data.get("jobs", []),
        key=lambda job: (_stamp(job.get("created")), _stamp(job.get("updated"))),
        reverse=True,
    )


def _norm_progress(job: dict[str, Any]) -> None:
    """Every reader of `progress` may trust it is a dict of bounded ints."""
    prog = job.get("progress")
    if not isinstance(prog, dict):
        prog = {}
        job["progress"] = prog
    for field in ("done", "total"):
        if field in prog:
            prog[field] = _count(prog[field])


def percent(job: dict[str, Any]) -> float:
    prog = job.get("progress")
    if not isinstance(prog, dict):
        prog = {}
    total = _count(prog.get("total"))
    done = _count(prog.get("done"))
    if job.get("status") == "done":
        return 100.0
    if total <= 0:
        return 0.0
    return max(0.0, min(100.0, done * 100.0 / total))


def active(data: dict[str, Any]) -> list[dict[str, Any]]:
    return [j for j in data.get("jobs", []) if j.get("status") == "running"]


def is_resumable(job: dict[str, Any]) -> bool:
    """True when a paused/error/queued job has something left to fetch."""
    if job.get("status") == "done":
        return False
    prog = job.get("progress")
    if not isinstance(prog, dict):
        prog = {}
    total = _count(prog.get("total"))
    done = _count(prog.get("done"))
    if total and done >= total:
        return False
    return True


def reconcile_dirs(data: dict[str, Any]) -> dict[str, Any]:
    """Mark jobs whose destination folder vanished as `error`.

    Trust the filesystem over the registry, exactly like fg/state.reconcile:
    a user who deletes a half-downloaded game should not keep seeing a job
    that claims to be resumable.
    """
    for job in data.get("jobs", []):
        dest = job.get("dest")
        # A non-string `dest` reached os.path.isdir() and raised TypeError
        # inside Engine.__init__, i.e. the app would not start at all. An empty
        # dest (what migrate() turns junk into) is just as unusable: leaving it
        # "running" showed a zombie row whose Resume wrote to a relative path.
        if not isinstance(dest, str) or not dest:
            if job.get("status") != "done":
                job["status"] = "error"
                job["error"] = job.get("error") or "folder tujuan tidak diketahui"
                job["updated"] = time.time()
            continue
        if job.get("status") == "done":
            continue
        if not os.path.isdir(dest):
            job["status"] = "error"
            job["updated"] = time.time()
            continue
        # Nothing can be running before the engine starts. A job left as
        # "running" is a corpse from a killed process, and showing it as active
        # would have the UI wait forever on a worker that does not exist.
        if job.get("status") == "running":
            job["status"] = "paused"
            job["updated"] = time.time()
    return data
