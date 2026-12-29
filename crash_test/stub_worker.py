"""Celery entry point for the crash test: the real worker, with a fake brief.

Started by stack.py as `celery -A crash_test.stub_worker worker ...`.

Real:    celery_worker.py (its Celery app, its settings, its research_task)
Stubbed: agent.core.run_research_checked, which would call paid APIs

research_task imports agent.core only when it runs. Putting a small fake
module in sys.modules first means that import finds the fake one, so
celery_worker.py needs no change.
"""
import json
import os
import signal
import sys
import time
import types

from celery import current_task
from celery.signals import task_success

EVENT_LOG = os.environ["CRASH_EVENT_LOG"]
JOB_SECONDS = float(os.environ["CRASH_JOB_SECONDS"])
PAUSE_BEFORE_ACK = float(os.environ.get("CRASH_PAUSE_BEFORE_ACK", "0"))
POISON_TICKER = "POISON"


def record(event: str, **fields):
    """Append one JSON line. The line is written at once, so it survives SIGKILL."""
    line = json.dumps({"t": time.time(), "event": event, "pid": os.getpid(), **fields})
    with open(EVENT_LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def fake_run_research_checked(ticker: str) -> dict:
    """Same input and output shape as the real function, no network, no model."""
    job_id = current_task.request.id
    record("start", job_id=job_id, ticker=ticker)
    if ticker == POISON_TICKER:
        time.sleep(0.2)
        os.kill(os.getpid(), signal.SIGKILL)  # a job that always kills its worker
    time.sleep(JOB_SECONDS)
    record("finish", job_id=job_id, ticker=ticker)
    return {"brief": f"## {ticker}: stub brief\n\n### Executive Summary\nStub.\n\n### Outlook\nStub.",
            "numeric_check": None}


fake_core = types.ModuleType("agent.core")
fake_core.run_research_checked = fake_run_research_checked
sys.modules["agent.core"] = fake_core

from celery_worker import celery_app  # noqa: E402  (must come after the fake module)

# --set on the command line: try one Celery setting without editing the app.
celery_app.conf.update(json.loads(os.environ.get("CRASH_CELERY_SETTINGS", "{}")))


@task_success.connect
def pause_before_ack(sender=None, **_):
    """after_finish mode only. The result is stored, the message may not be
    acknowledged yet. The real gap is milliseconds; this holds it open."""
    if PAUSE_BEFORE_ACK:
        record("result_stored", job_id=sender.request.id)
        time.sleep(PAUSE_BEFORE_ACK)


record("worker_settings", **{k: celery_app.conf[k] for k in (
    "task_acks_late", "task_reject_on_worker_lost", "broker_transport_options",
    "worker_prefetch_multiplier", "worker_deduplicate_successful_tasks", "task_time_limit")})
