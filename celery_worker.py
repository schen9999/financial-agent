import os
import ssl
import time
from urllib.parse import urlparse, parse_qs
from dotenv import load_dotenv
load_dotenv()

from celery import Celery

REDIS_URL = os.getenv("REDIS_URL")
if not REDIS_URL:
    raise ValueError("REDIS_URL environment variable is not set")


def _clean_redis_url(url: str) -> tuple[str, bool]:
    """Rebuild a clean Redis URL from parsed components, dropping any query
    params (e.g. legacy ssl_cert_reqs) that newer redis-py rejects."""
    parsed = urlparse(url)
    query_params = parse_qs(parsed.query)
    needs_ssl = parsed.scheme.lower() == "rediss" or "ssl_cert_reqs" in query_params
    scheme = "rediss" if needs_ssl else "redis"
    # Reconstruct without query string; DB number stays in path (e.g. /0)
    clean_url = f"{scheme}://{parsed.netloc}{parsed.path}"
    return clean_url, needs_ssl


_BROKER_URL, _NEEDS_SSL = _clean_redis_url(REDIS_URL)

# Crash recovery. Tested with real kills by crash_test/.
# A brief may run this long before Celery stops it and records an error.
# The slowest brief in eval/runs is 460 s (CPU route, 5bdz5), plus 19 s for
# the first import.
RESEARCH_TIME_LIMIT_S = int(os.getenv("RESEARCH_TIME_LIMIT_S", "600"))
# Redis hands a message to another worker when it stays unacknowledged this
# long. It must be longer than the longest job, or a healthy job runs twice.
# Every worker on this Redis must use the same value.
VISIBILITY_TIMEOUT_S = int(os.getenv("VISIBILITY_TIMEOUT_S", "720"))
if VISIBILITY_TIMEOUT_S <= RESEARCH_TIME_LIMIT_S:
    raise ValueError("VISIBILITY_TIMEOUT_S must be longer than RESEARCH_TIME_LIMIT_S")
# A job that kills its worker every time is given up after this many starts.
MAX_ATTEMPTS = 3
# A running worker looks for expired messages only every 100 s (kombu), so a
# job still unfinished after this long was not picked up again on time.
STALLED_AFTER_S = VISIBILITY_TIMEOUT_S + 180

celery_app = Celery(
    "financial_agent",
    broker=_BROKER_URL,
    backend=_BROKER_URL,
)

celery_app.conf.update(
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    task_track_started=True,
    task_acks_late=True,                # acknowledge after the job, not before
    task_reject_on_worker_lost=True,    # requeue when only the pool process dies
    worker_deduplicate_successful_tasks=True,  # redelivered but already done: skip
    result_backend_always_retry=True,   # a dropped connection must not lose the result
    result_backend_max_retries=8,       # but do not wait forever if Redis is down
    worker_prefetch_multiplier=1,       # do not hold waiting jobs in this worker
    task_time_limit=RESEARCH_TIME_LIMIT_S,
    broker_transport_options={"visibility_timeout": VISIBILITY_TIMEOUT_S},
)

if _NEEDS_SSL:
    _ssl_opts = {"ssl_cert_reqs": ssl.CERT_NONE}
    celery_app.conf.update(
        broker_use_ssl=_ssl_opts,
        redis_backend_use_ssl=_ssl_opts,
    )


def count_attempt(job_id: str) -> int:
    """Count one start of this job. Kept in Redis because the count must
    survive the worker. Raises when the job has used all its attempts."""
    key = f"research-attempts:{job_id}"
    client = celery_app.backend.client  # same Redis and TLS settings as the results
    attempt = client.incr(key)
    client.expire(key, 60 * 60 * 24)
    if attempt > MAX_ATTEMPTS:
        raise RuntimeError(f"gave up: the worker died {MAX_ATTEMPTS} times on this job")
    return attempt


@celery_app.task(bind=True)
def research_task(self, ticker: str) -> dict:
    """
    Async Celery task that runs the financial research agent.
    Submitted via FastAPI and executed by a background worker.
    """
    try:
        attempt = count_attempt(self.request.id)
        self.update_state(state="PROGRESS", meta={"status": f"Researching {ticker}...",
                                                  "attempt": attempt, "started_at": time.time()})
        from agent.core import run_research_checked
        from agent.tracing import tracing_enabled

        if tracing_enabled():
            from langsmith import trace
            with trace(
                name="research_task",
                run_type="chain",
                tags=["full_brief", "async"],
                metadata={"request_type": "full_brief", "async": True, "ticker": ticker},
            ):
                result = run_research_checked(ticker)
        else:
            result = run_research_checked(ticker)
        return {"status": "complete", "ticker": ticker, "brief": result["brief"],
                "numeric_check": result["numeric_check"]}
    except Exception:
        # Just re-raise: Celery records FAILURE with proper exception metadata.
        # Manually calling update_state(state="FAILURE", meta={...}) writes a
        # non-exception payload into the result backend; Celery's own failure
        # handler then can't decode it (KeyError: 'exc_type'), which masks the
        # real traceback and makes every later status read raise ValueError.
        raise