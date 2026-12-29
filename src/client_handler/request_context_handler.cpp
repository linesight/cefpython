// Copyright (c) 2026 CEF Python, see the Authors file.
// All rights reserved. Licensed under BSD 3-clause license.
// Project website: https://github.com/cztomczak/cefpython

#include "request_context_handler.h"

void RequestContextHandler::OnRequestContextInitialized(
        CefRefPtr<CefRequestContext> request_context)
{
    REQUIRE_UI_THREAD();
    if (initCallbackId_) {
        RequestContextHandler_OnRequestContextInitialized(
                initCallbackId_, request_context);
    }
}
