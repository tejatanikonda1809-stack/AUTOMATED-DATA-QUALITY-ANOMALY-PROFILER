"""In-process background job tracker for asynchronous file upload, parsing, and analysis."""
import logging
import threading
import time
import uuid
from typing import Callable, Optional

logger = logging.getLogger(__name__)

_lock = threading.Lock()
_jobs: dict[str, dict] = {}
_JOB_TTL_SECONDS = 3600  # Clean up completed/failed jobs older than 1 hour


def _prune_old_jobs_locked(now: float):
    expired = [
        jid for jid, job in _jobs.items()
        if job.get("status") in ("completed", "failed")
        and (now - job.get("updated_at", now)) > _JOB_TTL_SECONDS
    ]
    for jid in expired:
        _jobs.pop(jid, None)


def create_job(session_id: str, dataset_key: str, job_type: str) -> str:
    """Register a new upload/processing job and return its unique ID."""
    job_id = str(uuid.uuid4())
    now = time.time()
    with _lock:
        _prune_old_jobs_locked(now)
        _jobs[job_id] = {
            "job_id": job_id,
            "session_id": session_id,
            "dataset": dataset_key,
            "job_type": job_type,
            "status": "queued",
            "progress": 5,
            "stage": "queued",
            "message": "Queued for processing...",
            "error": None,
            "result": None,
            "created_at": now,
            "updated_at": now,
        }
    return job_id


def update_job(
    job_id: str,
    *,
    status: Optional[str] = None,
    progress: Optional[int] = None,
    stage: Optional[str] = None,
    message: Optional[str] = None,
    result: Optional[dict] = None,
    error: Optional[str] = None,
):
    """Update status/progress fields for an existing background job."""
    with _lock:
        job = _jobs.get(job_id)
        if not job:
            return
        if status is not None:
            job["status"] = status
        if progress is not None:
            job["progress"] = max(0, min(100, int(progress)))
        if stage is not None:
            job["stage"] = stage
        if message is not None:
            job["message"] = message
        if result is not None:
            job["result"] = result
        if error is not None:
            job["error"] = error
        job["updated_at"] = time.time()


def get_job(job_id: str) -> Optional[dict]:
    """Return a snapshot of job progress and (when completed) result."""
    with _lock:
        job = _jobs.get(job_id)
        if not job:
            return None
        return {
            "job_id": job["job_id"],
            "session_id": job["session_id"],
            "dataset": job["dataset"],
            "job_type": job["job_type"],
            "status": job["status"],
            "progress": job["progress"],
            "stage": job["stage"],
            "message": job["message"],
            "error": job["error"],
            "result": job["result"] if job["status"] == "completed" else None,
        }


def start_background_job(job_id: str, target_fn: Callable[[], None]):
    """Run target_fn in a daemon thread and capture unhandled errors onto the job."""
    def _runner():
        try:
            target_fn()
        except Exception as exc:
            logger.exception("Background upload/processing job %s failed", job_id)
            update_job(
                job_id,
                status="failed",
                progress=100,
                stage="failed",
                message="Processing failed.",
                error=str(exc) or "Unexpected error while processing file.",
            )

    thread = threading.Thread(target=_runner, name=f"cleancore-job-{job_id[:8]}", daemon=True)
    thread.start()
    return thread
