# Copyright (c) 2026 CEF Python, see the Authors file.
# All rights reserved. Licensed under BSD 3-clause license.
# Project website: https://github.com/cztomczak/cefpython

"""Check content-driven auto-resize in a dedicated browser (Issue #742)."""

import os
import unittest

import _test_runner
from _common import (LINUX, ROOT_CACHE_PATH, do_message_loop_work,
                     run_message_loop_until, show_test_summary,
                     subtest_message)
from cefpython3 import cefpython as cef


PAGE = """<!DOCTYPE html>
<html><head><style>
html, body { margin: 0; padding: 0; overflow: hidden; }
#content { width: 50px; height: 18px; background: red; }
</style></head><body><div id="content"></div></body></html>"""


class AutoResizeHandler:
    def __init__(self):
        self.sizes = []

    def OnAutoResize(self, browser, new_size, **_):
        self.sizes.append(tuple(new_size))
        return True

    def _saw_size(self, width, height):
        # Converting the rendered size to view coordinates can round by 1 DIP.
        return any(abs(w - width) <= 1 and abs(h - height) <= 1
                   for w, h in self.sizes)


class AutoResizeTest_IsolatedTest(unittest.TestCase):
    @unittest.skipIf(LINUX, "CEF issue #4038")
    def test_content_resize(self):
        self.assertTrue(cef.Initialize({
            "log_severity": cef.LOGSEVERITY_WARNING,
            "log_file": "",
            "root_cache_path": ROOT_CACHE_PATH,
        }))
        self.addCleanup(cef.Shutdown)

        browser = cef.CreateBrowserSync(url=cef.GetDataUrl(PAGE))
        self.assertIsNotNone(browser)
        self.addCleanup(do_message_loop_work, 25)
        self.addCleanup(browser.CloseBrowser, True)

        handler = AutoResizeHandler()
        browser.SetClientHandler(handler)
        browser.SetAutoResizeEnabled(True, [10, 10], [500, 500])
        self._wait_for_size(handler, 50, 18)
        subtest_message("OnAutoResize reported the initial content size")

        # Let Chromium submit the first layout before changing the content,
        # as in CEF's DisplayTest.AutoResize.
        handler.sizes.clear()
        browser.ExecuteJavascript(
            "requestAnimationFrame(() => requestAnimationFrame(() => {"
            "  document.getElementById('content').style.height = '37px';"
            "}));")
        self._wait_for_size(handler, 50, 37)
        subtest_message("OnAutoResize reported the changed content size")
        show_test_summary(__file__)

    def _wait_for_size(self, handler, width, height):
        completed = run_message_loop_until(
            lambda: handler._saw_size(width, height))
        self.assertTrue(completed,
                        f"Expected OnAutoResize near {(width, height)}, "
                        f"received {handler.sizes}")


if __name__ == "__main__":
    _test_runner.main(os.path.basename(__file__))
