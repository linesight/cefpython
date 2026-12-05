# Copyright (c) 2026 CEF Python, see the Authors file.
# All rights reserved. Licensed under BSD 3-clause license.
# Project website: https://github.com/cztomczak/cefpython

"""Javascript bindings and callbacks in a cross-site iframe, in each
renderer process model (Issue #468).

The page is served from 127.0.0.1 and its iframe from localhost, which are
different sites. The same checks run in three test processes:
 - the default: site isolation, the iframe runs in its own renderer process,
 - the site-per-process switch: the same, set explicitly,
 - the disable-site-isolation-trials switch: the iframe shares the main
   frame's renderer process.

Checked:
 1. With bindToFrames=True the cross-site iframe gets the bindings, and runs
    in the expected process. Callback ids are counted per renderer process,
    so the first callbacks of the main frame and the iframe have the same id
    in two processes and different ids in one.
 2. JavascriptCallback.Call() runs the callback in the frame that passed
    it. In two processes the callback ids are the same, so a call sent to
    the wrong process would run the wrong callback.
 3. Rebind() updates the bindings in the iframe.
 4. After SetJavascriptBindings() with bindToFrames=False, the main frame
    gets the new bindings and a new document in the iframe gets none.
 5. SetJavascriptBindings() with bindToFrames=True sets the bindings in the
    iframe that is already loaded.
"""

import unittest
# noinspection PyUnresolvedReferences
import _test_runner
from _common import *

from cefpython3 import cefpython as cef

import http.server
import os
import socketserver
import sys
import threading
import time

TIMEOUT = 20

# Loop experiment: CEFPYTHON_TEST_VARIANT selects how the test starts its
# browser and how it waits. The steps of the test are a generator that yields
# (condition, timeout) for each wait and receives whether the condition became
# true in time. See run_steps().
#   baseline   MessageLoopWork() polling, the browser starts on the page
#   blank      the same polling, the browser starts on about:blank and then
#              loads the page
#   loop       one blocking cef.MessageLoop() for the whole test, the steps
#              advance from tasks on the UI thread
#   blankloop  both of the above
#   late<N>    as baseline, but the page adds its iframe N ms after its script
#              started, from a timer
#   posted     as baseline, but the browser is created by a task that the
#              first MessageLoopWork() call runs, not before any loop work
#   postedloop the same, with the task run inside a blocking cef.MessageLoop()
#   nospare    as baseline, with Chromium's spare renderer process disabled
VARIANT = os.environ.get("CEFPYTHON_TEST_VARIANT", "baseline")
assert (VARIANT in ("baseline", "blank", "blankwait", "loop", "blankloop",
                    "posted", "postedloop", "nospare")
        or (VARIANT.startswith("late") and VARIANT[4:].isdigit())), VARIANT
NO_SPARE = VARIANT == "nospare"
IFRAME_DELAY_MS = int(VARIANT[4:]) if VARIANT.startswith("late") else 0
START_BLANK = VARIANT in ("blank", "blankwait", "blankloop")
WAIT_BLANK = VARIANT == "blankwait"  # load the page after about:blank loaded
BLOCKING_LOOP = VARIANT in ("loop", "blankloop", "postedloop")
POST_CREATE = VARIANT in ("posted", "postedloop")


TRACE = bool(os.environ.get("CEFPYTHON_TEST_TRACE"))
UI_CALLS = []  # (start epoch, seconds) of each MessageLoopWork() when tracing


def wait_polling(condition, timeout):
    """run_message_loop_until() that, when tracing, times each call of
    MessageLoopWork(). A long call is the UI thread busy with a task."""
    if not TRACE:
        return run_message_loop_until(condition, timeout)
    deadline = time.monotonic() + timeout
    while True:
        started = time.time()
        began = time.monotonic()
        cef.MessageLoopWork()
        UI_CALLS.append((started, time.monotonic() - began))
        if condition():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.01)


def trace_snapshot(marks, console_messages, frames=None):
    """Print one TRACE_JSON line: when the processes of this browser started,
    next to the page events, all as epoch seconds. See CEFPYTHON_TEST_TRACE."""
    import json
    import psutil
    me = psutil.Process()
    procs = []
    for child in me.children(recursive=True):
        try:
            cmd = child.cmdline()
            kind = next((a[7:] for a in cmd if a.startswith("--type=")), "?")
            client_id = next((a.split("=", 1)[1] for a in cmd
                              if a.startswith("--renderer-client-id=")), None)
            procs.append({"type": kind, "pid": child.pid,
                          "start": child.create_time(),
                          "client_id": client_id,
                          "ppid": child.ppid()})
        except psutil.Error:
            pass
    pages = {}
    for message in console_messages:
        words = message.split(" ")
        if len(words) == 3 and words[0] == "TRACE":
            pages[words[1]] = float(words[2]) / 1000.0
    # The calls of MessageLoopWork() up to a second after the iframe tag
    tag = pages.get("iframe-tag")
    calls = [c for c in UI_CALLS if tag is None or c[0] < tag + 1.0]
    longest = sorted(calls, key=lambda c: -c[1])[:6]
    print("TRACE_JSON " + json.dumps({
        "browser_start": me.create_time(), "marks": marks, "pages": pages,
        "procs": procs, "frames": frames or {},
        "ui_calls": {"n": len(calls),
                     "longest": [[round(s, 4), round(d, 4)]
                                 for s, d in longest]}}))


def cpu_model():
    try:
        with open("/proc/cpuinfo") as f:
            for line in f:
                if line.startswith("model name"):
                    return line.split(":", 1)[1].strip()
    except OSError:
        pass
    try:
        import subprocess
        return subprocess.check_output(
            ["sysctl", "-n", "machdep.cpu.brand_string"],
            universal_newlines=True).strip()
    except Exception:
        return "?"


def trace_times(init_started, init, steps, shutdown, test_started,
                server_ready):
    """Print one TRACE_TIME line: seconds spent in each phase of the process.
    import: process start to test start, server: PageServer() alone,
    pre_init: test start to cef.Initialize()."""
    import json
    import psutil
    started = psutil.Process().create_time()
    print("TRACE_TIME " + json.dumps({
        "import": round(test_started - started, 3),
        "server": round(server_ready - test_started, 3),
        "pre_init": round(init_started - test_started, 3),
        "init": round(init, 3),
        "steps": round(steps, 3), "shutdown": round(shutdown, 3),
        "end_age": round(time.time() - started, 3),
        "cpus": os.cpu_count(), "cpu": cpu_model()}))


def with_extra_switches(switches):
    """CEFPYTHON_TEST_EXTRA_SWITCHES adds command line switches to the test:
    name[=value] items separated by ';'."""
    merged = dict(switches)
    items = os.environ.get("CEFPYTHON_TEST_EXTRA_SWITCHES", "").split(";")
    if NO_SPARE:
        items.append("disable-features=SpareRendererForSitePerProcess")
    for item in items:
        if item:
            name, _, value = item.partition("=")
            if name == "disable-features" and merged.get(name):
                value = merged[name] + "," + value
            merged[name] = value
    return merged


def slow_ui_thread():
    """Linux only. Called on the UI thread, after the browser is created and
    before the page loads. CEFPYTHON_TEST_UI_CORE pins this thread alone to a
    CPU that busy processes share, CEFPYTHON_TEST_UI_NICE lowers its priority.
    The renderer processes are not affected."""
    core = os.environ.get("CEFPYTHON_TEST_UI_CORE")
    if core:
        os.sched_setaffinity(0, {int(core)})
    nice = os.environ.get("CEFPYTHON_TEST_UI_NICE")
    if nice:
        os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), int(nice))
    if core or nice:
        tid = threading.get_native_id()
        print("UI thread {tid}: cpus={cpus} nice={nice}".format(
            tid=tid, cpus=sorted(os.sched_getaffinity(0)),
            nice=os.getpriority(os.PRIO_PROCESS, tid)))


def run_steps(steps):
    if BLOCKING_LOOP:
        run_steps_in_message_loop(steps)
    else:
        run_steps_polling(steps)


def run_steps_polling(steps):
    try:
        request = next(steps)
        while True:
            request = steps.send(wait_polling(*request))
    except StopIteration:
        pass


def run_steps_in_message_loop(steps):
    """A single blocking cef.MessageLoop(). The steps advance from tasks
    on the UI thread. CEF can run its main message loop only once."""
    errors = []

    def advance(result):
        try:
            condition, timeout = steps.send(result)
        except StopIteration:
            cef.QuitMessageLoop()
            return
        except BaseException as exc:
            errors.append(exc)
            cef.QuitMessageLoop()
            return
        wait(condition, time.monotonic() + timeout)

    def wait(condition, deadline):
        try:
            done = condition()
        except BaseException as exc:
            errors.append(exc)
            cef.QuitMessageLoop()
            return
        if done:
            cef.PostTask(cef.TID_UI, advance, True)
        elif time.monotonic() >= deadline:
            cef.PostTask(cef.TID_UI, advance, False)
        else:
            cef.PostDelayedTask(cef.TID_UI, 10, wait, condition, deadline)

    # The test runs up to its first wait here, outside of the loop.
    try:
        condition, timeout = next(steps)
    except StopIteration:
        return
    cef.PostTask(cef.TID_UI, wait, condition, time.monotonic() + timeout)
    cef.MessageLoop()
    if errors:
        raise errors[0]


# Each document logs the bindings that its first script sees, and again a
# bit later, with a random id of the document. It waits for the bindings,
# which may reach its renderer process after its page started, and passes
# a callback to Python.
PAGE = """
<!DOCTYPE html>
<html><head><title>{name}</title></head><body>
<h1>{name}</h1>
{iframe}
<script>
console.log("TRACE {name}-script " + (performance.timeOrigin + performance.now()));
var NAME = "{name}";
var DOCUMENT = Math.random().toString(36).slice(2);
function describe() {{
    return typeof bound_value === "undefined" ? "no bindings"
           : "bound_value=" + bound_value;
}}
function log(when) {{
    console.log(NAME + " " + DOCUMENT + " " + when + ": " + describe());
}}
log("first script");
setTimeout(function() {{ log("later"); }}, 500);
function handle(command, report) {{
    if (command === "reload") {{
        location.reload();
        return;
    }}
    if (command === "document") {{
        report(NAME, DOCUMENT);
    }} else {{
        report(NAME, command === "value" ? describe() : command);
    }}
}}
function start() {{
    if (typeof register !== "function") {{
        setTimeout(start, 10);
        return;
    }}
    register(NAME, handle);
}}
start();
</script>
</body></html>
"""


class PageServer(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self):
        # HTTPServer.server_bind() sets server_name with socket.getfqdn(), a
        # reverse lookup of the address. On the GitHub Actions macOS runners
        # that lookup takes about 35 seconds. Only CGI uses server_name.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def __init__(self):
        super(PageServer, self).__init__(("127.0.0.1", 0), PageHandler)
        port = self.server_port
        self.main_url = "http://127.0.0.1:{port}/main".format(port=port)
        self.frame_url = "http://localhost:{port}/frame".format(port=port)
        if IFRAME_DELAY_MS:
            iframe = ('<script>setTimeout(function () {{'
                      ' console.log("TRACE iframe-tag " + '
                      '(performance.timeOrigin + performance.now()));'
                      ' var f = document.createElement("iframe");'
                      ' f.src = "{url}"; document.body.appendChild(f);'
                      ' }}, {delay});</script>'
                      .format(url=self.frame_url, delay=IFRAME_DELAY_MS))
        else:
            iframe = ('<script>console.log("TRACE iframe-tag " + '
                      '(performance.timeOrigin + performance.now()));</script>'
                      '<iframe src="{url}"></iframe>'.format(url=self.frame_url))
        self.pages = {
            "/main": PAGE.format(name="main", iframe=iframe),
            "/frame": PAGE.format(name="frame", iframe=""),
        }


class PageHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        page = self.server.pages.get(self.path)
        if page is None:
            self.send_error(404)
            return
        body = page.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


def create_bindings(external, bind_to_frames, value):
    bindings = cef.JavascriptBindings(bindToFrames=bind_to_frames,
                                      bindToPopups=False)
    bindings.SetFunction("register", external.register)
    bindings.SetProperty("bound_value", value)
    return bindings


class JavascriptBindingsChecks(object):
    # Set by the test cases below.
    SWITCHES = None  # switches for cef.Initialize()
    SEPARATE_PROCESS = None  # whether the iframe runs in its own process

    def test_cross_site_iframe(self):
        test_started = time.time()
        print("")
        print("CEF Python {ver}".format(ver=cef.__version__))
        print("Python {ver}".format(ver=sys.version[:6]))
        switches = with_extra_switches(self.SWITCHES)
        print("Switches: {switches}".format(switches=switches))
        print("Variant: {variant}".format(variant=VARIANT))

        server = PageServer()
        server_ready = time.time()
        thread = threading.Thread(target=server.serve_forever)
        thread.daemon = True
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        settings = {
            "log_severity": cef.LOGSEVERITY_ERROR,
            "log_file": "",
            "root_cache_path": ROOT_CACHE_PATH,
        }
        init_started = time.time()
        cef.Initialize(settings, switches=switches)
        init_seconds = time.time() - init_started

        cef_active = True

        def shutdown_cef():
            nonlocal cef_active
            if cef_active:
                cef_active = False
                cef.Shutdown()

        self.addCleanup(shutdown_cef)
        subtest_message("cef.Initialize() ok")

        steps_started = time.time()
        run_steps(self._steps(server))
        steps_seconds = time.time() - steps_started
        shutdown_started = time.time()
        shutdown_cef()
        if TRACE:
            trace_times(init_started, init_seconds, steps_seconds,
                        time.time() - shutdown_started, test_started,
                        server_ready)
        subtest_message("cef.Shutdown() ok")
        show_test_summary(__file__)

    def _steps(self, server):
        """The steps of the test, a generator of waits, see run_steps()."""
        external = External(self)
        handler = Handler()
        marks = {}
        first_url = "about:blank" if START_BLANK else server.main_url
        bindings = create_bindings(external, True, 1)

        def create():
            marks["create"] = time.time()
            new_browser = cef.CreateBrowserSync(
                url=first_url, window_title="Javascript bindings")
            marks["created"] = time.time()
            slow_ui_thread()
            new_browser.SetClientHandler(handler)
            new_browser.SetJavascriptBindings(bindings)
            return new_browser

        if POST_CREATE:
            created = []

            def create_task():
                marks["task"] = time.time()
                try:
                    created.append(create())
                except BaseException as exc:
                    created.append(exc)

            marks["post"] = time.time()
            cef.PostTask(cef.TID_UI, create_task)
            ran = yield (lambda: bool(created), TIMEOUT)
            self.assertTrue(ran, "Timed out waiting for the task that"
                                 " creates the browser")
            if isinstance(created[0], BaseException):
                raise created[0]
            browser = created[0]
        else:
            browser = create()
        if WAIT_BLANK:
            blank_loaded = yield (lambda: handler.blank_loaded, TIMEOUT)
            self.assertTrue(blank_loaded,
                            "Timed out waiting for about:blank to load")
            marks["blank_loaded"] = time.time()
        if START_BLANK:
            marks["loadurl"] = time.time()
            browser.LoadUrl(server.main_url)
        subtest_message("cef.CreateBrowserSync() ok")

        # 1. Both frames call the "register" binding.
        registered = yield (lambda: external.registered("main", "frame"),
                            TIMEOUT)
        if TRACE:
            # CEF frame identifiers, "<renderer client id>-<token>"
            trace_snapshot(marks, handler.console_messages, {
                name: callback.GetFrame().GetIdentifier()
                for name, callback in external.callbacks.items()})
        self.assertTrue(
            registered,
            "Timed out waiting for both frames to call register(),"
            " registered: {registered}, load errors: {errors}".format(
                registered=external.registrations,
                errors=handler.load_errors))
        main_callback = external.callbacks["main"]
        frame_callback = external.callbacks["frame"]
        self.assertTrue(main_callback.GetFrame().IsMain())
        self.assertFalse(frame_callback.GetFrame().IsMain())
        self.assertEqual(frame_callback.GetFrame().GetUrl(),
                         server.frame_url)
        # Callback ids are counted per renderer process. In one process the
        # second callback gets the next id.
        if self.SEPARATE_PROCESS:
            self.assertEqual(
                main_callback.GetId(), frame_callback.GetId(),
                "The iframe does not run in its own renderer process")
        else:
            self.assertNotEqual(
                main_callback.GetId(), frame_callback.GetId(),
                "The iframe does not share the main frame's renderer process")
        reports = yield from external.call(["main", "frame"], "value")
        self.assertEqual(reports, [("frame", "bound_value=1"),
                                   ("main", "bound_value=1")])
        subtest_message("bindings in the cross-site iframe ok")

        # 2. Each callback runs in its own frame: a call to one frame's
        # callback is answered by that frame.
        for name in ("main", "frame"):
            token = name + " token"
            reports = yield from external.call([name], token)
            self.assertEqual(reports, [(name, token)])
        subtest_message("JavascriptCallback.Call() in the cross-site"
                        " iframe ok")

        # 3. Rebind() updates both frames. Each call is sent after the
        # bindings, through the same frame.
        bindings.SetProperty("bound_value", 2)
        bindings.Rebind()
        reports = yield from external.call(["main", "frame"], "value")
        self.assertEqual(reports, [("frame", "bound_value=2"),
                                   ("main", "bound_value=2")])
        subtest_message("Rebind() in the cross-site iframe ok")

        # 4. Bindings only for the main frame. Then a new document in the
        # iframe, which gets no bindings.
        browser.SetJavascriptBindings(create_bindings(external, False, 3))
        reports = yield from external.call(["main"], "value")
        self.assertEqual(reports, [("main", "bound_value=3")])
        reports = yield from external.call(["frame"], "document")
        old_document = reports[0][1]
        external.callbacks["frame"].Call("reload", external.report)
        del frame_callback
        reloaded = yield (lambda: handler._new_document("frame", old_document),
                          TIMEOUT)
        self.assertTrue(
            reloaded,
            "Timed out waiting for the reloaded iframe, console: "
            + str(handler.console_messages))
        new_document = handler._new_document("frame", old_document)
        for when in ("first script", "later"):
            self.assertEqual(
                handler._description("frame", new_document, when),
                "no bindings", when)
        subtest_message("bindToFrames=False in the cross-site iframe ok")

        # 5. Bindings for all frames again. The iframe that is loaded now
        # gets them without a new document.
        external.registrations = []
        browser.SetJavascriptBindings(create_bindings(external, True, 4))
        registered = yield (lambda: external.registered("frame"), TIMEOUT)
        self.assertTrue(
            registered,
            "Timed out waiting for the loaded iframe to get the bindings")
        reports = yield from external.call(["main", "frame"], "value")
        self.assertEqual(reports, [("frame", "bound_value=4"),
                                   ("main", "bound_value=4")])
        reports = yield from external.call(["frame"], "document")
        self.assertEqual(reports, [("frame", new_document)])
        subtest_message("SetJavascriptBindings() in a loaded cross-site"
                        " iframe ok")

        del main_callback
        external.callbacks.clear()
        browser.CloseBrowser(True)
        del browser
        yield (lambda: False, 0.25)


class JavascriptBindingsDefaultTest_IsolatedTest(JavascriptBindingsChecks,
                                                 unittest.TestCase):
    # Site isolation is the default on desktop platforms.
    SWITCHES = {}
    SEPARATE_PROCESS = True


class JavascriptBindingsSitePerProcessTest_IsolatedTest(
        JavascriptBindingsChecks, unittest.TestCase):
    SWITCHES = {"site-per-process": ""}
    SEPARATE_PROCESS = True


class JavascriptBindingsSharedProcessTest_IsolatedTest(
        JavascriptBindingsChecks, unittest.TestCase):
    SWITCHES = {"disable-site-isolation-trials": ""}
    SEPARATE_PROCESS = False


class External(object):
    def __init__(self, test_case):
        self.test_case = test_case
        self.callbacks = {}  # frame name -> JavascriptCallback
        self.registrations = []  # frame names, in the order of the calls
        self.reports = []

    def register(self, name, js_callback):
        self.callbacks[name] = js_callback
        self.registrations.append(name)

    def registered(self, *names):
        return all(name in self.registrations for name in names)

    def call(self, names, command):
        """A generator of waits, see run_steps(): call the callbacks of
        the frames and return the sorted reports."""
        self.reports = []
        for name in names:
            self.callbacks[name].Call(command, self.report)
        reported = yield (lambda: len(self.reports) >= len(names), TIMEOUT)
        self.test_case.assertTrue(
            reported,
            "Timed out waiting for the reports of {names} to {command},"
            " reports: {reports}".format(names=names, command=command,
                                         reports=self.reports))
        # A callback called in the wrong process would report a second time
        # after the first reports.
        yield (lambda: False, 0.25)
        return sorted(self.reports)

    def report(self, name, result):
        self.reports.append((name, result))


class Handler(object):
    def __init__(self):
        self.load_errors = []
        self.console_messages = []
        self.blank_loaded = False

    def OnLoadEnd(self, frame, http_code, **_):
        if frame.IsMain() and frame.GetUrl() == "about:blank":
            self.blank_loaded = True

    def OnLoadError(self, frame, error_code, failed_url, **_):
        self.load_errors.append((failed_url, error_code))

    def OnConsoleMessage(self, message, **_):
        print("[console] " + message)
        self.console_messages.append(message)

    def _messages(self):
        """(frame name, document id, when, description) of each message
        logged by PAGE."""
        for message in self.console_messages:
            words = message.split(" ", 2)
            if len(words) == 3 and ": " in words[2]:
                when, description = words[2].split(": ", 1)
                yield words[0], words[1], when, description

    def _new_document(self, name, old_document):
        """The id of a document of the frame other than |old_document|
        that logged its "later" message."""
        for frame, document, when, _ in self._messages():
            if (frame == name and document != old_document
                    and when == "later"):
                return document
        return None

    def _description(self, name, document, when):
        for message in self._messages():
            if message[:3] == (name, document, when):
                return message[3]
        return None


if __name__ == "__main__":
    _test_runner.main(os.path.basename(__file__))
