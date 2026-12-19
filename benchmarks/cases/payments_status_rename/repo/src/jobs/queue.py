"""Background job queue for our own workers (stored in Redis)."""
import json


def mark_done(redis, job_id: str) -> None:
    job = json.loads(redis.get(f"job:{job_id}"))
    job["status"] = "done"
    redis.set(f"job:{job_id}", json.dumps(job))


def is_failed(job: dict) -> bool:
    return job.get("status") == "failed"
