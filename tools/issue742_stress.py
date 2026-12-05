"""Compare the two Issue #742 suites on the same CI runner and wheel."""

import argparse
import ctypes
from ctypes import wintypes
from collections import Counter
from contextlib import ExitStack, contextmanager
from io import BytesIO
import json
import os
import runpy
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from zipfile import ZipFile

TIMEOUT_PREFIX = "ISSUE742_TIMEOUT_STATE "
PASS = "OK"
RESIZE_CONFIRMATIONS = (
    "OnAutoResize reported the initial content size",
    "OnAutoResize reported the changed content size",
)


def prepare_tests(ref, directory, variant):
    archive = subprocess.check_output(["git", "archive", "--format=zip", ref, "unittests"])
    with ZipFile(BytesIO(archive)) as snapshot:
        snapshot.extractall(directory)
    main_test = directory / "unittests" / "main_test.py"
    source = main_test.read_text(encoding="utf-8")
    if variant == "baseline":
        source = source.replace(
            "            self.OnAutoResizeContentResize_True = False\n",
            "            self.OnAutoResizeContentResize_True = False\n"
            "            self._issue742_sizes = []\n",
        ).replace(
            "    def OnAutoResize(self, browser, new_size, **_):\n",
            "    def OnAutoResize(self, browser, new_size, **_):\n"
            "        self._issue742_sizes.append(list(new_size))\n",
        )
    assertion = "        self.assertTrue(\n            async_completed,\n"
    if source.count(assertion) != 1:
        raise ValueError(f"Could not locate the timeout assertion in {ref}")
    diagnostic = f'''        if not async_completed:
            import json
            main = cef.GetBrowserByIdentifier(MAIN_BROWSER_ID)
            state = {{
                "js": is_js_code_completed(),
                "devtools_seen": global_handler.HasDevTools_True,
                "main_exists": main is not None,
                "devtools_open": main.HasDevTools() if main else None,
                "popup_exists": cef.GetBrowserByIdentifier(POPUP_BROWSER_ID) is not None,
                "loading_progress": display_handler2.OnLoadingProgressChange_Progress,
                "missing": [type(obj).__name__ + "." + key
                            for obj in async_objects for key, value in vars(obj).items()
                            if "_True" in key and not value],
                "resize_sizes": getattr(display_handler2, "_issue742_sizes", []),
            }}
            print({TIMEOUT_PREFIX!r} + json.dumps(state), flush=True)
'''
    instrumented = source.replace(assertion, diagnostic + assertion)
    compile(instrumented, str(main_test), "exec")
    main_test.write_text(instrumented, encoding="utf-8")


def classify(exit_code, output, variant):
    if exit_code == 0 and PASS in output.splitlines():
        if variant == "resize":
            if not all(check in output for check in RESIZE_CONFIRMATIONS):
                return "resize test did not run", None
        elif "sub-tests in main_test.py" not in output:
            return "main test did not run", None
        return "pass", None
    for line in output.splitlines():
        if line.startswith(TIMEOUT_PREFIX):
            state = json.loads(line[len(TIMEOUT_PREFIX):])
            if (state["js"] and state["main_exists"] and state["devtools_seen"]
                    and not state["devtools_open"] and not state["popup_exists"]
                    and state["loading_progress"] == 1.0
                    and state["missing"] == ["DisplayHandler2.OnAutoResizeContentResize_True"]):
                if state["resize_sizes"]:
                    return "resize-only timeout with callbacks", state
                return "resize-only timeout without callbacks", state
            return "other main_test timeout", state
    if exit_code == "timeout":
        return "test process timeout", None
    return "other test failure", None


def launch_suite(runner, testcase, exit_marker):
    sys.path.insert(0, str(runner.parent))
    sys.argv = [str(runner), testcase]
    if sys.platform == "darwin":
        from cefpython3 import cefpython as cef

        initialize = cef.Initialize

        def initialize_with_mock_keychain(*args, **kwargs):
            switches = kwargs.get("switches") or {}
            kwargs["switches"] = {**switches, "use-mock-keychain": ""}
            return initialize(*args, **kwargs)

        cef.Initialize = initialize_with_mock_keychain
    try:
        runpy.run_path(str(runner), run_name="__main__")
    except SystemExit as exc:
        status = exc.code or 0
    else:
        status = 0
    sys.stdout.flush()
    sys.stderr.flush()
    staging = exit_marker.with_suffix(".tmp")
    staging.write_text(str(status), encoding="ascii")
    staging.replace(exit_marker)
    return status


class WindowsJob:
    def __enter__(self):
        self.api = ctypes.WinDLL("kernel32", use_last_error=True)
        self.api.CreateJobObjectW.argtypes = (wintypes.LPVOID, wintypes.LPCWSTR)
        self.api.CreateJobObjectW.restype = wintypes.HANDLE
        self.api.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
        self.api.AssignProcessToJobObject.restype = wintypes.BOOL
        self.api.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)
        self.api.TerminateJobObject.restype = wintypes.BOOL
        self.api.CloseHandle.argtypes = (wintypes.HANDLE,)
        self.api.CloseHandle.restype = wintypes.BOOL
        self.handle = self.api.CreateJobObjectW(None, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        return self

    def attach(self, process):
        if not self.api.AssignProcessToJobObject(self.handle, int(process._handle)):
            error = ctypes.get_last_error()
            if process.poll() is None:
                process.kill()
                process.wait()
                raise ctypes.WinError(error)

    def __exit__(self, exc_type, exc_value, exc_traceback):
        self.api.TerminateJobObject(self.handle, 1)
        self.api.CloseHandle(self.handle)


@contextmanager
def suite_process(command, directory, output, env):
    if os.name == "nt":
        with WindowsJob() as job:
            process = subprocess.Popen(command, cwd=directory, stdout=output,
                                       stderr=subprocess.STDOUT, env=env)
            job.attach(process)
            yield process
        if process.poll() is None:
            process.kill()
            process.wait()
    else:
        process = subprocess.Popen(command, cwd=directory, stdout=output,
                                   stderr=subprocess.STDOUT, env=env, start_new_session=True)
        try:
            yield process
        finally:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()


def wait_for_suite(process, exit_marker):
    deadline = time.monotonic() + 95
    status = None
    while time.monotonic() < deadline:
        code = process.poll()
        if code is not None:
            return code, status, False
        if status is None and exit_marker.exists():
            status = int(exit_marker.read_text(encoding="ascii"))
            deadline = time.monotonic() + 12
        time.sleep(0.25)
    return "timeout", status, status is not None


def run_suite(directory, log_file, variant):
    profile = tempfile.mkdtemp(prefix="cef742-profile-")
    try:
        return run_with_profile(directory, log_file, variant, profile)
    finally:
        shutil.rmtree(profile, ignore_errors=True)


def run_with_profile(directory, log_file, variant, profile):
    started = time.monotonic()
    exit_marker = log_file.with_suffix(".status")
    cases = {"main": "main_test.MainTest_IsolatedTest.test_main",
             "resize": "autoresize_test.AutoResizeTest_IsolatedTest.test_content_resize"}
    testcase = cases["resize" if variant == "resize" else "main"]
    env = {**os.environ, "CEFPYTHON_TEST_ROOT_CACHE_PATH": profile}
    command = [sys.executable, "-u", str(Path(__file__).resolve()),
               "--suite-child", str(directory / "unittests" / "_test_runner.py"),
               "--testcase", testcase, "--exit-marker", str(exit_marker)]
    with log_file.open("wb") as output, suite_process(command, directory, output, env) as process:
        exit_code, reported_code, exit_timeout = wait_for_suite(process, exit_marker)
    output = log_file.read_text(encoding="utf-8", errors="replace")
    checks_code = reported_code if exit_timeout else exit_code
    result, state = classify(checks_code, output, variant)
    if exit_timeout and result == "pass":
        result = "post-suite exit timeout"
    if result != "pass":
        print("\n".join(output.splitlines()[-28:]), flush=True)
    return {"result": result, "exit_code": exit_code, "state": state,
            "main_completed": "sub-tests in main_test.py" in output,
            "resize_completed": all(check in output for check in RESIZE_CONFIRMATIONS),
            "seconds": round(time.monotonic() - started, 2)}


def stop_worker(worker):
    worker.terminate()
    worker.wait()


def stress(args):
    results = args.results.resolve()
    results.mkdir(parents=True, exist_ok=True)
    rows = []
    print(f"Python {sys.version.split()[0]}, {os.cpu_count()} CPUs, {args.workers} load workers", flush=True)
    with ExitStack() as stack:
        temp = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="cef742-", ignore_cleanup_errors=True)))
        directories = {variant: temp / variant for variant in ("baseline", "split")}
        for variant, ref in (("baseline", args.baseline), ("split", args.split)):
            prepare_tests(ref, directories[variant], variant)
        for _ in range(args.workers):
            worker = subprocess.Popen([sys.executable, "-c", "while True: pass"],
                                      stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
            stack.callback(stop_worker, worker)
        for pair in range(1, args.pairs + 1):
            order = ("baseline", "split") if (pair + args.shard) % 2 else ("split", "baseline")
            for variant in (*order, "resize"):
                log = results / f"{pair:02d}-{variant}.log"
                directory = directories["baseline" if variant == "baseline" else "split"]
                row = run_suite(directory, log, variant)
                row.update(pair=pair, variant=variant, shard=args.shard, python=sys.version.split()[0],
                           workers=args.workers)
                rows.append(row)
                (results / "results.json").write_text(json.dumps(rows, indent=2), encoding="utf-8")
                print(f"Pair {pair:02d}/{args.pairs} {variant}: {row['result']} "
                      f"({row['seconds']}s, exit {row['exit_code']})", flush=True)
    return int(any(row["variant"] != "baseline" and row["result"] != "pass" for row in rows))


def report(root, jobs, pairs):
    files = sorted(root.glob("*/results.json"))
    rows = [row for path in files for row in json.loads(path.read_text(encoding="utf-8"))]
    summary = ["### Issue #742 paired CI stress", "",
               "| Variant | Tests run | Passed | Resize-only timeouts | Exit hangs after passing | Other failures |",
               "| --- | ---: | ---: | ---: | ---: | ---: |"]
    failed = {}
    for variant in ("baseline", "split", "resize"):
        counts = Counter(row["result"] for row in rows if row["variant"] == variant)
        suites = counts.total()
        resize = sum(count for name, count in counts.items() if name.startswith("resize-only"))
        failed[variant] = suites - counts["pass"]
        summary.append(f"| {variant} | {suites} | {counts['pass']} | {resize} | "
                       f"{counts['post-suite exit timeout']} | "
                       f"{failed[variant] - resize - counts['post-suite exit timeout']} |")
        print(variant, dict(counts))
    summary.extend(("", f"Received results from {len(files)} of {jobs} jobs."))
    text = "\n".join(summary) + "\n"
    print(text)
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as output:
        output.write(text)
    return int(len(files) != jobs or len(rows) != jobs * pairs * 3 or failed["split"] or failed["resize"])


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--suite-child", type=Path)
    parser.add_argument("--testcase")
    parser.add_argument("--exit-marker", type=Path)
    parser.add_argument("--report", type=Path)
    parser.add_argument("--results", type=Path)
    parser.add_argument("--baseline")
    parser.add_argument("--split")
    parser.add_argument("--pairs", type=int, default=10)
    parser.add_argument("--jobs", type=int, default=12)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--shard", type=int)
    args = parser.parse_args()
    if args.suite_child:
        return launch_suite(args.suite_child, args.testcase, args.exit_marker)
    return report(args.report, args.jobs, args.pairs) if args.report else stress(args)


if __name__ == "__main__":
    sys.exit(main())
