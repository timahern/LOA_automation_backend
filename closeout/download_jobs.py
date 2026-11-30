#Background jobs for the close-out package download.
#
#Why a job: the backend runs ONE gunicorn sync worker behind a 720s nginx
#timeout, so building a big zip inside a request would freeze the whole app
#for everyone and could time out. Instead: start -> poll -> fetch the zip.
#
#Each job gets its own folder in the SYSTEM temp dir (prefix closeout_zip_).
#It's removed when the zip has been sent, when the job fails, or by
#sweep_stale(): on startup and on every new job, anything older than an hour
#goes, in case a crash ever skipped cleanup. Jobs live in memory only, so a
#restart forgets them; the sweep then clears their folders.
#
#The job id is a random 128-bit token only the starting user sees: the zip
#URL is a plain link (no x-api-key possible), so the id IS the capability,
#same as Sub-Chaser's invoice PDFs.

import logging
import os
import secrets
import shutil
import tempfile
import threading
import time

from closeout import package

logger = logging.getLogger(__name__)

TMP_PREFIX = "closeout_zip_"
STALE_SECONDS = 3600
MAX_RUNNING = 2                    #concurrent builds; a t3.micro has 1 GB of RAM and 2 vCPUs

_JOBS = {}
_LOCK = threading.Lock()


class TooManyJobs(Exception):
    pass


def _tmp_root():
    return tempfile.gettempdir()


def sweep_stale(now=None):

    #delete close-out temp folders older than an hour (by last change), except
    #those of jobs this process is still running. Returns the names removed.

    now = now or time.time()
    removed = []
    with _LOCK:
        active = {j["dir"] for j in _JOBS.values() if j["state"] in ("queued", "running")}
        for job_id in [k for k, j in _JOBS.items() if now - j["created"] > STALE_SECONDS
                       and j["state"] not in ("queued", "running")]:
            del _JOBS[job_id]
    try:
        names = os.listdir(_tmp_root())
    except OSError:
        return removed
    for name in names:
        if not name.startswith(TMP_PREFIX):
            continue
        path = os.path.join(_tmp_root(), name)
        try:
            if path in active or not os.path.isdir(path) or now - os.path.getmtime(path) < STALE_SECONDS:
                continue
            shutil.rmtree(path, ignore_errors=True)
            removed.append(name)
        except OSError:
            logger.exception("close-out: couldn't sweep %s", path)
    if removed:
        logger.info("close-out: swept %d stale package folder(s)", len(removed))
    return removed


def start_job(company_id, project_id, tokens, layout=None):
    sweep_stale()
    with _LOCK:
        if sum(j["state"] in ("queued", "running") for j in _JOBS.values()) >= MAX_RUNNING:
            raise TooManyJobs("Another close-out package is being built. Try again in a minute.")
        job_id = secrets.token_hex(16)
        work_dir = tempfile.mkdtemp(prefix=TMP_PREFIX, dir=_tmp_root())
        _JOBS[job_id] = {
            "state": "queued", "created": time.time(), "dir": work_dir, "project_id": str(project_id),
            "done": 0, "failed": 0, "total": None, "error": None, "result": None, "tokens": tokens,
        }
    thread = threading.Thread(target=_run, args=(job_id, company_id, project_id, tokens,
                                                 layout or package.DEFAULT_LAYOUT),
                              name=f"closeout-zip-{job_id[:8]}", daemon=True)
    with _LOCK:
        _JOBS[job_id]["thread"] = thread
    thread.start()
    return job_id


def _update(job_id, **fields):
    with _LOCK:
        if job_id in _JOBS:
            _JOBS[job_id].update(fields)


def _run(job_id, company_id, project_id, tokens, layout):
    with _LOCK:
        work_dir = _JOBS[job_id]["dir"]
    _update(job_id, state="running")
    try:
        result = package.build_package(
            company_id, project_id, work_dir, tokens=tokens, layout=layout,
            progress=lambda done, failed, total: _update(job_id, done=done, failed=failed, total=total))
        _update(job_id, state="done", result=result, finished=time.time())
    except PermissionError as e:
        _cleanup_dir(work_dir)
        _update(job_id, state="error", error=str(e) or "Not signed in to Procore.", auth=True)
    except Exception as e:
        logger.exception("close-out package job %s failed (project %s)", job_id, project_id)
        _cleanup_dir(work_dir)
        _update(job_id, state="error", error=str(e) if isinstance(e, package.CloseoutFetchError)
                else "Building the package failed.")


def _cleanup_dir(path):
    shutil.rmtree(path, ignore_errors=True)


def job_status(job_id):
    #what the page polls. never paths, URLs or tokens.
    with _LOCK:
        j = _JOBS.get(job_id)
        if j is None:
            return None
        out = {"state": j["state"], "done": j["done"], "failed": j["failed"], "total": j["total"],
               "error": j["error"], "auth_error": bool(j.get("auth"))}
        if j["state"] == "done" and j["result"]:
            out["filename"] = j["result"]["filename"]
            out["failed_files"] = [{"original": f["original"], "reason": f["reason"]}
                                   for f in j["result"]["failed"]]
        return out


def job_tokens(job_id):
    with _LOCK:
        j = _JOBS.get(job_id)
        return j["tokens"] if j else None


def job_zip(job_id):
    #(path, filename) of a finished zip, or None
    with _LOCK:
        j = _JOBS.get(job_id)
        if not j or j["state"] != "done" or not j["result"]:
            return None
        path = j["result"]["zip_path"]
        return (path, j["result"]["filename"]) if os.path.exists(path) else None


def finish(job_id):
    #the zip has been sent (or abandoned): delete its folder and forget the job
    with _LOCK:
        j = _JOBS.pop(job_id, None)
    if j:
        _cleanup_dir(j["dir"])
