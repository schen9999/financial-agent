#!/usr/bin/env python3
"""Kill the worker in the middle of a real job on the laptop cluster (kind).

    python3 k8s_crash.py check          look only, change nothing
    python3 k8s_crash.py run --label before --trials 3
    python3 k8s_crash.py fix            put the fixed celery_worker.py and api.py in the pods
    python3 k8s_crash.py run --label after --trials 3
    python3 k8s_crash.py undo           take the two files out again

It only ever talks to the kube context "kind-financial-agent" and the Docker
container "financial-agent-control-plane". It cannot reach OKE.

The kill is SIGKILL to the worker container's main process, sent from the kind
node. That is what an out-of-memory kill looks like: no warning, no clean-up.
Kubernetes then restarts the container by itself.

The image is not rebuilt. `fix` mounts the two changed files over the old ones.
Needs only python3, kubectl and docker. Each brief is real and costs a few cents.
"""
import argparse
import datetime
import json
import os
import pathlib
import subprocess
import sys
import time
import urllib.error
import urllib.request

CONTEXT = "kind-financial-agent"
NODE = "financial-agent-control-plane"
NS = "financial-agent"
API = "http://localhost:30080"
FILES = ("celery_worker.py", "api.py")
CM = "crash-fix"
TICKERS = ("KO", "PEP", "MCD", "WMT", "COST", "HD", "NKE", "DIS")


def stop(msg):
    sys.exit(f"\nSTOP: {msg}")


def sh(cmd, stdin=None, check=True, timeout=120):
    p = subprocess.run(cmd, input=stdin, capture_output=True, text=True, timeout=timeout)
    if check and p.returncode:
        stop(f"this command failed: {' '.join(cmd[:9])} ...\n{(p.stderr or p.stdout).strip()[-800:]}")
    return p.stdout.strip()


def k(*args, **kw):
    return sh(["kubectl", "--context", CONTEXT, "-n", NS, *args], **kw)


def node(*args, **kw):
    return sh(["docker", "exec", NODE, *args], **kw)


def redis(*args):
    return k("exec", "deploy/redis", "--", "redis-cli", *args)


def http(method, path, body=None, timeout=15):
    req = urllib.request.Request(API + path, method=method,
                                 data=json.dumps(body).encode() if body else None,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def status(job):
    """The status endpoint's answer. A dropped request is retried, not judged."""
    for _ in range(5):
        try:
            return http("GET", f"/research/status/{job}")
        except (urllib.error.URLError, TimeoutError, ConnectionError, ValueError):
            time.sleep(2)
    return {"status": "no answer from the API"}


def worker():
    """(pod name, container id, restart count, ready) of the one worker pod."""
    pods = json.loads(k("get", "pods", "-l", "app.kubernetes.io/name=worker", "-o", "json"))["items"]
    pods = [p for p in pods if not p["metadata"].get("deletionTimestamp")]
    if len(pods) != 1:
        stop(f"expected 1 worker pod, found {len(pods)}. Wait a minute and try again.")
    c = (pods[0]["status"].get("containerStatuses") or [{}])[0]
    return (pods[0]["metadata"]["name"], c.get("containerID", "").split("//")[-1],
            c.get("restartCount", 0), c.get("ready", False), c.get("lastState", {}))


def wait_worker_ready(timeout=420):
    end = time.time() + timeout
    while time.time() < end:
        w = worker()
        if w[3]:
            return w
        time.sleep(3)
    stop("the worker is not ready after 7 minutes. Run: kubectl --context "
         f"{CONTEXT} -n {NS} describe pod -l app.kubernetes.io/name=worker | tail -25")


def message_location(job):
    """Where Redis still holds the job. "none" means no worker can ever run it."""
    if job in redis("LRANGE", "celery", "0", "-1"):
        return "queue"
    if job in redis("HVALS", "unacked"):
        return "unacked"
    return "none"


SETTINGS = ("from celery_worker import celery_app as a, research_task as t; import json; "
            "o = a.conf.broker_transport_options or {}; "
            "print('SETTINGS ' + json.dumps({'acks_late': bool(t.acks_late), "
            "'job_limit_s': a.conf.task_time_limit, 'visibility_timeout_s': o.get('visibility_timeout')}))")


def live_settings():
    """Ask the code inside the worker pod which behaviour it has."""
    out = k("exec", "deploy/worker", "--", "python", "-c", SETTINGS)
    return json.loads(out.split("SETTINGS ", 1)[1])


def kill_worker(cid):
    pid = json.loads(node("crictl", "inspect", cid))["info"]["pid"]
    cmdline = node("cat", f"/proc/{pid}/cmdline").replace("\0", " ")
    if pid < 2 or "celery" not in cmdline:
        stop(f"process {pid} is not the Celery worker, so nothing was killed.")
    node("kill", "-9", str(pid))
    return pid


def check(_=None):
    contexts = sh(["kubectl", "config", "get-contexts", "-o", "name"], check=False).split()
    if CONTEXT not in contexts:
        stop("the laptop cluster is not set up in kubectl. Send me what `kind get clusters` shows.")
    if sh(["docker", "inspect", "-f", "{{.State.Running}}", NODE], check=False) != "true":
        stop(f"the laptop cluster is stopped. Run: docker start {NODE}   then wait 2 minutes.")
    try:
        ok = http("GET", "/health")["status"] == "ok"
    except Exception as e:
        stop(f"the API does not answer at {API} ({e}). Wait 2 minutes and try again.")
    name, _, restarts, _, _ = wait_worker_ready()
    if k("get", "scaledobject", check=False):
        stop("KEDA is scaling the workers here. Tell me before you go on.")
    s = live_settings()
    waiting = redis("LLEN", "celery")
    print(f"cluster:   {CONTEXT}\nAPI:       {'ok' if ok else 'not ok'}\nworker:    {name}, {restarts} restarts"
          f"\nwaiting:   {waiting} jobs\ncode:      {'FIXED' if s['acks_late'] else 'OLD'}  {s}")
    if waiting != "0":
        stop("there are jobs waiting already. Let them finish first.")
    print("\nReady." if ok else "")
    return s


def patch(volumes, mounts, note):
    c = lambda name: {"spec": {"template": {
        "metadata": {"annotations": {"crash-fix": note}},
        "spec": {"volumes": volumes, "containers": [{"name": name, "volumeMounts": mounts}]}}}}
    for name in ("worker", "api"):
        k("patch", "deployment", name, "--type=strategic", "-p", json.dumps(c(name)))
    for name in ("worker", "api"):
        print(f"waiting for the new {name} pod (up to 10 minutes)...", flush=True)
        k("rollout", "status", f"deployment/{name}", "--timeout=600s", timeout=620)
    end = time.time() + 180
    while time.time() < end:  # the old pod may still be shutting down
        pods = json.loads(k("get", "pods", "-l", "app.kubernetes.io/name=worker", "-o", "json"))["items"]
        if len(pods) == 1:
            break
        time.sleep(3)


def fix(a):
    repo = pathlib.Path(a.repo)
    for f in FILES:
        if not (repo / f).is_file():
            stop(f"{f} is not in {repo.resolve()}. Run this from the financial-agent folder.")
    if "task_acks_late=True" not in (repo / "celery_worker.py").read_text(encoding="utf-8"):
        stop("celery_worker.py here does not have the fix yet. Run: git switch main && git pull")
    if check()["acks_late"]:
        stop("the pods already run the fixed code. Nothing to do.")
    cm = k("create", "configmap", CM, *[f"--from-file={repo / f}" for f in FILES], "--dry-run=client", "-o", "yaml")
    k("apply", "-f", "-", stdin=cm)
    patch([{"name": CM, "configMap": {"name": CM}}],
          [{"name": CM, "mountPath": f"/app/{f}", "subPath": f, "readOnly": True} for f in FILES],
          datetime.datetime.now().isoformat(timespec="seconds"))
    s = live_settings()
    if not s["acks_late"]:
        stop("the pod still runs the old code.")
    print(f"\nThe worker and the API now run the fixed code: {s}")


def undo(_):
    if not k("get", "configmap", CM, "--ignore-not-found"):
        stop("the fix is not mounted. Nothing to do.")
    patch([{"name": CM, "$patch": "delete"}],
          [{"mountPath": f"/app/{f}", "$patch": "delete"} for f in FILES], "removed")
    k("delete", "configmap", CM)
    print(f"\nBack to the code in the image: {live_settings()}")


def trial(n, ticker, a, s, log):
    wait_worker_ready()
    redis("DEL", f"research:{ticker}")  # a cached brief would finish at once
    t0 = time.time()

    def say(text):
        line = f"{time.time() - t0:8.1f}s  {text}"
        print(line, flush=True)
        log.write(line + "\n")
        log.flush()

    head = f"\nTrial {n}: {ticker}, {datetime.datetime.now():%b %d %H:%M:%S}"
    print(head)
    log.write(head + "\n")
    name, cid, restarts, _, _ = worker()
    job = http("POST", "/research/async", {"ticker": ticker})["job_id"]
    say(f"job submitted: {job}")
    end = time.time() + 120
    while status(job)["status"] == "queued":
        if time.time() > end:
            stop("the job did not start within 2 minutes.")
        time.sleep(0.5)
    time.sleep(a.kill_after)
    before = status(job)["status"]
    if before != "processing":
        say(f"NOT COUNTED: the job was already \"{before}\" before the kill")
        return None
    say(f"status: processing. Message in Redis: {message_location(job)}")
    pid = kill_worker(cid)
    killed = time.time()
    say(f"SIGKILL sent to the worker's main process (pid {pid} on the node)")
    while worker()[2] == restarts:
        if time.time() > killed + 180:
            stop("Kubernetes did not restart the worker within 3 minutes.")
        time.sleep(1)
    last = worker()[4].get("terminated", {})
    say(f"Kubernetes restarted the container: exit code {last.get('exitCode')}, reason {last.get('reason')}")
    wait_worker_ready()
    say(f"new worker ready. Message in Redis: {message_location(job)}")

    # The fixed code may need the whole visibility timeout, up to 100 s for the
    # next check, and the job itself. The old code gets 2 minutes with no copy.
    limit = (s["visibility_timeout_s"] or 0) + 100 + (s["job_limit_s"] or 0) + 60
    shown, gone, attempt = "processing", None, None
    while True:
        r = status(job)
        now, where = r["status"], message_location(job)
        tries = redis("GET", f"research-attempts:{job}") if s["acks_late"] else None
        if tries and tries != attempt:
            if attempt:
                say(f"the job was started again (attempt {tries})")
            attempt = tries
        if now != shown:
            say(f"status: {now}")
            shown = now
        took = time.time() - killed
        if now == "complete":
            size = len((r.get("result") or {}).get("brief") or "")
            say(f"RECOVERED {took:.0f}s after the kill. Brief: {size} characters, attempts: {attempt or 1}")
            result = "recovered"
            break
        if now == "error":
            say(f"FAILED with an error: {str(r.get('error'))[:300]}")
            result = "error"
            break
        gone = (gone or time.time()) if where == "none" else None
        if gone and time.time() - gone > 120:
            say(f"LOST: no copy in Redis for 2 minutes with a worker running. Status still says \"{now}\"")
            result = "lost"
            break
        if took > limit and s["acks_late"]:
            say(f"NOT RECOVERED after {took:.0f}s. Message in Redis: {where}")
            result = "not recovered"
            break
        time.sleep(3)
    return {"trial": n, "ticker": ticker, "job": job, "result": result, "seconds_after_kill": round(took),
            "exit_code": last.get("exitCode"), "attempts": int(attempt or 1)}


def run(a):
    s = check()
    if (a.label == "after") != s["acks_late"]:
        stop(f"you asked for \"{a.label}\" but the pods run the {'FIXED' if s['acks_late'] else 'OLD'} code.")
    out = pathlib.Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    stamp = f"{datetime.datetime.now():%Y%m%d-%H%M}"
    path = out / f"k8s_{a.label}_{stamp}.txt"
    rows = []
    with open(path, "w", encoding="utf-8") as log:
        log.write(f"kind, one node, real briefs, whole container killed. Code: {a.label} {json.dumps(s)}\n")
        for n in range(1, a.trials + 1):
            row = trial(n, TICKERS[(n - 1 + (4 if a.label == "after" else 0)) % len(TICKERS)], a, s, log)
            if row:
                rows.append(row)
        ok = sum(r["result"] == "recovered" for r in rows)
        lost = sum(r["result"] == "lost" for r in rows)
        times = [r["seconds_after_kill"] for r in rows if r["result"] == "recovered"]
        text = (f"\nSUMMARY ({a.label}): {len(rows)} kills counted, {lost} lost, {ok} recovered"
                + (f". Recovery took {min(times)} to {max(times)} seconds" if times else "")
                + "\n" + "\n".join(json.dumps(r) for r in rows))
        print(text + f"\n\nSaved to {path}")
        log.write(text + "\n")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check").set_defaults(f=check)
    x = sub.add_parser("fix")
    x.add_argument("--repo", default=".")
    x.set_defaults(f=fix)
    sub.add_parser("undo").set_defaults(f=undo)
    x = sub.add_parser("run")
    x.add_argument("--label", choices=("before", "after"), required=True)
    x.add_argument("--trials", type=int, default=3)
    x.add_argument("--kill-after", type=float, default=8, help="seconds after the job starts")
    x.add_argument("--out", default="crash_test/results/k8s")
    x.set_defaults(f=run)
    a = p.parse_args()
    try:
        a.f(a)
    except KeyboardInterrupt:
        stop("you stopped it. Nothing needs cleaning up; run `check` before the next try.")


if __name__ == "__main__":
    main()
