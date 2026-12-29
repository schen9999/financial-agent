"""Many kills at random, seeded times. Writes trials.csv and summary.txt.

    python -m crash_test.repeat --trials 30 --lanes 4 --out before

Modes:
  control       no kill
  whole         SIGKILL the worker parent and child mid-job, start a new worker
  child         SIGKILL only the pool process that runs the job
  after_finish  the brief is done and its result stored, but the kill lands
                before the worker can acknowledge the message (gap held open)
  connection    nothing is killed; every open Redis connection drops mid-job
  poison        a job that kills its own pool process every time it runs
A lane is one private Redis + API + worker. Lanes only make the run faster;
each needs about 1 GB of memory, because the real API imports torch.
"""
import argparse
import csv
import math
import pathlib
import random
import statistics
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from crash_test.one_kill import parse_settings
from crash_test.stack import FINAL, Stack, exit_on_sigterm, wait_until

MODES = ("control", "whole", "child", "after_finish", "connection", "poison")
FIELDS = ["mode", "trial", "seed", "kill_after_s", "final_status", "completed", "lost",
          "message_in_redis", "starts", "finishes", "overlapped", "recovery_s", "watched_s", "job_id"]
stop = threading.Event()


def wilson(hits: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """95% Wilson score interval for a rate. Unlike the simple formula it does
    not collapse to zero width at 0/n or n/n."""
    if n == 0:
        return 0.0, 1.0
    p = hits / n
    centre = p + z * z / (2 * n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    scale = 1 + z * z / n
    return max(0.0, (centre - half) / scale), min(1.0, (centre + half) / scale)


def overlapped(events: list[dict]) -> bool:
    """True when a second run started while an earlier one went on to finish."""
    finish = {e["pid"]: e["t"] for e in events if e["event"] == "finish"}
    starts = [e for e in events if e["event"] == "start"]
    return any(a["pid"] != b["pid"] and a["t"] < b["t"] < finish.get(a["pid"], 0)
               for a in starts for b in starts)


def run_trial(s: Stack, mode: str, trial: int, seed: int, a) -> dict:
    fraction = random.Random(f"{seed}-{mode}-{trial}").uniform(0.05, 0.95)
    job = s.submit("POISON" if mode == "poison" else "TEST")
    start = wait_until(lambda: s.events(job, "start"), 60, "the job to start", every=0.02)[0]
    kill_after = None
    mark = time.time()
    if mode in ("whole", "child", "connection"):
        time.sleep(max(0, start["t"] + fraction * a.job_seconds - time.time()))
        mark = time.time()
        kill_after = mark - start["t"]
        if mode == "whole":
            s.kill_whole_worker()
        elif mode == "child":
            s.kill_child(start["pid"])
        else:
            s.cut_redis_connections(job)
    elif mode == "after_finish":
        stored = wait_until(lambda: s.events(job, "result_stored"), 60, "the result", every=0.02)[0]
        time.sleep(0.5)
        mark = time.time()
        kill_after = mark - stored["t"]
        s.kill_whole_worker()
    if mode in ("whole", "after_finish"):
        time.sleep(a.restart_delay)
        s.start_worker()

    # Watch until the job is finished, Redis holds no copy that could run again
    # and no second run is still going, or until the window closes. Lost jobs use the whole window.
    completed_at, status = None, None
    while time.time() < mark + a.watch and not stop.is_set():
        status = s.status(job)["status"]
        if status == "complete" and completed_at is None:
            completed_at = time.time()
        if status in FINAL and s.message_location(job) == "none" and not s.is_job_running(job):
            time.sleep(1)
            if not s.is_job_running(job):
                break
        time.sleep(0.1)
    status = s.status(job)["status"]
    where = s.message_location(job)
    events = s.events(job)
    done = status == "complete"
    return {"mode": mode, "trial": trial, "seed": seed,
            "kill_after_s": "" if kill_after is None else round(kill_after, 2),
            "final_status": status, "completed": int(done), "lost": int(not done and where == "none"),
            "message_in_redis": where,
            "starts": sum(e["event"] == "start" for e in events),
            "finishes": sum(e["event"] == "finish" for e in events),
            "overlapped": int(overlapped(events)),
            "recovery_s": round(completed_at - mark, 1) if done and mode in ("whole", "child") else "",
            "watched_s": round(time.time() - mark, 1), "job_id": job}


def run_lane(mode: str, trials: list[int], a, save):
    if not trials:
        return
    pause = 5 if mode == "after_finish" else 0
    with Stack(a.job_seconds, pause_before_ack=pause, settings=parse_settings(a.set)) as s:
        for t in trials:
            if stop.is_set():
                return
            save(run_trial(s, mode, t, a.seed, a))


def summarize(rows: list[dict]) -> str:
    out = []
    for mode in MODES:
        r = [x for x in rows if x["mode"] == mode]
        if not r:
            continue
        n, lost = len(r), sum(x["lost"] for x in r)
        lo, hi = wilson(lost, n)
        times = [x["recovery_s"] for x in r if x["recovery_s"] != ""]
        out += [f"[{mode}]",
                f"  submitted                 {n}",
                f"  completed                 {sum(x['completed'] for x in r)}",
                f"  lost                      {lost}  ({100 * lost / n:.0f}%, 95% Wilson {100 * lo:.1f}% to {100 * hi:.1f}%)",
                f"  final status              " + ", ".join(
                    f"{k}={sum(x['final_status'] == k for x in r)}" for k in sorted({x["final_status"] for x in r})),
                f"  still \"processing\"        {sum(x['final_status'] == 'processing' for x in r)}",
                f"  started more than once    {sum(x['starts'] > 1 for x in r)}  (most starts for one job: {max(x['starts'] for x in r)})",
                f"  finished more than once   {sum(x['finishes'] > 1 for x in r)}",
                f"  two runs at the same time {sum(x['overlapped'] for x in r)}"]
        if times:
            out.append(f"  recovery, kill to done    median {statistics.median(times):.1f}s, worst {max(times):.1f}s")
        out.append("")
    return "\n".join(out)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--trials", type=int, default=30, help="per mode")
    ap.add_argument("--modes", default="control,whole,child", help="comma list from: " + ", ".join(MODES))
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--job-seconds", type=float, default=3)
    ap.add_argument("--watch", type=float, default=150,
                    help="seconds to watch each job after the kill; must exceed the visibility "
                         "timeout (30 here) + 100 + the job")
    ap.add_argument("--restart-delay", type=float, default=0, help="seconds before the new worker starts")
    ap.add_argument("--lanes", type=int, default=1)
    ap.add_argument("--set", action="append", default=[], metavar="SETTING=JSON")
    ap.add_argument("--out", default="crash_results", help="folder for trials.csv and summary.txt")
    a = ap.parse_args()
    modes = a.modes.split(",")
    if a.trials < 1 or a.lanes < 1 or not set(modes) <= set(MODES):
        ap.error(f"need trials >= 1, lanes >= 1 and modes from {MODES}")
    exit_on_sigterm()
    out = pathlib.Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    rows, lock = [], threading.Lock()

    with open(out / "trials.csv", "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, FIELDS)
        writer.writeheader()

        def save(row):
            with lock:
                rows.append(row)
                writer.writerow(row)
                f.flush()
                print(f"{row['mode']:<12} trial {row['trial']:>3}: {row['final_status']}, "
                      f"lost={row['lost']}, starts={row['starts']}, finishes={row['finishes']}, "
                      f"recovery={row['recovery_s'] or '-'}", flush=True)

        for mode in modes:
            with ThreadPoolExecutor(a.lanes) as pool:
                lanes = [pool.submit(run_lane, mode, list(range(1, a.trials + 1))[i::a.lanes], a, save)
                         for i in range(a.lanes)]
                try:
                    for lane in lanes:
                        lane.result()
                except BaseException:
                    stop.set()  # the other lanes stop and clean up too
                    raise
    text = (f"seed={a.seed} trials={a.trials} job={a.job_seconds}s watch={a.watch}s "
            f"restart_delay={a.restart_delay}s lanes={a.lanes} set={a.set}\n\n" + summarize(rows))
    (out / "summary.txt").write_text(text, encoding="utf-8")
    print("\n" + text + f"\nWrote {out}/trials.csv and {out}/summary.txt")


if __name__ == "__main__":
    main()
