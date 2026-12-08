// Copyright (c) 2014 CEF Python, see the Authors file.
// All rights reserved. Licensed under BSD 3-clause license.
// Project website: https://github.com/cztomczak/cefpython

#include "task.h"
#include "include/wrapper/cef_closure_task.h"
#include "include/base/cef_bind.h"
#include "include/base/cef_callback.h"
#include "include/cef_waitable_event.h"

#if defined(OS_WIN)
#include <windows.h>
#include <vector>
#endif

void PostTaskWrapper(int threadId, int64_t taskId) {
    CefPostTask(
            static_cast<CefThreadId>(threadId),
            CefCreateClosureTask(base::BindOnce(
                    &PyTaskRunnable,
                    taskId
            ))
    );
}

void PostDelayedTaskWrapper(int threadId, int64_t delay_ms, int64_t taskId) {
    CefPostDelayedTask(
            static_cast<CefThreadId>(threadId),
            CefCreateClosureTask(base::BindOnce(
                    &PyTaskRunnable,
                    taskId
            )),
            delay_ms
    );
}

#if defined(OS_WIN)
// WM_QUIT and the messages posted to the thread itself (they have no window)
// are not for the window procedures, so they are kept and posted again after
// the wait, to not lose them. PeekMessage() returns WM_QUIT whatever its
// filter is, so it cannot be left in the queue.
struct KeptMessages {
    std::vector<MSG> thread_messages;
    bool quit = false;
    WPARAM quit_code = 0;
};

// Dispatches the window messages of this thread, in the order they were
// posted. A limited batch, so that the caller checks its flag even when a
// window procedure keeps posting messages.
static void PumpMessages(KeptMessages* kept) {
    MSG msg;
    for (int i = 0; i < 100 && PeekMessage(&msg, NULL, 0, 0, PM_REMOVE); i++) {
        if (msg.message == WM_QUIT) {
            // Pumping goes on, WM_QUIT is ahead of the paint and timer
            // messages in the queue and the teardown of windows needs them.
            kept->quit = true;
            kept->quit_code = msg.wParam;
            continue;
        }
        if (msg.hwnd == NULL && msg.message != WM_TIMER) {
            kept->thread_messages.push_back(msg);
            continue;
        }
        TranslateMessage(&msg);
        DispatchMessage(&msg);
    }
}
#endif

void WaitForUIThread() {
    // Returns after the tasks posted to the UI thread so far have run.
#if defined(OS_WIN)
    // A Win32 event, so that the wait below also wakes up for messages.
    HANDLE event = CreateEvent(NULL, TRUE, FALSE, NULL);
    if (!event) {
        return;
    }
    if (!CefPostTask(TID_UI, base::BindOnce(
            [](HANDLE event) { SetEvent(event); }, event))) {
        CloseHandle(event);
        return;
    }
    // The UI thread sends and posts messages to the windows of this thread
    // (parent of an embedded browser), so keep dispatching them here. A
    // message sent from another thread is only delivered while this thread
    // retrieves messages, so wait for the event and for messages at once,
    // instead of polling.
    KeptMessages kept;
    for (;;) {
        PumpMessages(&kept);
        // With MWMO_INPUTAVAILABLE it does not block while messages that
        // PumpMessages() left in the queue are waiting. The event comes
        // first, so the wait ends even when messages keep arriving.
        DWORD result = MsgWaitForMultipleObjectsEx(
                1, &event, INFINITE, QS_ALLINPUT, MWMO_INPUTAVAILABLE);
        if (result == WAIT_OBJECT_0) {
            break;
        }
        if (result != WAIT_OBJECT_0 + 1) {
            // The wait failed, poll instead. The task sets the event later,
            // so it must not be closed before.
            while (WaitForSingleObject(event, 1) == WAIT_TIMEOUT) {
                PumpMessages(&kept);
            }
            break;
        }
    }
    CloseHandle(event);
    for (const MSG& msg : kept.thread_messages) {
        PostThreadMessage(GetCurrentThreadId(), msg.message, msg.wParam,
                          msg.lParam);
    }
    if (kept.quit) {
        PostQuitMessage(static_cast<int>(kept.quit_code));
    }
#else
    CefRefPtr<CefWaitableEvent> event =
            CefWaitableEvent::CreateWaitableEvent(true, false);
    if (!CefPostTask(TID_UI, base::BindOnce(
            [](CefRefPtr<CefWaitableEvent> event) { event->Signal(); },
            event))) {
        return;
    }
    event->Wait();
#endif
}

CefRefPtr<CefTask> CreateTask_SetCookie(
        CefCookieManager* obj,
        const CefString& url,
        const CefCookie& cookie,
        CefRefPtr<CefSetCookieCallback> callback)
{
    return CefCreateClosureTask(base::BindOnce(
            base::IgnoreResult(&CefCookieManager::SetCookie), obj,
            url,
            cookie,
            callback
    ));
}

CefRefPtr<CefTask> CreateTask_DeleteCookies(
        CefCookieManager* obj,
        const CefString& url,
        const CefString& cookie_name,
        CefRefPtr<CefDeleteCookiesCallback> callback)
{
    return CefCreateClosureTask(base::BindOnce(
            base::IgnoreResult(&CefCookieManager::DeleteCookies), obj,
            url,
            cookie_name,
            callback
    ));
}
