"""In-process background job tracker for asynchronous file upload, parsing, and analysis."""
import gc
import logging
import threading
import time
import uuid
from typing import Callable, Optional
from backend.utils.validators import DatasetTooLargeError

logger = logging.getLogger(__name__)

_lock = threading.Lock()
_jobs: dict[str, dict] = {}
_JOB_TTL_SECONDS = 3600  # Clean up completed/failed jobs older than 1 hour
_JOB_CONSUMED_TTL_SECONDS = 30  # Release large result payloads soon after status poll
_job_semaphore = threading.BoundedSemaphore(2)


def _prune_old_jobs_locked(now: float):
    expired = []
    for jid, job in _jobs.items():
        status = job.get("status")
        if status in ("completed", "failed"):
            retrieved_at = job.get("retrieved_at")
            if retrieved_at is not None and (now - retrieved_at) > _JOB_CONSUMED_TTL_SECONDS:
                job["result"] = None
            if (now - job.get("updated_at", now)) > _JOB_TTL_SECONDS:
                expired.append(jid)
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
            "status_code": None,
            "result": None,
            "created_at": now,
            "updated_at": now,
            "retrieved_at": None,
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
    status_code: Optional[int] = None,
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
        if status_code is not None:
            job["status_code"] = status_code
        job["updated_at"] = time.time()


def get_job(job_id: str) -> Optional[dict]:
    """Return a snapshot of job progress and (when completed) result."""
    now = time.time()
    with _lock:
        _prune_old_jobs_locked(now)
        job = _jobs.get(job_id)
        if not job:
            return None
        if job["status"] in ("completed", "failed") and job.get("retrieved_at") is None:
            job["retrieved_at"] = now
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
            "status_code": job.get("status_code"),
            "result": job["result"] if job["status"] == "completed" else None,
        }


def start_background_job(job_id: str, target_fn: Callable[[], None]):
    """Run target_fn in a daemon thread with bounded concurrency and memory cleanup."""
    def _runner():
        acquired = _job_semaphore.acquire(timeout=300)
        if not acquired:
            update_job(
                job_id,
                status="failed",
                progress=100,
                stage="failed",
                message="The server is busy or restarting. Please retry in a minute.",
                error="Server job queue is busy.",
                status_code=503,
            )
            return
        try:
            target_fn()
        except DatasetTooLargeError as exc:
            logger.warning("Background job %s rejected oversized dataset: %s", job_id, exc)
            update_job(
                job_id,
                status="failed",
                progress=100,
                stage="failed",
                message=str(exc),
                error=str(exc),
                status_code=413,
            )
        except Exception as exc:
            logger.exception("Background upload/processing job %s failed", job_id)
            update_job(
                job_id,
                status="failed",
                progress=100,
                stage="failed",
                message="Processing failed.",
                error=str(exc) or "Unexpected error while processing file.",
                status_code=400,
            )
        finally:
            _job_semaphore.release()
            gc.collect()

    thread = threading.Thread(target=_runner, name=f"cleancore-job-{job_id[:8]}", daemon=True)
    thread.start()
    return thread
