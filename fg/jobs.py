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

import json
import os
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


def load(config_dir: str | os.PathLike[str]) -> dict[str, Any]:
    """Return the registry. Never raises: a broken file yields an empty list."""
    try:
        with open(jobs_path(config_dir), "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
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
    return data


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
def make_id(slug: str, lane: str) -> str:
    """Stable id for (game, lane).

    Not `uuid4`: the same game downloaded by torrent after a cancelled fast
    attempt must be a *different* job (the artifacts are different), while a
    restart must *not* duplicate the existing one. Deriving the id from the
    pair gives both properties for free.
    """
    return f"{slug}-{lane}"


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
        "id": make_id(slug, lane),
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
    keep = {"created", "status", "progress", "error", "started", "finished"}
    merged = {k: v for k, v in job.items() if k not in keep}
    merged["created"] = existing.get("created", now)
    merged["updated"] = now
    for field in ("status", "progress", "error", "started", "finished"):
        if field in existing:
            merged[field] = existing[field]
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
    prev_total = int(prog.get("total") or 0)
    prog["done"] = max(0, int(done or 0))
    prog["total"] = int(total) if total else prev_total
    job["updated"] = time.time()
    return job


# --------------------------------------------------------------------------- #
# queries used by the UI
# --------------------------------------------------------------------------- #
def ordered(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Newest job first — the row a user just added is the one they look at."""
    return sorted(
        data.get("jobs", []),
        key=lambda j: (j.get("created") or 0, j.get("id") or ""),
        reverse=True,
    )


def percent(job: dict[str, Any]) -> float:
    prog = job.get("progress") or {}
    total = int(prog.get("total") or 0)
    done = int(prog.get("done") or 0)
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
    prog = job.get("progress") or {}
    total = int(prog.get("total") or 0)
    done = int(prog.get("done") or 0)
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
        dest = job.get("dest") or ""
        if not dest or job.get("status") == "done":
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
