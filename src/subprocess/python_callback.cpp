// Copyright (c) 2026 CEF Python, see the Authors file.
// All rights reserved. Licensed under BSD 3-clause license.
// Project website: https://github.com/cztomczak/cefpython

// A releasable python callback is dispatcher.bind(null, callbackId),
// registered in a FinalizationRegistry whose cleanup callback tells the
// browser to drop the python callback. There is one dispatcher per V8
// context. CefV8Value::CreateFunction() per callback would not work:
// V8 never frees the first ~1000 functions created from templates in a
// renderer process until their context is released.

#include "python_callback.h"
#include <map>
#include <memory>
#include <set>
#include <string>
#include "cefpython_app.h"
#include "v8function_handler.h"
#include "v8utils.h"
#include "include/base/cef_logging.h"

namespace {

// Ids of the python callbacks created in one context and not released
// yet. The dispatcher and the release function act only on these: page
// code can reach the dispatcher, e.g. with `new` on a bound callback and
// .constructor, and must not call other contexts' callbacks with it.
typedef std::shared_ptr<std::set<int>> CallbackIds;

// Messages for the callbacks of one context go through that context's
// frame, so that the browser gets a call before a later release.
class PythonCallbackHandler : public CefV8Handler {
public:
    PythonCallbackHandler(CefRefPtr<CefFrame> frame, CallbackIds ids,
                          bool release)
            : frame_(frame), ids_(ids), release_(release) {
    }
    bool Execute(const CefString& name,
                 CefRefPtr<CefV8Value> object,
                 const CefV8ValueList& arguments,
                 CefRefPtr<CefV8Value>& retval,
                 CefString& exception) override {
        retval = CefV8Value::CreateNull();
        if (arguments.empty() || !arguments[0]->IsInt()
                || !frame_->IsValid()) {
            return true;
        }
        int callbackId = arguments[0]->GetIntValue();
        if (ids_->find(callbackId) == ids_->end()) {
            return true;
        }
        CefRefPtr<CefProcessMessage> message;
        if (release_) {
            ids_->erase(callbackId);
            message = CefProcessMessage::Create("ReleasePythonCallback");
            message->GetArgumentList()->SetInt(0, callbackId);
        } else {
            CefV8ValueList functionArguments(arguments.begin() + 1,
                                             arguments.end());
            message = CefProcessMessage::Create("ExecutePythonCallback");
            CefRefPtr<CefListValue> messageArguments =
                    message->GetArgumentList();
            messageArguments->SetInt(0, callbackId);
            messageArguments->SetList(1,
                    V8ValueListToCefListValue(functionArguments));
        }
        frame_->SendProcessMessage(PID_BROWSER, message);
        return true;
    }
private:
    CefRefPtr<CefFrame> frame_;
    CallbackIds ids_;
    bool release_;
    IMPLEMENT_REFCOUNTING(PythonCallbackHandler);
};

// Set up when the context is created, before page scripts run. A page
// could otherwise replace the builtins, or catch the release function
// with a setter on Array.prototype while the registry is created.
struct ContextState {
    CefRefPtr<CefV8Context> context;
    CefRefPtr<CefV8Value> dispatcher;
    CefRefPtr<CefV8Value> registry;      // a FinalizationRegistry
    CefRefPtr<CefV8Value> registerFunc;  // FinalizationRegistry.prototype.register
    CefRefPtr<CefV8Value> bind;          // Function.prototype.bind
    CallbackIds ids;
};

// Key: frame identifier.
std::map<std::string, ContextState> g_contexts;

CefRefPtr<CefV8Value> GetFunction(CefRefPtr<CefV8Value> object,
                                  const char* name) {
    if (!object.get() || !object->IsObject()) {
        return nullptr;
    }
    CefRefPtr<CefV8Value> value = object->GetValue(name);
    if (!value.get() || !value->IsFunction()) {
        return nullptr;
    }
    return value;
}

CefRefPtr<CefV8Value> CreateUnreleasedFunction(int callbackId) {
    // You must provide a function name to CefV8Value::CreateFunction(),
    // otherwise it fails.
    return CefV8Value::CreateFunction(
            "python_callback_" + std::to_string(callbackId),
            new V8FunctionHandler(nullptr, callbackId));
}

bool CreateContextState(CefRefPtr<CefFrame> frame,
                        CefRefPtr<CefV8Context> context,
                        ContextState& state) {
    CefRefPtr<CefV8Value> global = context->GetGlobal();
    CefRefPtr<CefV8Value> construct = GetFunction(global->GetValue("Reflect"),
                                                  "construct");
    CefRefPtr<CefV8Value> registryClass = GetFunction(global,
                                                      "FinalizationRegistry");
    CefRefPtr<CefV8Value> functionClass = GetFunction(global, "Function");
    if (!construct.get() || !registryClass.get() || !functionClass.get()) {
        return false;
    }
    state.registerFunc = GetFunction(registryClass->GetValue("prototype"),
                                     "register");
    state.bind = GetFunction(functionClass->GetValue("prototype"), "bind");
    if (!state.registerFunc.get() || !state.bind.get()) {
        return false;
    }
    state.ids = std::make_shared<std::set<int>>();
    state.dispatcher = CefV8Value::CreateFunction(
            "python_callback",
            new PythonCallbackHandler(frame, state.ids, false));
    CefRefPtr<CefV8Value> release = CefV8Value::CreateFunction(
            "python_callback_release",
            new PythonCallbackHandler(frame, state.ids, true));
    CefRefPtr<CefV8Value> registryArguments = CefV8Value::CreateArray(1);
    if (!registryArguments->SetValue(0, release)) {
        return false;
    }
    CefV8ValueList constructArguments;
    constructArguments.push_back(registryClass);
    constructArguments.push_back(registryArguments);
    state.registry = construct->ExecuteFunction(nullptr, constructArguments);
    if (!state.registry.get() || !state.registry->IsObject()) {
        return false;
    }
    state.context = context;
    return true;
}

}  // namespace

void PythonCallbacksContextCreated(CefRefPtr<CefFrame> frame,
                                   CefRefPtr<CefV8Context> context) {
    std::string key = frame->GetIdentifier().ToString();
    g_contexts.erase(key);
    if (!context->Enter()) {
        return;
    }
    ContextState state;
    bool created = CreateContextState(frame, context, state);
    context->Exit();
    if (!created) {
        LOG(ERROR) << "[renderer] PythonCallbacksContextCreated():"
                      " setup failed, python callbacks in this context"
                      " are released only with the context";
        return;
    }
    g_contexts[key] = state;
}

void PythonCallbacksContextReleased(CefRefPtr<CefFrame> frame,
                                    CefRefPtr<CefV8Context> context) {
    auto it = g_contexts.find(frame->GetIdentifier().ToString());
    if (it != g_contexts.end() && it->second.context->IsSame(context)) {
        g_contexts.erase(it);
    }
}

CefRefPtr<CefV8Value> CreatePythonCallbackFunction(int callbackId,
                                                   bool releasable) {
    if (!releasable || !CefV8Context::InContext()) {
        return CreateUnreleasedFunction(callbackId);
    }
    CefRefPtr<CefV8Context> context = CefV8Context::GetCurrentContext();
    CefRefPtr<CefFrame> frame = context->GetFrame();
    if (!frame.get()) {
        return CreateUnreleasedFunction(callbackId);
    }
    auto it = g_contexts.find(frame->GetIdentifier().ToString());
    if (it == g_contexts.end() || !it->second.context->IsSame(context)) {
        return CreateUnreleasedFunction(callbackId);
    }
    // A copy, not a reference into g_contexts, for the calls below.
    ContextState state = it->second;
    CefV8ValueList bindArguments;
    bindArguments.push_back(CefV8Value::CreateNull());
    bindArguments.push_back(CefV8Value::CreateInt(callbackId));
    CefRefPtr<CefV8Value> function = state.bind->ExecuteFunction(
            state.dispatcher, bindArguments);
    if (!function.get() || !function->IsFunction()) {
        return CreateUnreleasedFunction(callbackId);
    }
    CefV8ValueList registerArguments;
    registerArguments.push_back(function);
    registerArguments.push_back(CefV8Value::CreateInt(callbackId));
    CefRefPtr<CefV8Value> registered = state.registerFunc->ExecuteFunction(
            state.registry, registerArguments);
    if (!registered.get() || !registered->IsUndefined()) {
        return CreateUnreleasedFunction(callbackId);
    }
    state.ids->insert(callbackId);
    return function;
}
