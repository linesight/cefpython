# Copyright (c) 2013 CEF Python, see the Authors file.
# All rights reserved. Licensed under BSD 3-clause license.
# Project website: https://github.com/cztomczak/cefpython

include "cefpython.pyx"
include "browser.pyx"

cdef JavascriptCallback CreateJavascriptCallback(int callbackId,
        CefRefPtr[CefBrowser] cefBrowser, py_string frameId,
        py_string functionName):
    Debug("Created javascript callback, callbackId=%s, functionName=%s" % \
            (callbackId, functionName))
    cdef JavascriptCallback jsCallback = JavascriptCallback()
    jsCallback.callbackId = callbackId
    cdef PyBrowser browser = GetPyBrowser(cefBrowser)
    jsCallback.frame = browser.GetFrameByIdentifier(frameId)
    jsCallback.functionName = functionName

    return jsCallback

# no_gc_clear: __dealloc__ needs self.frame also when a reference
# cycle is collected.
@cython.no_gc_clear
cdef class JavascriptCallback:
    """A javascript callback object may still live while browser/frame
    are destroyed. Always check frame/browser for None value."""
    cdef int callbackId
    cdef PyFrame frame
    cdef py_string functionName

    def __dealloc__(self):
        # The renderer keeps the javascript function until it gets
        # this release or the frame's V8 context is released.
        if g_shutdown_called or self.frame is None:
            return
        if not self.frame.cefFrame.get() \
                or not self.frame.cefFrame.get().IsValid():
            return
        PostReleaseJavascriptCallback(self.frame.cefFrame, self.callbackId)

    def __copy__(self):
        # A copy would release the javascript function when freed.
        return self

    def __deepcopy__(self, memo):
        return self

    def Call(self, *args):
        # Send process message "ExecuteJavascriptCallback".
        cdef CefRefPtr[CefBrowser] cefBrowser
        if self.frame:
            if self.frame.cefFrame.get():
                cefBrowser = self.frame.cefFrame.get().GetBrowser()
            if not cefBrowser.get():
                # The frame reference was released or has no browser anymore.
                # Sending the callback id to another renderer could run an
                # unrelated callback.
                Debug("JavascriptCallback.Call(): frame is no longer valid,"
                      " callbackId = %s" % self.callbackId)
                return
            # Send through the callback's own frame: callback ids are
            # unique only within its renderer process, and the release
            # from __dealloc__ takes the same route.
            self.frame.SendProcessMessage(
                    cef_types.PID_RENDERER,
                    self.frame.GetIdentifier(),
                    "ExecuteJavascriptCallback",
                    [self.callbackId] + list(args))
        else:
            # This code probably ain't needed
            raise Exception("JavascriptCallback.Call() FAILED: frame not found"
                            ", callbackId = %s" % self.callbackId)

    def GetFunctionName(self):
        return self.functionName

    def GetName(self):
        """@deprecated."""
        return self.GetFunctionName()

    def GetId(self):
        return self.callbackId

    def GetFrame(self):
        return self.frame
