"""Run the cross-site iframe cases of unittests/javascript_bindings_test.py
repeatedly, each in a fresh test process, and tally the outcomes per variant.

    ci_loop.py run --runs N --variants a,b --label NAME --out DIR
    ci_loop.py report DIR [DIR ...]

"run" appends one JSON line per test process to DIR/results.jsonl and keeps
the output of every process that did not simply pass. "report" merges the
results.jsonl files found below the directories into a table.
"""
import argparse
import glob
import json
import math
import os
import random
import shutil
import signal
import subprocess
import sys
import tempfile
import time

MARKER = "Timeout of new browser info response"
CASES = [
    "javascript_bindings_test.JavascriptBindingsDefaultTest_IsolatedTest",
    "javascript_bindings_test.JavascriptBindingsSitePerProcessTest_IsolatedTest",
]
UNITTESTS = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         "..", "unittests")


def short(case):
    return case.split(".")[1].replace("JavascriptBindings", "").replace(
        "Test_IsolatedTest", "")


def run_once(case, variant, timeout, unittests, extra_env=None):
    cache = tempfile.mkdtemp(prefix="cefpython_tests_")
    env = dict(os.environ)
    env["CEFPYTHON_TEST_VARIANT"] = variant
    env["CEFPYTHON_TEST_ROOT_CACHE_PATH"] = cache
    env.update(extra_env or {})
    started = time.monotonic()
    proc = subprocess.Popen([sys.executable, "_test_runner.py", case],
                            cwd=unittests, env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, start_new_session=True)
    hang = False
    try:
        out, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        hang = True
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        try:
            out, _ = proc.communicate(timeout=15)
        except subprocess.TimeoutExpired:
            out = b"[ci_loop] output not closed after kill\n"
    seconds = time.monotonic() - started
    shutil.rmtree(cache, ignore_errors=True)
    text = out.decode("utf-8", "replace")
    error = ""
    trace = None
    timing = None
    for line in text.splitlines():
        if not error and (line.startswith("AssertionError")
                          or "Error:" in line[:40]):
            error = line.strip()[:200]
        if line.startswith("TRACE_JSON "):
            try:
                trace = json.loads(line[len("TRACE_JSON "):])
            except ValueError:
                pass
        if line.startswith("TRACE_TIME "):
            try:
                timing = json.loads(line[len("TRACE_TIME "):])
            except ValueError:
                pass
    return {
        "rc": proc.returncode,
        "hang": hang,
        "failed": hang or proc.returncode != 0,
        "marker": MARKER in text,
        "seconds": round(seconds, 1),
        "error": error,
        "trace": trace,
        "timing": timing,
    }, text


def run(args):
    """Linux only extras: --ui-core pins the UI thread of each test process
    to that CPU and starts --burners busy processes on it, --ui-nice lowers
    the priority of the UI thread."""
    extra_env = {}
    burners = []
    if args.ui_core is not None:
        extra_env["CEFPYTHON_TEST_UI_CORE"] = str(args.ui_core)
        for _ in range(args.burners):
            burners.append(subprocess.Popen(
                ["taskset", "-c", str(args.ui_core), "sh", "-c",
                 "while :; do :; done"], start_new_session=True))
    if args.ui_nice is not None:
        extra_env["CEFPYTHON_TEST_UI_NICE"] = str(args.ui_nice)
    if args.trace:
        extra_env["CEFPYTHON_TEST_TRACE"] = "1"
    if args.switches:
        extra_env["CEFPYTHON_TEST_EXTRA_SWITCHES"] = args.switches
    try:
        run_loop(args, extra_env)
    finally:
        for burner in burners:
            try:
                os.killpg(burner.pid, signal.SIGKILL)
            except OSError:
                pass
            burner.wait()


def run_loop(args, extra_env):
    variants = [v for v in args.variants.split(",") if v]
    os.makedirs(os.path.join(args.out, "logs"), exist_ok=True)
    rng = random.Random("%s/%s" % (args.label, args.seed))
    started = time.monotonic()
    results = open(os.path.join(args.out, "results.jsonl"), "a")
    for iteration in range(1, args.runs + 1):
        combos = [(v, c) for v in variants for c in CASES]
        rng.shuffle(combos)
        for variant, case in combos:
            if time.monotonic() - started > args.deadline_minutes * 60:
                print("[ci_loop] deadline reached, stopping", flush=True)
                results.close()
                return
            record, text = run_once(case, variant, args.timeout,
                                    os.path.abspath(UNITTESTS), extra_env)
            record.update(label=args.label, seed=args.seed, variant=variant,
                          case=short(case), iteration=iteration,
                          ui_core=args.ui_core, ui_nice=args.ui_nice,
                          burners=args.burners if args.ui_core is not None
                          else 0)
            results.write(json.dumps(record) + "\n")
            results.flush()
            if record["failed"] or record["marker"]:
                name = "%s-%s-%s-i%d.log" % (args.seed, variant,
                                             short(case), iteration)
                with open(os.path.join(args.out, "logs", name), "w") as f:
                    f.write(text)
            print("[ci_loop] %s i=%d %-9s %-12s failed=%-5s marker=%-5s "
                  "hang=%-5s %5.1fs %s" % (
                      args.label, iteration, variant, short(case),
                      record["failed"], record["marker"], record["hang"],
                      record["seconds"], record["error"]), flush=True)
    results.close()


def wilson(k, n, z=1.96):
    if not n:
        return 0.0, 0.0
    p = k / n
    d = 1 + z * z / n
    c = p + z * z / (2 * n)
    a = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return max(0.0, (c - a) / d), min(1.0, (c + a) / d)


def report(args):
    records = []
    for directory in args.dirs:
        pattern = os.path.join(directory, "**", "results.jsonl")
        for path in sorted(glob.glob(pattern, recursive=True)):
            with open(path) as f:
                records.extend(json.loads(line) for line in f if line.strip())
    groups = {}
    for r in records:
        groups.setdefault((r["label"], r["variant"]), []).append(r)
    lines = [
        "| label | variant | processes | failed | failed with marker | "
        "marker, test passed | hung | failure rate (95% CI) |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for (label, variant), rs in sorted(groups.items()):
        n = len(rs)
        failed = sum(r["failed"] for r in rs)
        both = sum(r["failed"] and r["marker"] for r in rs)
        marker_only = sum(r["marker"] and not r["failed"] for r in rs)
        hung = sum(r["hang"] for r in rs)
        low, high = wilson(failed, n)
        lines.append("| %s | %s | %d | %d | %d | %d | %d | %.1f%% (%.1f-%.1f)"
                     " |" % (label, variant, n, failed, both, marker_only,
                             hung, 100.0 * failed / n if n else 0,
                             100 * low, 100 * high))
    other = [r for r in records if r["failed"] and not r["marker"]]
    if other:
        lines.append("")
        lines.append("Failures without the marker:")
        for r in other:
            lines.append("- %s %s %s i=%d rc=%s hang=%s %s" % (
                r["label"], r["variant"], r["case"], r["iteration"],
                r["rc"], r["hang"], r["error"]))
    text = "\n".join(lines)
    print(text)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as f:
            f.write(text + "\n")


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("run")
    p.add_argument("--runs", type=int, default=1)
    p.add_argument("--variants", default="baseline")
    p.add_argument("--label", required=True)
    p.add_argument("--seed", default="0")
    p.add_argument("--out", required=True)
    p.add_argument("--timeout", type=int, default=200)
    p.add_argument("--deadline-minutes", type=float, default=100)
    p.add_argument("--ui-core", type=int, default=None)
    p.add_argument("--ui-nice", type=int, default=None)
    p.add_argument("--burners", type=int, default=0)
    p.add_argument("--trace", action="store_true")
    p.add_argument("--switches", default="")
    p.set_defaults(func=run)
    p = sub.add_parser("report")
    p.add_argument("dirs", nargs="+")
    p.set_defaults(func=report)
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
