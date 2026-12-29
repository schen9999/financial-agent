"""Starts Redis, the real API and the real worker as local processes, and
kills and cleans up only the process IDs it started itself."""
import json
import os
import pathlib
import random
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time

import redis
import requests

REPO = pathlib.Path(__file__).resolve().parents[1]
FINAL = ("complete", "error")

# Used only by code that has the reference fix; the unfixed app ignores them.
# Short, so a trial takes minutes and not a quarter of an hour.
SHORT_LIMITS = {"RESEARCH_TIME_LIMIT_S": "20", "VISIBILITY_TIMEOUT_S": "30"}


_ports_taken = set()


def free_port() -> int:
    """A free port below 32768. Linux hands out ports above that to outgoing
    connections, so one picked there can be gone before the server binds it."""
    while True:
        port = random.randint(20000, 32000)
        with socket.socket() as s:
            if port not in _ports_taken and s.connect_ex(("127.0.0.1", port)) != 0:
                _ports_taken.add(port)
                return port


def child_pids(pid: int) -> list[int]:
    """Direct children of a process, read from /proc (Linux and WSL2)."""
    try:
        return [int(p) for p in pathlib.Path(f"/proc/{pid}/task/{pid}/children").read_text().split()]
    except FileNotFoundError:
        return []


def is_running(pid: int) -> bool:
    """False when the process is gone or is a zombie waiting to be reaped."""
    try:
        stat = pathlib.Path(f"/proc/{pid}/stat").read_text()
    except (FileNotFoundError, ProcessLookupError):
        return False
    return stat.rsplit(")", 1)[1].split()[0] != "Z"


def wait_until(check, timeout: float, what: str, every: float = 0.05):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = check()
        if value:
            return value
        time.sleep(every)
    raise TimeoutError(f"timed out after {timeout:.0f}s waiting for {what}")


class Stack:
    def __init__(self, job_seconds: float, pause_before_ack: float = 0,
                 settings: dict | None = None, limits: dict | None = None):
        if not shutil.which("redis-server"):
            raise SystemExit("redis-server not found. On Ubuntu: sudo apt install redis-server")
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="crash_test_"))
        self.events_file = self.tmp / "events.jsonl"
        self.events_file.touch()
        self.redis_port, self.api_port = free_port(), free_port()
        self.api = f"http://127.0.0.1:{self.api_port}"
        self.redis = redis.Redis(port=self.redis_port)
        self.processes: list[subprocess.Popen] = []
        self.worker = None
        self.workers_started = 0
        # A small, explicit environment. Nothing is copied from the shell and
        # .env is not read, so no real key can reach a process started here.
        self.env = {
            "PATH": os.environ["PATH"], "HOME": os.environ.get("HOME", "/tmp"),
            "LANG": "C.UTF-8", "PYTHONUNBUFFERED": "1", "PYTHONPATH": str(REPO),
            "PYTHON_DOTENV_DISABLED": "1",
            "REDIS_URL": f"redis://127.0.0.1:{self.redis_port}/0",
            "DATABASE_URL": f"sqlite:///{self.tmp}/briefs.db",
            "ANTHROPIC_API_KEY": "not-a-real-key", "PINECONE_API_KEY": "", "NEWS_API_KEY": "",
            "LANGCHAIN_TRACING_V2": "false", "LANGSMITH_TRACING": "false",
            "CRASH_EVENT_LOG": str(self.events_file),
            "CRASH_JOB_SECONDS": str(job_seconds),
            "CRASH_PAUSE_BEFORE_ACK": str(pause_before_ack),
            "CRASH_CELERY_SETTINGS": json.dumps(settings or {}),
            **SHORT_LIMITS, **(limits or {}),
        }

    # -- start ------------------------------------------------------------
    def _start(self, name: str, command: list[str], cwd=REPO) -> subprocess.Popen:
        # start_new_session: Ctrl-C reaches only this script, which cleans up.
        with open(self.tmp / f"{name}.log", "wb") as log:
            p = subprocess.Popen(command, cwd=cwd, env=self.env, stdout=log,
                                 stderr=subprocess.STDOUT, start_new_session=True)
        self.processes.append(p)
        return p

    def _wait_ready(self, name: str, process, check, timeout: float):
        def ready():
            if process.poll() is not None:
                raise RuntimeError(f"{name} exited at startup:\n{(self.tmp / f'{name}.log').read_text()[-3000:]}")
            return check()
        wait_until(ready, timeout, f"{name} to be ready")

    def __enter__(self):
        try:
            p = self._start("redis", ["redis-server", "--port", str(self.redis_port),
                                      "--bind", "127.0.0.1", "--save", "", "--appendonly", "no",
                                      "--maxmemory", "200mb", "--maxmemory-policy", "allkeys-lru"],
                            cwd=self.tmp)
            self._wait_ready("redis", p, self._redis_up, 10)
            p = self._start("api", [sys.executable, "-m", "uvicorn", "api:app",
                                    "--host", "127.0.0.1", "--port", str(self.api_port)])
            self._wait_ready("api", p, self._api_up, 180)  # imports torch: slow the first time
            self.start_worker(wait=True)
        except BaseException:
            self.close()
            raise
        return self

    def _redis_up(self):
        try:
            return self.redis.ping()
        except redis.exceptions.RedisError:
            return False

    def _api_up(self):
        try:
            return requests.get(f"{self.api}/health", timeout=2).ok
        except requests.RequestException:
            return False

    def start_worker(self, wait: bool = False):
        """The same command as k8s/base/31-worker.yaml, except the -A module."""
        self.workers_started += 1
        name = f"worker{self.workers_started}"
        self.worker = self._start(name, [sys.executable, "-m", "celery", "-A", "crash_test.stub_worker",
                                         "worker", "--loglevel=info", "--concurrency=1"])
        if wait:
            log = self.tmp / f"{name}.log"
            self._wait_ready(name, self.worker, lambda: b" ready." in log.read_bytes(), 60)
        return self.worker.pid

    # -- kill -------------------------------------------------------------
    def kill_whole_worker(self) -> list[int]:
        """SIGKILL the parent first, so it cannot react, then its children."""
        pids = [self.worker.pid] + child_pids(self.worker.pid)
        for pid in pids:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        self.worker.wait()
        wait_until(lambda: not any(is_running(p) for p in pids), 10, "the worker to die")
        return pids

    def kill_child(self, pid: int) -> list[int]:
        """SIGKILL the one pool process that runs the job. The parent lives."""
        if pid not in child_pids(self.worker.pid):
            raise RuntimeError(f"pid {pid} is not a child of the worker this script started")
        os.kill(pid, signal.SIGKILL)
        return [pid]

    def cut_redis_connections(self, job_id: str) -> str:
        """Drop every open Redis connection. Nothing is killed; clients reconnect.
        The API loses its connection too, so its next status read can fail:
        make that read here and return what it said."""
        for kind in ("normal", "pubsub"):
            self.redis.client_kill_filter(_type=kind, skipme=True)
        return self.status(job_id)["status"]

    # -- observe ----------------------------------------------------------
    def submit(self, ticker: str = "TEST") -> str:
        r = requests.post(f"{self.api}/research/async", json={"ticker": ticker}, timeout=10)
        r.raise_for_status()
        return r.json()["job_id"]

    def status(self, job_id: str) -> dict:
        r = requests.get(f"{self.api}/research/status/{job_id}", timeout=10)
        r.raise_for_status()
        return r.json()

    def events(self, job_id: str | None = None, event: str | None = None) -> list[dict]:
        rows = [json.loads(line) for line in self.events_file.read_text().splitlines()]
        return [r for r in rows if (job_id is None or r.get("job_id") == job_id)
                and (event is None or r["event"] == event)]

    def is_job_running(self, job_id: str) -> bool:
        """True while a live process has started this job and not finished it."""
        open_runs = [e["pid"] for e in self.events(job_id, "start")]
        for e in self.events(job_id, "finish"):
            open_runs.remove(e["pid"])
        return any(is_running(pid) for pid in open_runs)

    def message_location(self, job_id: str) -> str:
        """Where Redis still holds the job's message. "none" means that no
        worker, now or later, can ever run this job again."""
        needle = job_id.encode()
        if any(needle in m for m in self.redis.lrange("celery", 0, -1)):
            return "queue"
        if any(needle in m for m in self.redis.hvals("unacked")):
            return "unacked"
        return "none"

    # -- clean up ---------------------------------------------------------
    def __exit__(self, *exc):
        self.close()

    def close(self):
        pids = []
        for p in reversed(self.processes):  # worker, API, then Redis
            if p.poll() is None:
                pids += [p.pid] + child_pids(p.pid)
                for pid in [p.pid] + child_pids(p.pid):
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                p.wait()
        wait_until(lambda: not any(is_running(p) for p in pids), 10, "processes to stop")
        shutil.rmtree(self.tmp, ignore_errors=True)


def exit_on_sigterm():
    """Turn SIGTERM into a normal exit, so the `with Stack()` block cleans up."""
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
