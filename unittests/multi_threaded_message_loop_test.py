# Copyright (c) 2026 CEF Python, see the Authors file.
# All rights reserved. Licensed under BSD 3-clause license.
# Project website: https://github.com/cztomczak/cefpython

"""Test cef.Shutdown() with ApplicationSettings.multi_threaded_message_loop.

In this mode CEF's UI thread is not the main thread. Browsers are created,
closed and called back on the UI thread, while the main thread calls
cef.Shutdown(). CEF does not support the mode on Mac, the tests are skipped
there.

Each test runs in its own Python process (its class name contains
"IsolatedTest"), as CEF can be initialized once per process, and fails when
the process dies or hangs. Besides its own checks, every test checks after
cef.Shutdown() (ShutdownTestCase.shutdown()) that:
  - every browser it created got OnBeforeClose, with the callbacks of the
    application, and was freed,
  - no callback raised, unless the test expects it,
  - Chromium logged no failed CHECK, which it survives for now.

Embedded browsers use plain native windows, see _native_window.py.

Sections:
  1. The API in this mode.
  2. Browsers closed before or while cef.Shutdown() waits.
  3. Browsers still open, which cef.Shutdown() closes.
  4. Threads that call cef.Shutdown().
  5. Windows: the messages that cef.Shutdown() dispatches while it waits.
"""

import unittest
# noinspection PyUnresolvedReferences
import _test_runner
from _common import *

import _native_window as native
from _native_window import create_window

from cefpython3 import cefpython as cef

import os
import sys
import tempfile
import threading
import time

# Seconds to wait for something that happens on another thread.
TIMEOUT = 30

# cef.Shutdown() waits about 0.2 sec for open browsers to close, longer while
# they keep closing, before it closes them itself. Callbacks that take longer
# check that it waits for them.
SLOWER_THAN_SHUTDOWN_WAIT = 0.6

PAGE = "<!DOCTYPE html><html><body>multi_threaded_message_loop</body></html>"

# The CEF log of the test process. cefpython logs its errors there too.
CEF_LOG_FILE = os.path.join(ROOT_CACHE_PATH or tempfile.mkdtemp(),
                            "multi_threaded_message_loop_test.log")

SHUTDOWN_THREAD_ERROR = ("Shutdown() must be called on the thread that"
                         " called Initialize()")


def read_cef_log():
    try:
        with open(CEF_LOG_FILE, encoding="utf-8", errors="replace") as fp:
            return fp.read()
    except FileNotFoundError:
        return ""


def wait_pumping(window, event):
    """Wait for event while the main thread dispatches its messages, as a
    GUI application does."""
    deadline = time.monotonic() + TIMEOUT
    while not event.is_set() and time.monotonic() < deadline:
        window.pump()
        time.sleep(0.01)
    return event.is_set()


def call_shutdown_on(post):
    """Call cef.Shutdown() on the thread that post(func) runs func on.
    Returns True when it returned without raising."""
    returned = []
    done = threading.Event()

    def run():
        try:
            cef.Shutdown()
            returned.append(True)
        finally:
            done.set()

    post(run)
    return done.wait(TIMEOUT) and returned == [True]


def post_to_ui_thread(func):
    cef.PostTask(cef.TID_UI, func)


def start_thread(func):
    threading.Thread(target=func).start()


class UiBrowser(object):
    """A browser created and called back on the UI thread, whose events the
    main thread waits for."""

    def __init__(self, window_info=None, windowless=False, do_close_delay=0,
                 close_delay=0, close_raises=False):
        self.window_info = window_info
        self.windowless = windowless
        self.do_close_delay = do_close_delay
        self.close_delay = close_delay
        self.close_raises = close_raises
        self.browser = None
        self.identifier = None
        self.created = threading.Event()
        # OnBeforeClose was called / returned.
        self.closing = threading.Event()
        self.closed = threading.Event()

    def create(self):
        """Runs on the UI thread."""
        try:
            assert cef.IsThread(cef.TID_UI)
            window_info = self.window_info or cef.WindowInfo()
            if self.windowless:
                window_info.SetAsOffscreen(0)
            self.browser = cef.CreateBrowserSync(window_info=window_info,
                                                 url=cef.GetDataUrl(PAGE))
            self.browser.SetClientHandler(_ClientHandler(self))
            self.identifier = self.browser.GetIdentifier()
        finally:
            # Also on error, so that the test does not wait for the timeout.
            self.created.set()

    def close(self):
        """Close the browser and drop the reference to it. From another
        thread CEF posts the closing to the UI thread."""
        browser, self.browser = self.browser, None
        browser.CloseBrowser(True)

    def release(self):
        """Drop the reference to the browser, which stays open."""
        self.browser = None


class _ClientHandler(object):
    def __init__(self, ui_browser):
        self.ui_browser = ui_browser

    def DoClose(self, **_):
        time.sleep(self.ui_browser.do_close_delay)
        return False

    def OnBeforeClose(self, browser, **_):
        assert cef.IsThread(cef.TID_UI)
        self.ui_browser.closing.set()
        time.sleep(self.ui_browser.close_delay)
        if self.ui_browser.close_raises:
            raise RuntimeError("OnBeforeClose raises on purpose")
        # Raises when cef.Shutdown() freed the browser meanwhile.
        browser.GetIdentifier()
        self.ui_browser.closed.set()

    def GetViewRect(self, rect_out, **_):
        # Windowless browsers only.
        rect_out.extend([0, 0, native.WIDTH, native.HEIGHT])
        return True


class ShutdownTestCase(unittest.TestCase):
    """Base of the tests: call start_cef() first and shutdown() last."""

    def setUp(self):
        if MAC:
            self.skipTest("CEF does not support multi_threaded_message_loop"
                          " on Mac")

    def start_cef(self, multi_threaded=True, **settings):
        print("")
        print("CEF Python {ver}".format(ver=cef.__version__))
        print("Python {ver}".format(ver=sys.version[:6]))
        if os.path.exists(CEF_LOG_FILE):
            os.remove(CEF_LOG_FILE)
        settings.update({
            "multi_threaded_message_loop": multi_threaded,
            "log_severity": cef.LOGSEVERITY_ERROR,
            "log_file": CEF_LOG_FILE,
            "root_cache_path": ROOT_CACHE_PATH,
        })
        self.assertTrue(cef.Initialize(settings), "cef.Initialize() failed")
        self.multi_threaded = multi_threaded
        self.ui_browsers = []
        self.cef_running = True
        self.addCleanup(show_test_summary, __file__)
        # Callbacks pass their exceptions to sys.excepthook.
        self.callback_errors = []
        self.addCleanup(setattr, sys, "excepthook", sys.excepthook)
        sys.excepthook = lambda *args: self.callback_errors.append(args)
        # A failed test still shuts CEF down, so that the process exits.
        self.addCleanup(self._shutdown_after_failure)
        subtest_message("cef.Initialize() ok")
        if multi_threaded:
            # When this is false the test checks nothing.
            self.assertFalse(cef.IsThread(cef.TID_UI),
                             "The main thread must not be the UI thread")
            subtest_message("multi_threaded_message_loop is on ok")

    def queue_browser(self, parent=None, **options):
        """Create a browser on the UI thread, without waiting for it in
        multi-threaded mode. parent: a native window to embed it in.
        options: see UiBrowser."""
        ui_browser = UiBrowser(parent.window_info() if parent else None,
                               **options)
        self.ui_browsers.append(ui_browser)
        if self.multi_threaded:
            post_to_ui_thread(ui_browser.create)
        else:
            ui_browser.create()
        return ui_browser

    def create_browser(self, parent=None, **options):
        """Create a browser on the UI thread and wait for it."""
        ui_browser = self.queue_browser(parent, **options)
        # On Windows the UI thread sends messages to the parent while it
        # creates a browser in it, so this thread dispatches them.
        created = (wait_pumping(parent, ui_browser.created) if parent
                   else ui_browser.created.wait(TIMEOUT))
        self.assertTrue(created, "Timed out creating the browser")
        self.assertIsNotNone(ui_browser.browser, "Creating the browser failed")
        subtest_message("browser created ok")
        return ui_browser

    def shutdown(self, callback_errors=0):
        """Call cef.Shutdown() and check what every test expects."""
        self.cef_running = False
        cef.Shutdown()
        subtest_message("cef.Shutdown() ok")
        failed_checks = [line for line in read_cef_log().splitlines()
                         if "Check failed" in line]
        self.assertEqual(failed_checks, [], "Chromium logged a failed CHECK")
        self.assertEqual(len(self.callback_errors), callback_errors,
                         "Callback errors: {0}".format(self.callback_errors))
        for ui_browser in self.ui_browsers:
            self.assertTrue(ui_browser.created.is_set(),
                            "The creation of a browser did not run")
            self.assertTrue(ui_browser.closing.is_set(),
                            "OnBeforeClose did not reach the application")
            if not ui_browser.close_raises:
                self.assertTrue(ui_browser.closed.is_set(),
                                "OnBeforeClose did not finish")
            self.assertIsNone(cef.GetBrowserByIdentifier(
                    ui_browser.identifier), "The browser was not freed")
        subtest_message("{n} browser(s) closed and freed, no errors ok"
                        .format(n=len(self.ui_browsers)))

    def _shutdown_after_failure(self):
        if self.cef_running:
            self.cef_running = False
            cef.Shutdown()


# ---- 1. The API in this mode


class NoBrowser_IsolatedTest(ShutdownTestCase):
    def test_message_loop_raises_and_shutdown_repeats(self):
        """MessageLoop(), MessageLoopWork() and QuitMessageLoop() raise in
        this mode, and a repeated cef.Shutdown() returns at once."""
        self.start_cef()
        with self.assertRaises(Exception):
            cef.MessageLoop()
        with self.assertRaises(Exception):
            cef.MessageLoopWork()
        # On the main thread CEF would kill the process.
        with self.assertRaises(Exception):
            cef.QuitMessageLoop()
        subtest_message("cef.MessageLoop(), MessageLoopWork() and"
                        " QuitMessageLoop() raise ok")
        self.shutdown()
        cef.Shutdown()
        subtest_message("cef.Shutdown() called again ok")


class RepeatedInitialize_IsolatedTest(ShutdownTestCase):
    def test_repeated_initialize_keeps_the_mode(self):
        """CEF ignores the settings of a repeated Initialize(), so does
        cefpython."""
        self.start_cef()
        self.assertTrue(cef.Initialize({}), "Repeated Initialize() failed")
        with self.assertRaises(Exception):
            cef.MessageLoopWork()
        subtest_message("repeated cef.Initialize() keeps the mode ok")
        self.shutdown()


# ---- 2. Browsers closed before or while cef.Shutdown() waits


class ClosedBrowser_IsolatedTest(ShutdownTestCase):
    def test_shutdown_after_on_before_close(self):
        """As documented: close the browsers and wait for OnBeforeClose,
        then call cef.Shutdown()."""
        self.start_cef()
        ui_browser = self.create_browser()
        post_to_ui_thread(ui_browser.close)
        self.assertTrue(ui_browser.closed.wait(TIMEOUT),
                        "Timed out waiting for OnBeforeClose")
        subtest_message("OnBeforeClose() ok")
        self.shutdown()


class ClosedEmbeddedBrowser_IsolatedTest(ShutdownTestCase):
    def test_shutdown_after_embedded_browser_closed(self):
        """As documented, with a browser embedded in a window: close the
        browser, dispatch messages until OnBeforeClose, then destroy the
        window. On Linux the window must stay until OnBeforeClose."""
        parent = create_window(self)
        self.start_cef()
        ui_browser = self.create_browser(parent)
        ui_browser.close()
        self.assertTrue(wait_pumping(parent, ui_browser.closed),
                        "Timed out waiting for OnBeforeClose")
        subtest_message("OnBeforeClose() ok")
        parent.destroy()
        self.shutdown()


class ClosingBrowser_IsolatedTest(ShutdownTestCase):
    def test_waits_for_on_before_close_that_starts_late(self):
        """The browser closes while cef.Shutdown() waits, and its
        OnBeforeClose outlasts the wait."""
        self.start_cef()
        ui_browser = self.create_browser(close_delay=SLOWER_THAN_SHUTDOWN_WAIT)
        cef.PostDelayedTask(cef.TID_UI, 100, ui_browser.close)
        self.shutdown()


class ManyClosingBrowsers_IsolatedTest(ShutdownTestCase):
    def test_waits_while_browsers_keep_closing(self):
        """The OnBeforeClose callbacks run one after another on the UI
        thread, and take longer in total than cef.Shutdown() waits for
        one browser."""
        self.start_cef()
        ui_browsers = [
                self.create_browser(close_delay=SLOWER_THAN_SHUTDOWN_WAIT)
                for _ in range(2)]
        for ui_browser in ui_browsers:
            ui_browser.close()
        self.shutdown()


class FailingOnBeforeClose_IsolatedTest(ShutdownTestCase):
    def test_frees_browser_after_on_before_close_raised(self):
        """OnBeforeClose raises, so cefpython does not free the browser
        then. cef.Shutdown() must free it, and report the error once."""
        self.start_cef()
        ui_browser = self.create_browser(close_raises=True)
        ui_browser.close()
        self.shutdown(callback_errors=1)


# ---- 3. Browsers still open, which cef.Shutdown() closes


class OpenBrowser_IsolatedTest(ShutdownTestCase):
    def test_closes_browser_and_waits_for_slow_callbacks(self):
        """DoClose and OnBeforeClose each outlast the wait of
        cef.Shutdown() before it closes the browser."""
        self.start_cef()
        ui_browser = self.create_browser(
                do_close_delay=SLOWER_THAN_SHUTDOWN_WAIT,
                close_delay=SLOWER_THAN_SHUTDOWN_WAIT)
        ui_browser.release()
        self.shutdown()


class OpenWindowlessBrowser_IsolatedTest(ShutdownTestCase):
    def test_closes_windowless_browser(self):
        """A windowless browser has no window of its own."""
        self.start_cef(windowless_rendering_enabled=True)
        ui_browser = self.create_browser(windowless=True)
        ui_browser.release()
        self.shutdown()


class OpenEmbeddedBrowser_IsolatedTest(ShutdownTestCase):
    def test_closes_embedded_browser(self):
        """A browser embedded in a window that destroys itself on the close
        request of CEF, as in examples/pywin32.py."""
        parent = create_window(self, destroy_on_close=True)
        self.start_cef()
        ui_browser = self.create_browser(parent)
        ui_browser.release()
        self.shutdown()


class OpenEmbeddedBrowserIgnoringClose_IsolatedTest(ShutdownTestCase):
    def test_closes_embedded_browser_of_window_ignoring_close(self):
        """A browser embedded in a window that ignores the close request
        of CEF, as Tk does outside of its event loop. On Windows
        cef.Shutdown() destroys the window of the browser then, so that it
        closes before CefShutdown()."""
        parent = create_window(self, destroy_on_close=False)
        self.start_cef()
        ui_browser = self.create_browser(parent)
        ui_browser.release()
        self.shutdown()


class QueuedBrowser_IsolatedTest(ShutdownTestCase):
    def test_runs_queued_creation_first(self):
        """cef.Shutdown() right after posting the creation of a browser:
        the task runs before CefShutdown(), which can crash otherwise, and
        cef.Shutdown() closes the new browser."""
        self.start_cef()
        self.queue_browser()
        self.shutdown()


class QueuedEmbeddedBrowser_IsolatedTest(ShutdownTestCase):
    def test_runs_queued_creation_of_embedded_browser_first(self):
        """The same, with a browser embedded in a window of the main thread
        that ignores the close request of CEF. On Windows the UI thread
        sends messages to the window while it creates the browser, so
        cef.Shutdown() must dispatch them, or both threads wait for each
        other."""
        parent = create_window(self, destroy_on_close=False)
        self.start_cef()
        self.queue_browser(parent)
        self.shutdown()


# ---- 4. Threads that call cef.Shutdown()


class ShutdownOnOtherThreads_IsolatedTest(ShutdownTestCase):
    def test_rejects_ui_thread_and_other_threads(self):
        """cef.Shutdown() on the UI thread or on another thread logs an
        error and returns. CEF and the browser keep running."""
        self.start_cef()
        ui_browser = self.create_browser()
        for post, thread in [(post_to_ui_thread, "the UI thread"),
                             (start_thread, "another thread")]:
            errors_before = read_cef_log().count(SHUTDOWN_THREAD_ERROR)
            self.assertTrue(call_shutdown_on(post),
                            "cef.Shutdown() did not return")
            self.assertEqual(read_cef_log().count(SHUTDOWN_THREAD_ERROR),
                             errors_before + 1, "The error was not logged")
            self.assertFalse(ui_browser.closing.is_set(),
                             "cef.Shutdown() closed the browser")
            subtest_message("cef.Shutdown() on {0} rejected ok"
                            .format(thread))
        post_to_ui_thread(ui_browser.close)
        self.assertTrue(ui_browser.closed.wait(TIMEOUT),
                        "Timed out waiting for OnBeforeClose")
        self.shutdown()


class ShutdownOnOtherThreadSingleThreaded_IsolatedTest(ShutdownTestCase):
    def test_rejects_other_thread_without_multi_threaded_mode(self):
        """Without multi_threaded_message_loop too, cef.Shutdown() on
        another thread must not close or free the browsers, as CEF keeps
        running."""
        self.start_cef(multi_threaded=False)
        ui_browser = self.create_browser()
        self.assertTrue(call_shutdown_on(start_thread),
                        "cef.Shutdown() did not return")
        self.assertEqual(read_cef_log().count(SHUTDOWN_THREAD_ERROR), 1,
                         "The error was not logged")
        self.assertIsNotNone(cef.GetBrowserByIdentifier(
                ui_browser.identifier), "cef.Shutdown() freed the browser")
        self.assertFalse(ui_browser.closing.is_set(),
                         "cef.Shutdown() closed the browser")
        subtest_message("cef.Shutdown() on another thread rejected ok")
        ui_browser.close()
        self.assertTrue(run_message_loop_until(ui_browser.closed.is_set,
                                               TIMEOUT),
                        "Timed out waiting for OnBeforeClose")
        self.shutdown()


# ---- 5. Windows: the messages that cef.Shutdown() dispatches while it waits


@unittest.skipUnless(WINDOWS, "Windows only")
class KeepsThreadMessages_IsolatedTest(ShutdownTestCase):
    def test_keeps_thread_messages_and_wm_quit(self):
        """cef.Shutdown() dispatches the window messages of the main
        thread, and keeps the messages for the thread itself and WM_QUIT,
        in order."""
        self.start_cef()
        # An open browser, so that cef.Shutdown() waits for the UI thread,
        # and dispatches messages, several times.
        self.create_browser().release()
        native.ensure_message_queue()
        native.post_thread_message(native.WM_APP + 1, 11, 22)
        native.post_quit_message(7)
        native.post_thread_message(native.WM_APP + 2, 33, 44)
        self.shutdown()
        kept = [message for message in native.take_messages()
                if message[0] in (native.WM_APP + 1, native.WM_APP + 2,
                                  native.WM_QUIT)]
        self.assertEqual(kept, [(native.WM_APP + 1, 11, 22),
                                (native.WM_APP + 2, 33, 44),
                                (native.WM_QUIT, 7, 0)])
        subtest_message("thread messages and WM_QUIT kept in order ok")


@unittest.skipUnless(WINDOWS, "Windows only")
class ShutdownFromWindowProcedure_IsolatedTest(ShutdownTestCase):
    def test_nested_shutdown_returns_at_once(self):
        """CEF posts WM_CLOSE to the window of a browser that is still
        open, and its window procedure runs while cef.Shutdown() waits. It
        calls cef.Shutdown() again, which must return at once, and then
        destroys the window, as in examples/pywin32.py."""
        in_shutdown = []
        nested_calls = []

        def on_close():
            nested_calls.append(bool(in_shutdown))
            cef.Shutdown()
            nested_calls.append("returned")

        parent = create_window(self, on_close=on_close)
        self.start_cef()
        self.create_browser(parent).release()
        in_shutdown.append(True)
        self.shutdown()
        self.assertEqual(nested_calls[:2], [True, "returned"],
                         "WM_CLOSE did not call cef.Shutdown() during it")
        self.assertTrue(parent.destroyed, "The window was not destroyed")
        subtest_message("nested cef.Shutdown() returned, window destroyed ok")


@unittest.skipUnless(WINDOWS, "Windows only")
class SentMessages_IsolatedTest(ShutdownTestCase):
    def test_dispatches_sent_messages_without_delay(self):
        """A message sent to a window of the main thread waits until the
        main thread retrieves messages. cef.Shutdown() must wake up for
        it: polling with a timer of 15.6 ms takes about 0.8 sec for these
        messages."""
        window = create_window(self, visible=False)
        self.start_cef()
        count = 50
        took = []

        def send_messages():
            start = time.perf_counter()
            for _ in range(count):
                native.send_message(window.handle, native.WM_USER)
            took.append(time.perf_counter() - start)

        post_to_ui_thread(send_messages)
        self.shutdown()
        self.assertEqual(window.user_messages, count)
        self.assertLess(took[0], 0.4, "{count} messages took {ms:.0f} ms"
                        .format(count=count, ms=took[0] * 1000))
        subtest_message("{count} sent messages took {ms:.1f} ms ok"
                        .format(count=count, ms=took[0] * 1000))


if __name__ == "__main__":
    _test_runner.main(os.path.basename(__file__))
