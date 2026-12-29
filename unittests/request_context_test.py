# Copyright (c) 2026 CEF Python, see the Authors file.
# All rights reserved. Licensed under BSD 3-clause license.
# Project website: https://github.com/cztomczak/cefpython

"""RequestContext and incognito mode binding tests (Issue #244).

Checked:
 1. Pre-Initialize() errors for GetGlobalContext() and CreateContext().
 2. Global vs. in-memory context wiring on CreateBrowserSync(),
    Browser.GetRequestContext(), GetCookieManager(), and WebRequest.Create().
 3. RequestContextSettings marshaling (accept_language_list,
    cookieable_schemes_*, cache_path with relative path, nonexistent child
    directory, and pathlib.Path; persist_session_cookies is accepted, its
    effect is not verified here).
 4. CreateContext(..., on_initialized=...) for in-memory, Default, and a new
    non-Default disk-backed profile directory (creating a browser on the first
    try inside the callback without polling), keyword-only dispatch on TID_UI,
    concurrent pending callbacks, nested creation inside a callback, callback
    retention while pending and release on completion/shutdown, sys.excepthook
    forwarding, no duplicate delivery, and cancellation on Shutdown().
 5. Invalid argument errors (including pre-Initialize() and post-Shutdown()).
 6. Post-shutdown read-only SQLite check that Default contains global_cookie,
    Profile1 contains profile1_cookie, and none of the checked in-memory
    cookie names appear in discovered Cookies DBs under root_cache_path.
 7. unique_request_context_per_browser=True smoke test: default browsers get
    non-global contexts sharing storage, while an explicit in-memory context
    stays isolated. The Python binding does not expose handler identity, so
    uniqueness itself is not asserted here.
"""

import unittest
# noinspection PyUnresolvedReferences
import _test_runner
from _common import *

from cefpython3 import cefpython as cef

import http.server
import json
import os
import pathlib
import shutil
import socketserver
import sqlite3
import sys
import tempfile
import threading
import traceback
import urllib.parse
import weakref

PAGE = """
<!DOCTYPE html>
<html>
<head><title>page</title></head>
<body>
<script>
var query = new URLSearchParams(location.search);
var report = {
    id: query.get("id"),
    cookies_before: document.cookie,
    language: navigator.language
};
var cookie = query.get("cookie");
if (cookie) {
    document.cookie = cookie + "=1; max-age=86400; path=/";
}
report.cookies_after = document.cookie;
fetch("/report?data=" + encodeURIComponent(JSON.stringify(report)));
</script>
</body>
</html>
"""


class PageServer(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self):
        # Avoid slow socket.getfqdn() reverse lookup on macOS CI runners.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def __init__(self):
        super(PageServer, self).__init__(("127.0.0.1", 0), PageHandler)
        self.base_url = "http://127.0.0.1:{port}".format(port=self.server_port)
        self.reports = {}
        self.requests = []  # (path, Cookie header, Accept-Language header)


class PageHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        url = urllib.parse.urlparse(self.path)
        self.server.requests.append((self.path,
                                     self.headers.get("Cookie"),
                                     self.headers.get("Accept-Language")))
        headers = {}
        if url.path == "/page":
            body = PAGE.encode("utf-8")
            content_type = "text/html; charset=utf-8"
        elif url.path == "/report":
            report = json.loads(urllib.parse.parse_qs(url.query)["data"][0])
            self.server.reports[report["id"]] = report
            body = b"ok"
            content_type = "text/plain"
        elif url.path == "/set-cookie":
            headers["Set-Cookie"] = "web_request_cookie=1; Max-Age=86400; Path=/"
            body = b"ok"
            content_type = "text/plain"
        elif url.path == "/echo":
            body = b"ok"
            content_type = "text/plain"
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


class RequestContextTest_IsolatedTest(unittest.TestCase):
    def test_request_context(self):
        """One CEF Initialize/Shutdown lifecycle per process; _test_runner.py
        isolates each test class."""

        print("")
        print("CEF Python {ver}".format(ver=cef.__version__))
        print("Python {ver}".format(ver=sys.version[:6]))

        with self.assertRaisesRegex(Exception, "Initialize"):
            cef.RequestContext.GetGlobalContext()
        with self.assertRaisesRegex(Exception, "Initialize"):
            cef.RequestContext.CreateContext(
                    on_initialized=lambda *, request_context: None)
        subtest_message("pre-Initialize() errors ok")

        server = PageServer()
        thread = threading.Thread(target=server.serve_forever)
        thread.daemon = True
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        # Fallback when CEFPYTHON_TEST_ROOT_CACHE_PATH is unset.
        root_cache_path = ROOT_CACHE_PATH
        if not root_cache_path:
            root_cache_path = tempfile.mkdtemp()
            self.addCleanup(shutil.rmtree, root_cache_path, ignore_errors=True)

        settings = {
            "windowless_rendering_enabled": True,
            "root_cache_path": root_cache_path,
            "remote_debugging_port": -1,
        }
        switches = {
            "disable-gpu": "",
            "disable-gpu-compositing": "",
        }
        self.assertTrue(cef.Initialize(settings=settings, switches=switches))
        cef_active = True

        def shutdown_cef():
            nonlocal cef_active
            if cef_active:
                cef_active = False
                cef.Shutdown()
        self.addCleanup(shutdown_cef)
        subtest_message("cef.Initialize() ok")

        browsers = []

        def create_page_browser(name, context=None, cookie=None):
            window_info = cef.WindowInfo()
            window_info.SetAsOffscreen(0)
            url = "{base}/page?id={name}".format(base=server.base_url,
                                                 name=name)
            if cookie:
                url += "&cookie=" + cookie
            browser = cef.CreateBrowserSync(window_info=window_info, url=url,
                                            request_context=context)
            if browser is not None:
                browsers.append(browser)
                browser.SetClientHandler(RenderHandler())
            return browser

        def open_page(name, context=None, cookie=None):
            browser = create_page_browser(name, context, cookie)
            self.assertIsNotNone(browser, "Failed to create browser " + name)
            completed = run_message_loop_until(
                    lambda: name in server.reports)
            self.assertTrue(completed, "Timed out waiting for page " + name)
            return browser, server.reports[name]

        def visit_cookie_names(cookie_manager):
            """Names of all the cookies; there must be at least one."""
            visitor = CookieVisitor()
            self.assertTrue(cookie_manager.VisitAllCookies(visitor))
            completed = run_message_loop_until(lambda: visitor.done)
            self.assertTrue(completed, "Timed out visiting the cookies")
            return visitor.names

        def web_request(path, context=None):
            """Returns the names of the cookies that the server got."""
            request = cef.Request.CreateRequest()
            request.SetUrl(server.base_url + path)
            request.SetMethod("GET")
            request.SetFlags(cef.Request.Flags["AllowStoredCredentials"])
            client = WebRequestClient()
            count = len(server.requests)
            created = cef.WebRequest.Create(request, client,
                                            request_context=context)
            completed = run_message_loop_until(lambda: client.completed)
            self.assertTrue(completed, "Timed out waiting for " + path)
            self.assertEqual(created.GetRequestStatus(),
                             cef.WebRequest.Status["Success"])
            made = [r for r in server.requests[count:] if r[0] == path]
            self.assertEqual(len(made), 1)
            return cookie_names(made[0][1] or "")

        def run_checks():
            default_dir = os.path.join(root_cache_path, "Default")

            # Global context vs. in-memory context
            global_ctx = cef.RequestContext.GetGlobalContext()
            self.assertTrue(global_ctx.IsGlobal())
            self.assertTrue(same_path(global_ctx.GetCachePath(), default_dir))
            g1, report = open_page("g1", cookie="global_cookie")
            self.assertEqual(cookie_names(report["cookies_before"]), set())

            incognito = cef.RequestContext.CreateContext()
            self.assertEqual(incognito.GetCachePath(), "")
            self.assertFalse(incognito.IsGlobal())
            i1, report = open_page("i1", incognito, cookie="incognito_cookie")
            self.assertEqual(cookie_names(report["cookies_before"]), set())

            # Later default browser still shares storage with global context
            g2, report = open_page("g2")
            self.assertEqual(cookie_names(report["cookies_before"]),
                             {"global_cookie"})

            # Browser.GetRequestContext()
            i1_ctx = i1.GetRequestContext()
            self.assertTrue(i1_ctx.IsSame(incognito))
            self.assertTrue(i1_ctx.IsSharingWith(incognito))
            self.assertFalse(i1_ctx.IsSharingWith(global_ctx))
            g1_ctx = g1.GetRequestContext()
            self.assertTrue(g1_ctx.IsSharingWith(global_ctx))
            self.assertFalse(g1_ctx.IsSharingWith(incognito))
            self.assertTrue(g2.GetRequestContext().IsSharingWith(global_ctx))
            subtest_message("global, in-memory and Browser.GetRequestContext ok")

            # GetCookieManager() and WebRequest.Create(request_context=...)
            self.assertEqual(visit_cookie_names(incognito.GetCookieManager()),
                             {"incognito_cookie"})
            self.assertEqual(
                    visit_cookie_names(cef.CookieManager.GetGlobalManager()),
                    {"global_cookie"})
            self.assertEqual(web_request("/echo", incognito),
                             {"incognito_cookie"})
            self.assertEqual(web_request("/echo"), {"global_cookie"})
            self.assertEqual(web_request("/set-cookie", incognito),
                             {"incognito_cookie"})
            self.assertEqual(visit_cookie_names(incognito.GetCookieManager()),
                             {"incognito_cookie", "web_request_cookie"})
            self.assertEqual(
                    visit_cookie_names(global_ctx.GetCookieManager()),
                    {"global_cookie"})
            subtest_message("GetCookieManager() and WebRequest.Create() ok")

            # RequestContextSettings marshaling
            french = cef.RequestContext.CreateContext(
                    {"accept_language_list": "fr-FR,fr"})
            _, report = open_page("french", french)
            self.assertEqual(report["language"], "fr-FR")
            header = [r[2] for r in server.requests
                      if r[0].startswith("/page?id=french")]
            self.assertEqual(len(header), 1)
            self.assertTrue(header[0].startswith("fr-FR,fr"), header[0])

            no_cookies = cef.RequestContext.CreateContext(
                    {"cookieable_schemes_exclude_defaults": True})
            _, report = open_page("no_cookies", no_cookies,
                                  cookie="blocked_cookie")
            self.assertEqual(report["cookies_after"], "")

            only_http = cef.RequestContext.CreateContext(
                    {"cookieable_schemes_exclude_defaults": True,
                     "cookieable_schemes_list": "http",
                     "persist_session_cookies": True})
            _, report = open_page("only_http", only_http,
                                  cookie="http_only_cookie")
            self.assertEqual(report["cookies_after"], "http_only_cookie=1")

            # cache_path: relative path, nonexistent child, and pathlib.Path
            old_cwd = os.getcwd()
            try:
                os.chdir(root_cache_path)
                rel_ctx = cef.RequestContext.CreateContext(
                        {"cache_path": "Default"})
            finally:
                os.chdir(old_cwd)
            self.assertTrue(same_path(rel_ctx.GetCachePath(), default_dir))
            self.assertTrue(rel_ctx.IsSharingWith(global_ctx))

            path_ctx = cef.RequestContext.CreateContext(
                    {"cache_path": pathlib.Path(root_cache_path) / "Default"})
            self.assertTrue(same_path(path_ctx.GetCachePath(), default_dir))
            self.assertTrue(path_ctx.IsSharingWith(global_ctx))
            subtest_message("RequestContextSettings ok")

            # on_initialized: keyword-only dispatch, TID_UI, retention while
            # pending and release after completion
            inmem_calls = []
            inmem_threads = []

            def on_inmem_ready(*, request_context):
                inmem_threads.append(cef.IsThread(cef.TID_UI))
                inmem_calls.append(request_context)

            inmem_ref = weakref.ref(on_inmem_ready)
            inmem_cb_ctx = cef.RequestContext.CreateContext(
                    on_initialized=on_inmem_ready)
            del on_inmem_ready
            # Strong reference kept while pending
            self.assertIsNotNone(inmem_ref())

            # on_initialized=None behaves the same as omitting it
            none_cb_ctx = cef.RequestContext.CreateContext(on_initialized=None)
            self.assertFalse(none_cb_ctx.IsGlobal())

            # Queue multiple contexts before pumping the loop (concurrent IDs)
            default_calls = []
            nested_calls = []
            nested_ctx_holder = []

            def on_default_ready(*, request_context):
                default_calls.append(request_context)
                nested_ctx_holder.append(cef.RequestContext.CreateContext(
                        on_initialized=lambda *, request_context:
                                nested_calls.append(request_context)))

            default_cb_ctx = cef.RequestContext.CreateContext(
                    {"cache_path": default_dir},
                    on_initialized=on_default_ready)
            del on_default_ready

            completed = run_message_loop_until(
                    lambda: bool(inmem_calls) and bool(default_calls)
                    and bool(nested_calls))
            self.assertTrue(completed, "Timed out waiting for init callbacks")
            self.assertIsNone(inmem_ref())
            self.assertEqual(inmem_threads, [True])
            self.assertEqual(len(inmem_calls), 1)
            self.assertTrue(inmem_calls[0].IsSame(inmem_cb_ctx))
            self.assertFalse(inmem_calls[0].IsGlobal())
            self.assertEqual(inmem_calls[0].GetCachePath(), "")

            self.assertEqual(len(default_calls), 1)
            self.assertTrue(default_calls[0].IsSame(default_cb_ctx))
            self.assertFalse(default_calls[0].IsGlobal())
            self.assertTrue(default_calls[0].IsSharingWith(global_ctx))

            self.assertEqual(len(nested_calls), 1)
            self.assertEqual(len(nested_ctx_holder), 1)
            self.assertTrue(nested_calls[0].IsSame(nested_ctx_holder[0]))
            self.assertFalse(nested_calls[0].IsGlobal())

            # on_initialized: new non-Default disk-backed profile directory.
            # CreateBrowserSync() must succeed on the first try inside the
            # callback with no retry/polling loop. Record state inside the
            # callback and assert outside so failures are not swallowed by
            # sys.excepthook.
            profile1_dir = os.path.join(root_cache_path, "Profile1")
            self.assertFalse(os.path.exists(profile1_dir))
            profile1_state = {
                "calls": 0,
                "context": None,
                "browser": None,
                "on_ui_thread": None,
                "error": None,
            }

            def on_profile1_ready(*, request_context):
                profile1_state["calls"] += 1
                profile1_state["context"] = request_context
                profile1_state["on_ui_thread"] = cef.IsThread(cef.TID_UI)
                try:
                    profile1_state["browser"] = create_page_browser(
                            "profile1", request_context,
                            cookie="profile1_cookie")
                except Exception:
                    profile1_state["error"] = traceback.format_exc()

            profile1_ctx = cef.RequestContext.CreateContext(
                    {"cache_path": profile1_dir},
                    on_initialized=on_profile1_ready)
            self.assertTrue(same_path(profile1_ctx.GetCachePath(),
                                      profile1_dir))
            # Check invalid settings with a valid callback before pumping the
            # loop so an erroneously queued callback would fire below.
            bad_settings_calls = []
            with self.assertRaises(ValueError):
                cef.RequestContext.CreateContext(
                        {"unknown": 1},
                        on_initialized=lambda *, request_context:
                                bad_settings_calls.append(request_context))
            completed = run_message_loop_until(
                    lambda: profile1_state["error"] is not None
                    or (profile1_state["calls"] >= 1
                        and (profile1_state["browser"] is None
                             or "profile1" in server.reports)))
            self.assertTrue(completed, "Timed out waiting for Profile1")
            self.assertIsNone(profile1_state["error"], profile1_state["error"])
            self.assertEqual(profile1_state["calls"], 1)
            self.assertTrue(profile1_state["on_ui_thread"])
            self.assertTrue(profile1_state["context"].IsSame(profile1_ctx))
            self.assertFalse(profile1_state["context"].IsGlobal())
            self.assertTrue(same_path(profile1_state["context"].GetCachePath(),
                                      profile1_dir))
            self.assertIsNotNone(profile1_state["browser"])
            self.assertTrue(
                    profile1_state["browser"].GetRequestContext().IsSame(
                            profile1_ctx))
            self.assertEqual(server.reports["profile1"]["cookies_after"],
                             "profile1_cookie=1")

            # on_initialized: exception is forwarded to sys.excepthook
            hook_calls = []
            old_excepthook = sys.excepthook

            def capture_excepthook(exc_type, exc_value, exc_tb):
                hook_calls.append((exc_type, str(exc_value)))

            def raise_in_callback(*, request_context):
                raise RuntimeError("init callback boom")

            try:
                sys.excepthook = capture_excepthook
                cef.RequestContext.CreateContext(
                        on_initialized=raise_in_callback)
                completed = run_message_loop_until(lambda: bool(hook_calls))
            finally:
                sys.excepthook = old_excepthook
            self.assertTrue(completed, "Timed out waiting for excepthook")
            self.assertEqual(hook_calls, [(RuntimeError, "init callback boom")])

            # After the Profile1 and excepthook loop work, verify no callback
            # fired twice and the rejected invalid-settings callback never ran.
            self.assertEqual(len(inmem_calls), 1)
            self.assertEqual(len(default_calls), 1)
            self.assertEqual(len(nested_calls), 1)
            self.assertEqual(profile1_state["calls"], 1)
            self.assertEqual(bad_settings_calls, [])
            subtest_message("on_initialized ok")

            # Invalid arguments
            for args, exception in [
                    ((1,), TypeError),
                    (([("cache_path", "")],), TypeError),
                    (({"unknown": 1},), ValueError),
                    (({"cache_path": 1},), TypeError),
                    (({"cache_path": b""},), TypeError),
                    (({"accept_language_list": None},), TypeError),
                    (({"cookieable_schemes_list": 1},), TypeError),
                    ((None, 123), TypeError)]:
                with self.assertRaises(exception, msg=repr(args)):
                    cef.RequestContext.CreateContext(*args)
            with self.assertRaises(TypeError):
                cef.RequestContext.CreateContext(on_initialized=123)
            with self.assertRaisesRegex(Exception, "cannot instantiate"):
                cef.RequestContext()
            for method in [incognito.IsSame, incognito.IsSharingWith]:
                with self.assertRaises(TypeError):
                    method(None)
                with self.assertRaises(TypeError):
                    method(1)
            with self.assertRaises(TypeError):
                cef.CreateBrowserSync(url=server.base_url, request_context=1)
            with self.assertRaises(TypeError):
                cef.WebRequest.Create(cef.Request.CreateRequest(),
                                      WebRequestClient(), request_context=1)
            subtest_message("invalid arguments ok")

        try:
            run_checks()
        finally:
            # Python RequestContext locals dropped when run_checks() returned.
            while browsers:
                browsers.pop().CloseBrowser(True)
            do_message_loop_work(25)

        # Queue a callback immediately before Shutdown() without pumping the
        # loop: it must be discarded without running and its reference cleared.
        shutdown_cb_calls = []

        def shutdown_cb(*, request_context):
            shutdown_cb_calls.append(request_context)

        shutdown_cb_ref = weakref.ref(shutdown_cb)
        cef.RequestContext.CreateContext(on_initialized=shutdown_cb)
        del shutdown_cb
        self.assertIsNotNone(shutdown_cb_ref())

        shutdown_cef()
        self.assertEqual(shutdown_cb_calls, [])
        self.assertIsNone(shutdown_cb_ref())

        # CreateContext() must reject calls after Shutdown()
        with self.assertRaisesRegex(Exception, "Shutdown"):
            cef.RequestContext.CreateContext(
                    on_initialized=lambda *, request_context: None)
        subtest_message("cef.Shutdown() ok")

        # Confirm global_cookie is in Default, profile1_cookie is in Profile1,
        # and none of the checked in-memory cookie names appear in discovered
        # Cookies DBs under root_cache_path.
        disk_cookies = read_profile_cookies(root_cache_path)
        self.assertEqual(disk_cookies.get("Default"), {"global_cookie"})
        self.assertEqual(disk_cookies.get("Profile1"), {"profile1_cookie"})
        in_memory = {"incognito_cookie", "web_request_cookie",
                     "blocked_cookie", "http_only_cookie"}
        for profile, names in disk_cookies.items():
            self.assertEqual(names & in_memory, set(),
                             "In-memory cookies found in " + profile)
        subtest_message("disk storage smoke check ok")

        show_test_summary(__file__)
        sys.stdout.flush()


class UniqueRequestContextTest_IsolatedTest(unittest.TestCase):
    def test_unique_request_context_per_browser(self):
        """One CEF Initialize/Shutdown lifecycle per process; _test_runner.py
        isolates each test class."""

        print("")
        print("unique_request_context_per_browser test")

        root_cache_path = ROOT_CACHE_PATH
        if not root_cache_path:
            root_cache_path = tempfile.mkdtemp()
            self.addCleanup(shutil.rmtree, root_cache_path, ignore_errors=True)

        settings = {
            "windowless_rendering_enabled": True,
            "root_cache_path": root_cache_path,
            "unique_request_context_per_browser": True,
        }
        switches = {
            "disable-gpu": "",
            "disable-gpu-compositing": "",
        }
        self.assertTrue(cef.Initialize(settings=settings, switches=switches))
        cef_active = True

        def shutdown_cef():
            nonlocal cef_active
            if cef_active:
                cef_active = False
                cef.Shutdown()
        self.addCleanup(shutdown_cef)

        def create_browser(context=None):
            window_info = cef.WindowInfo()
            window_info.SetAsOffscreen(0)
            browser = cef.CreateBrowserSync(window_info=window_info,
                                            url="about:blank",
                                            request_context=context)
            self.assertIsNotNone(browser)
            browser.SetClientHandler(RenderHandler())
            return browser

        def run_checks():
            b1 = create_browser()
            b2 = create_browser()
            b1_ctx = b1.GetRequestContext()
            b2_ctx = b2.GetRequestContext()
            self.assertFalse(b1_ctx.IsGlobal())
            self.assertFalse(b2_ctx.IsGlobal())
            self.assertTrue(b1_ctx.IsSharingWith(b2_ctx))

            explicit = cef.RequestContext.CreateContext()
            b3 = create_browser(explicit)
            b3_ctx = b3.GetRequestContext()
            self.assertTrue(b3_ctx.IsSame(explicit))
            self.assertFalse(b3_ctx.IsSame(b1_ctx))
            self.assertFalse(b3_ctx.IsSharingWith(b1_ctx))

            for browser in (b1, b2, b3):
                browser.CloseBrowser(True)

        run_checks()
        do_message_loop_work(25)
        shutdown_cef()
        subtest_message("unique_request_context_per_browser ok")

        show_test_summary(__file__)
        sys.stdout.flush()


def cookie_names(cookies):
    return {c.split("=")[0] for c in cookies.split("; ") if c}


def same_path(path1, path2):
    return (os.path.normcase(os.path.realpath(path1))
            == os.path.normcase(os.path.realpath(path2)))


def read_profile_cookies(root_cache_path):
    """Returns {profile_dir_name: set_of_cookie_names} from SQLite DBs."""
    result = {}
    for dirpath, _, filenames in os.walk(root_cache_path):
        if "Cookies" not in filenames:
            continue
        db_path = os.path.join(dirpath, "Cookies")
        rel = os.path.relpath(dirpath, root_cache_path)
        profile = rel.split(os.sep)[0]
        db_uri = pathlib.Path(db_path).as_uri() + "?mode=ro"
        conn = sqlite3.connect(db_uri, uri=True)
        try:
            rows = conn.execute("SELECT name FROM cookies").fetchall()
        finally:
            conn.close()
        result.setdefault(profile, set()).update(row[0] for row in rows)
    return result


class CookieVisitor(object):
    def __init__(self):
        self.names = set()
        self.done = False

    def Visit(self, cookie, count, total, delete_cookie_out):
        self.names.add(cookie.GetName())
        self.done = count + 1 >= total
        return True


class WebRequestClient(object):
    def __init__(self):
        self.completed = False

    def OnRequestComplete(self, **_):
        self.completed = True

    def OnUploadProgress(self, **_):
        pass

    def OnDownloadProgress(self, **_):
        pass

    def OnDownloadData(self, **_):
        pass


class RenderHandler(object):
    def GetViewRect(self, rect_out, **_):
        rect_out.extend([0, 0, 800, 600])
        return True

    def OnPaint(self, **_):
        pass


if __name__ == "__main__":
    _test_runner.main(os.path.basename(__file__))
