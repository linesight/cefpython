"""Record the close and shutdown phases of fresh CEF processes on macOS."""

from collections import Counter
from contextlib import ExitStack
import json
import os
from pathlib import Path
import runpy
import signal
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
BEFORE_SHUTDOWN = 'Entering cef.Shutdown()'
AFTER_SHUTDOWN = 'Returned from cef.Shutdown()'
BROWSER_CLOSED = 'OnBeforeClose delivered'


def run_child(case, profile):
    from cefpython3 import cefpython as cef

    initialize = cef.Initialize
    shutdown = cef.Shutdown

    def initialize_probe(settings, *, switches=None):
        return initialize({**settings, 'root_cache_path': profile}, switches={
            **(switches or {}), 'use-mock-keychain': '',
        })

    def shutdown_probe():
        print(BEFORE_SHUTDOWN, flush=True)
        shutdown()
        print(AFTER_SHUTDOWN, flush=True)

    print(f'Using {cef.__file__}', flush=True)
    if case == 'initialize':
        assert initialize_probe({'remote_debugging_port': -1,
                                 'log_severity': cef.LOGSEVERITY_WARNING})
        deadline = time.monotonic() + 0.25
        while time.monotonic() < deadline:
            cef.MessageLoopWork()
            time.sleep(0.01)
        shutdown_probe()
        return

    cef.Initialize = initialize_probe
    cef.Shutdown = shutdown_probe
    suite = ROOT / 'unittests'
    sys.path.insert(0, str(suite))
    import autoresize_test

    def on_before_close(self, browser, **kwargs):
        print(BROWSER_CLOSED, flush=True)

    autoresize_test.AutoResizeHandler.OnBeforeClose = on_before_close
    runner = str(suite / '_test_runner.py')
    sys.argv = [runner, 'autoresize_test.AutoResizeTest_IsolatedTest.test_content_resize']
    runpy.run_path(runner, run_name='__main__')


def kill_group(process):
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    process.wait()


def collect_sample(process, output):
    with output.open('wb') as report:
        try:
            subprocess.run(['sample', str(process.pid), '2', '10'], stdout=report,
                           stderr=subprocess.STDOUT, timeout=8, check=False)
        except subprocess.TimeoutExpired:
            report.write(b'\nsample exceeded its timeout\n')


def run_case(case, package, log):
    start = time.monotonic()
    with tempfile.TemporaryDirectory(prefix='cef-mac-shutdown-') as profile:
        with log.open('wb') as output:
            process = subprocess.Popen(
                [sys.executable, '-u', __file__, '--child', case, profile],
                cwd=profile, stdout=output, stderr=subprocess.STDOUT,
                start_new_session=True, env={**os.environ, 'PYTHONPATH': str(package)},
            )
            try:
                exit_code = process.wait(timeout=25)
            except subprocess.TimeoutExpired:
                collect_sample(process, log.with_suffix('.sample'))
                try:
                    exit_code = process.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    exit_code = 'timeout'
            finally:
                kill_group(process)
    output = log.read_text(errors='replace')
    if exit_code == 0:
        result = 'pass'
    elif exit_code == 'timeout' and AFTER_SHUTDOWN in output:
        result = 'exit timeout after shutdown'
    elif exit_code == 'timeout' and BEFORE_SHUTDOWN in output:
        result = 'shutdown timeout'
    elif exit_code == 'timeout':
        result = 'timeout before shutdown'
    else:
        result = 'failure'
    return dict(result=result, code=exit_code, seconds=round(time.monotonic() - start, 2),
                closed_before_shutdown=BROWSER_CLOSED in output.split(BEFORE_SHUTDOWN)[0],
                resize_checks='OnAutoResize reported the changed content size' in output)


def run_pairs(stock, candidate, results, shard):
    results.mkdir(parents=True, exist_ok=True)
    packages = {'stock': stock, 'close_patch': candidate}
    rows = []
    with ExitStack() as stack:
        for _ in range(3):
            worker = subprocess.Popen([sys.executable, '-c', 'while True: pass'],
                                      start_new_session=True)
            stack.callback(kill_group, worker)
        for pair in range(1, 5):
            order = tuple(packages) if (pair + shard) % 2 else tuple(reversed(packages))
            for case in ('initialize', 'resize'):
                for variant in order:
                    log = results / f'{pair:02d}-{case}-{variant}.log'
                    row = run_case(case, packages[variant], log)
                    row.update(pair=pair, case=case, variant=variant)
                    print(json.dumps(row), flush=True)
                    rows.append(row)
                    (results / 'results.json').write_text(json.dumps(rows, indent=2))
    print(Counter((r['case'], r['variant'], r['result']) for r in rows))
    return int(any(r['result'] != 'pass' for r in rows))


if __name__ == '__main__':
    if sys.argv[1] == '--child':
        run_child(*sys.argv[2:])
    else:
        stock, candidate, results, shard = sys.argv[1:]
        raise SystemExit(run_pairs(Path(stock).resolve(), Path(candidate).resolve(),
                                   Path(results).resolve(), int(shard)))
