"""Crash recovery of the async path (celery_worker.py, api.py). Offline: no
Redis, no worker, no Anthropic call. These pin the settings and the logic;
crash_test/ proves the behaviour with real processes and real kills."""
import os
import subprocess
import sys
import time
import types

import pytest

os.environ.setdefault("REDIS_URL", "redis://localhost:6379/0")
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

import celery_worker


class FakeRedis:
    def __init__(self):
        self.counts, self.ttls = {}, {}

    def incr(self, key):
        self.counts[key] = self.counts.get(key, 0) + 1
        return self.counts[key]

    def expire(self, key, seconds):
        self.ttls[key] = seconds


@pytest.fixture
def fake_redis(monkeypatch):
    fake = FakeRedis()
    monkeypatch.setattr(celery_worker, "celery_app",
                        types.SimpleNamespace(backend=types.SimpleNamespace(client=fake)))
    return fake


@pytest.fixture
def run_task(monkeypatch, fake_redis):
    """Run the task body as job "job-1"; returns (run, states, briefs)."""
    states, briefs = [], []

    def fake_brief(ticker):
        briefs.append(ticker)
        return {"brief": "stub", "numeric_check": None}

    monkeypatch.setitem(sys.modules, "agent.core",
                        types.SimpleNamespace(run_research_checked=fake_brief))
    monkeypatch.setenv("LANGCHAIN_TRACING_V2", "false")
    task = celery_worker.research_task
    monkeypatch.setattr(task, "update_state", lambda **kw: states.append(kw))

    def run():
        task.push_request(id="job-1")
        try:
            return task.run("AAPL")
        finally:
            task.pop_request()

    return run, states, briefs


def test_message_is_kept_until_the_job_is_done():
    conf = celery_worker.celery_app.conf
    task = celery_worker.research_task
    assert task.acks_late is True and task.reject_on_worker_lost is True
    assert conf.worker_deduplicate_successful_tasks is True
    # without the retry, a dropped Redis connection loses the stored result,
    # so the redelivered job is not recognised as done and runs again
    assert conf.result_backend_always_retry is True
    assert conf.worker_prefetch_multiplier == 1


def test_visibility_timeout_is_longer_than_the_longest_job():
    conf = celery_worker.celery_app.conf
    # 460.1 s slowest brief in eval/runs (CPU, 5bdz5) + 19.3 s first-task import
    assert conf.task_time_limit > 460.1 + 19.3
    assert conf.broker_transport_options["visibility_timeout"] > conf.task_time_limit


def test_a_visibility_timeout_shorter_than_the_job_is_refused():
    env = {**os.environ, "RESEARCH_TIME_LIMIT_S": "600", "VISIBILITY_TIMEOUT_S": "600"}
    p = subprocess.run([sys.executable, "-c", "import celery_worker"], env=env,
                       cwd=os.path.dirname(celery_worker.__file__), capture_output=True, text=True)
    assert p.returncode != 0 and "VISIBILITY_TIMEOUT_S must be longer" in p.stderr


def test_a_job_is_given_up_after_max_attempts(run_task, fake_redis):
    run, states, briefs = run_task
    for _ in range(celery_worker.MAX_ATTEMPTS):
        assert run()["status"] == "complete"
    with pytest.raises(RuntimeError, match="gave up"):
        run()
    assert len(briefs) == celery_worker.MAX_ATTEMPTS  # no brief is paid for after the cap
    assert [s["meta"]["attempt"] for s in states] == [1, 2, 3]
    assert fake_redis.ttls == {"research-attempts:job-1": 86400}


def _status(monkeypatch, state, info):
    import api
    monkeypatch.setattr(api, "AsyncResult", lambda job_id, app: types.SimpleNamespace(
        state=state, info=info, result=info))
    return api.get_research_status("job-1")


def test_status_turns_stalled_only_after_a_retry_was_due(monkeypatch):
    limit = celery_worker.STALLED_AFTER_S
    fresh = {"started_at": time.time() - limit + 60, "attempt": 1}
    old = {"started_at": time.time() - limit - 60, "attempt": 1}
    assert _status(monkeypatch, "PROGRESS", fresh)["status"] == "processing"
    assert _status(monkeypatch, "PROGRESS", old)["status"] == "stalled"
    # the visibility timeout, kombu's 100 s check and a margin
    assert limit >= celery_worker.VISIBILITY_TIMEOUT_S + 100


@pytest.mark.parametrize("state,info,expected", [
    ("PENDING", None, "queued"),
    ("STARTED", {"pid": 1, "hostname": "celery@worker"}, "processing"),
    ("SUCCESS", {"brief": "x"}, "complete"),
    ("FAILURE", RuntimeError("gave up"), "error"),
])
def test_other_statuses_are_unchanged(monkeypatch, state, info, expected):
    assert _status(monkeypatch, state, info)["status"] == expected
