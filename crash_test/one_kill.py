"""One job, one kill, one plain timeline.

    python -m crash_test.one_kill
    python -m crash_test.one_kill --kill child
    python -m crash_test.one_kill --queue-behind 3
"""
import argparse
import json
import time

from crash_test.stack import FINAL, Stack, exit_on_sigterm, wait_until


def parse_settings(pairs: list[str]) -> dict:
    """--set task_acks_late=true  ->  {"task_acks_late": True}"""
    return {k: json.loads(v) for k, v in (p.split("=", 1) for p in pairs)}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--kill", choices=("whole", "child", "connection"), default="whole",
                    help="connection: kill nothing, drop the open Redis connections")
    ap.add_argument("--job-seconds", type=float, default=5)
    ap.add_argument("--kill-after", type=float, default=2, help="seconds after the job starts")
    ap.add_argument("--watch", type=float, default=150, help="seconds to keep polling after the kill")
    ap.add_argument("--queue-behind", type=int, default=0, metavar="N",
                    help="submit N more jobs that wait behind the killed one")
    ap.add_argument("--no-restart", action="store_true", help="do not start a new worker")
    ap.add_argument("--set", action="append", default=[], metavar="SETTING=JSON",
                    help="override one Celery setting on the worker")
    ap.add_argument("--time-limit", type=int, help="RESEARCH_TIME_LIMIT_S (fixed code only)")
    ap.add_argument("--visibility", type=int, help="VISIBILITY_TIMEOUT_S (fixed code only)")
    a = ap.parse_args()
    exit_on_sigterm()
    limits = {k: str(v) for k, v in (("RESEARCH_TIME_LIMIT_S", a.time_limit),
                                     ("VISIBILITY_TIMEOUT_S", a.visibility)) if v is not None}

    print("Starting Redis, the API and a worker (the API imports torch, so allow up to a minute)...", flush=True)
    with Stack(a.job_seconds, settings=parse_settings(a.set), limits=limits) as s:
        t0 = time.time()

        def say(text, at=None):
            print(f"{(at or time.time()) - t0:8.1f}s  {text}", flush=True)

        settings = s.events(event="worker_settings")[0]
        say("worker settings: " + ", ".join(f"{k}={v}" for k, v in settings.items()
                                            if k not in ("t", "event", "pid")))
        job = s.submit()
        say(f"job submitted: {job}")
        start = wait_until(lambda: s.events(job, "start"), 30, "the job to start")[0]
        say(f"job is running in worker child pid {start['pid']}", start["t"])
        waiting = [s.submit() for _ in range(a.queue_behind)]
        time.sleep(max(0, start["t"] + a.kill_after - time.time()))
        say(f"status endpoint says: {s.status(job)['status']}")

        if a.kill == "whole":
            say(f"SIGKILL sent to pid {s.kill_whole_worker()} (worker parent and child)")
        elif a.kill == "child":
            say(f"SIGKILL sent to pid {s.kill_child(start['pid'])} (pool child only)")
        else:
            say(f"every open Redis connection dropped; first status read after it: {s.cut_redis_connections(job)}")
        killed_at = time.time()
        say(f"message in Redis: {s.message_location(job)}")
        if waiting:
            say(f"jobs waiting behind it: {[s.message_location(j) for j in waiting]}")
        if a.kill == "whole" and not a.no_restart:
            say(f"new worker started, pid {s.start_worker(wait=True)}, ready")

        last, printed = None, len(s.events(job))
        while time.time() < killed_at + a.watch:
            for e in s.events(job)[printed:]:
                say(f"stub brief {e['event']} (pid {e['pid']})", e["t"])
                printed += 1
            status = s.status(job)["status"]
            if status != last:
                say(f"status endpoint says: {status}")
                last = status
            if status in FINAL and s.message_location(job) == "none" and all(s.status(j)["status"] in FINAL for j in waiting):
                break
            time.sleep(0.2)
        for e in s.events(job)[printed:]:
            say(f"stub brief {e['event']} (pid {e['pid']})", e["t"])

        where = s.message_location(job)
        ttl = s.redis.ttl(f"celery-task-meta-{job}")
        print(f"\nAfter {time.time() - killed_at:.1f}s: status={last}, message in Redis={where}, "
              f"brief started {len(s.events(job, 'start'))}x, finished {len(s.events(job, 'finish'))}x")
        if waiting:
            print("Jobs that were waiting behind it: " + ", ".join(
                f"{s.status(j)['status']} (message in Redis={s.message_location(j)})" for j in waiting))
        if last == "complete":
            print("RECOVERED: the job completed after the kill.")
        elif where == "none":
            print(f"LOST: no copy of the job is left in Redis, so no worker can run it. "
                  f"Status is \"{last}\"; that record expires in {ttl}s.")
        else:
            print("NOT RECOVERED YET: Redis still holds the message, waiting for the visibility timeout.")


if __name__ == "__main__":
    main()
