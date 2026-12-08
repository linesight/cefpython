# Copyright (c) 2026 CEF Python, see the Authors file.
# All rights reserved. Licensed under BSD 3-clause license.
# Project website: https://github.com/cztomczak/cefpython

"""Native top-level windows to embed browsers in, for tests.

Made with pywin32 on Windows and python-xlib on Linux (pip install pywin32
or python-xlib), instead of a GUI toolkit. Toolkits differ between CI images
and desktops (Tk fails to start on a rootless Xwayland display, for
example), and they hide what a window does with the close request that CEF
sends to it, which create_window() makes explicit.
"""

import platform

from cefpython3 import cefpython as cef

WINDOWS = platform.system() == "Windows"
LINUX = platform.system() == "Linux"

_missing = ""
if WINDOWS:
    try:
        import win32api
        import win32con
        import win32gui
    except ImportError as exc:
        _missing = "pywin32 ({exc}), pip install pywin32".format(exc=exc)
elif LINUX:
    try:
        from Xlib import X
        from Xlib import display as xdisplay
    except ImportError as exc:
        _missing = "python-xlib ({exc}), pip install python-xlib".format(
                exc=exc)

WIDTH = 400
HEIGHT = 300
TITLE = "cefpython test window"

WM_QUIT = 0x0012
WM_USER = 0x0400
WM_APP = 0x8000


def _require(windows_only=False):
    if windows_only and not WINDOWS:
        raise RuntimeError("This is available on Windows only")
    if _missing:
        raise RuntimeError("This test needs " + _missing)


def create_window(test_case, destroy_on_close=True, on_close=None,
                  visible=True):
    """Create a top-level window of the calling thread, destroyed at the
    cleanup of test_case.

    On Windows CEF closes a browser embedded in the window by posting
    WM_CLOSE to it. on_close() is called then, and with destroy_on_close
    DefWindowProc() destroys the window, as in examples/pywin32.py. Without
    it the window ignores WM_CLOSE, as Tk does outside of its own event
    loop. On Linux CEF closes the window of the browser itself and sends
    nothing to this window, so both options have no effect.
    """
    _require()
    if WINDOWS:
        window = _Win32Window(destroy_on_close, on_close, visible)
    elif LINUX:
        window = _X11Window(visible)
    else:
        raise NotImplementedError("No native test window on this platform")
    test_case.addCleanup(window.destroy)
    return window


class _Window(object):
    handle = 0
    # Windows only: the number of WM_CLOSE messages received.
    close_requests = 0
    # Windows: WM_DESTROY was received. Linux: destroy() was called.
    destroyed = False

    def window_info(self):
        """WindowInfo for a browser embedded in the whole window."""
        window_info = cef.WindowInfo()
        window_info.SetAsChild(self.handle, [0, 0, WIDTH, HEIGHT])
        return window_info

    def pump(self):
        """Dispatch the pending messages of the calling thread."""
        raise NotImplementedError

    def destroy(self):
        raise NotImplementedError


# ---- Windows


class _Win32Window(_Window):

    def __init__(self, destroy_on_close, on_close, visible):
        self.destroy_on_close = destroy_on_close
        self.on_close = on_close
        self.close_requests = 0
        self.destroyed = False
        # WM_USER messages are counted here, not passed to DefWindowProc().
        self.user_messages = 0
        window_class = win32gui.WNDCLASS()
        window_class.hInstance = win32api.GetModuleHandle(None)
        window_class.lpszClassName = "cefpython_test_window_{id}".format(
                id=id(self))
        # Messages without a handler go to DefWindowProc().
        window_class.lpfnWndProc = {
            win32con.WM_CLOSE: self._on_close,
            win32con.WM_DESTROY: self._on_destroy,
            WM_USER: self._on_user,
        }
        win32gui.RegisterClass(window_class)
        self.handle = win32gui.CreateWindow(
                window_class.lpszClassName, TITLE,
                win32con.WS_OVERLAPPEDWINDOW | win32con.WS_CLIPCHILDREN,
                0, 0, WIDTH, HEIGHT, 0, 0, window_class.hInstance, None)
        if visible:
            win32gui.ShowWindow(self.handle, win32con.SW_SHOWNOACTIVATE)

    def _on_close(self, hwnd, message, wparam, lparam):
        self.close_requests += 1
        if self.on_close:
            self.on_close()
        if not self.destroy_on_close:
            return 0
        return win32gui.DefWindowProc(hwnd, message, wparam, lparam)

    def _on_destroy(self, hwnd, message, wparam, lparam):
        self.destroyed = True
        return 0

    def _on_user(self, hwnd, message, wparam, lparam):
        self.user_messages += 1
        return 0

    def pump(self):
        win32gui.PumpWaitingMessages()

    def destroy(self):
        if win32gui.IsWindow(self.handle):
            win32gui.DestroyWindow(self.handle)


def ensure_message_queue():
    """Windows: create the message queue of the calling thread, so that
    messages can be posted to it."""
    _require(windows_only=True)
    win32gui.PeekMessage(None, 0, 0, win32con.PM_NOREMOVE)


def post_thread_message(message, wparam=0, lparam=0):
    """Windows: post a message to the calling thread itself (no window)."""
    _require(windows_only=True)
    win32api.PostThreadMessage(win32api.GetCurrentThreadId(), message,
                               wparam, lparam)


def post_quit_message(exit_code):
    """Windows: PostQuitMessage()."""
    _require(windows_only=True)
    win32gui.PostQuitMessage(exit_code)


def take_messages():
    """Windows: remove the messages of the calling thread from its queue
    without dispatching them. Returns [(message, wparam, lparam), ...]."""
    _require(windows_only=True)
    messages = []
    while True:
        found, msg = win32gui.PeekMessage(None, 0, 0, win32con.PM_REMOVE)
        if not found:
            return messages
        messages.append((msg[1], msg[2], msg[3]))


def send_message(handle, message):
    """Windows: SendMessage(). From another thread it waits until the
    thread of the window retrieves messages."""
    _require(windows_only=True)
    return win32gui.SendMessage(handle, message, 0, 0)


# ---- Linux


class _X11Window(_Window):

    def __init__(self, visible):
        self.close_requests = 0
        self.destroyed = False
        # A connection of its own, used on this thread only. CEF uses
        # connections of its own.
        self._display = xdisplay.Display()
        screen = self._display.screen()
        self._window = screen.root.create_window(
                0, 0, WIDTH, HEIGHT, 0, screen.root_depth, X.InputOutput,
                X.CopyFromParent, background_pixel=screen.white_pixel)
        self._window.set_wm_name(TITLE)
        self.handle = self._window.id
        if visible:
            self._window.map()
        # The window must exist on the X server before CEF uses it.
        self._display.sync()

    def pump(self):
        # The window selects no events, this only drains the connection.
        while self._display.pending_events():
            self._display.next_event()

    def destroy(self):
        if not self.destroyed:
            self.destroyed = True
            self._window.destroy()
            self._display.sync()
            self._display.close()
