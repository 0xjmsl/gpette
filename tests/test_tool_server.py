"""The tool list every engine shares (modules/function_registry.py) and the tool server
that hands it to a Claude Code run (server/tool_server.py). No model is called.
    python tests/test_tool_server.py
"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import json
from types import SimpleNamespace

from flask import Flask
from modules.function_registry import FunctionRegistry
from server import tool_server

fails = 0
def check(name, ok):
    global fails
    print(("ok   " if ok else "FAIL ") + name)
    fails += 0 if ok else 1


def profile(tools):
    return SimpleNamespace(name='p', tools=tools,
                           tool_allowed=lambda n: tools is None or n in tools)


reg = FunctionRegistry()

# --- the list ---------------------------------------------------------------------
everything = {d["name"] for d in reg.declarations(with_run=True)}
check("the list holds the tools in tools/", {"setTimer", "listTimers", "silent"} <= everything)
check("a tool that needs the run is not offered where there is none",
      "silent" not in {d["name"] for d in reg.declarations()})
check("the API format never offers it either",
      "silent" not in {t["function"]["name"] for t in reg.get_function_declarations_for_tools()})
timer = next(d for d in reg.declarations() if d["name"] == "setTimer")
check("a parameter filled in by gpette is never shown",
      not any(k.startswith('_') for k in timer["parameters"]["properties"]))
check("required = the parameters without a default",
      timer["parameters"].get("required") == ["description", "instructions"])
check("a profile's list limits what it is offered",
      [d["name"] for d in reg.declarations(profile(["silent", "listTimers"]), with_run=True)]
      == ["listTimers", "silent"])

run = SimpleNamespace(silent=False)
check("call: a tool outside the profile's list is refused",
      reg.call("setTimer", {}, profile=profile(["silent"]), run=run) == (False, "Not a Known Function."))
check("call: a made-up tool is refused", reg.call("nope", {}, run=run)[0] is False)
check("call: a tool that needs the run is refused without one",
      reg.call("silent", {}, profile=profile(["silent"]))[0] is False)
ok, text = reg.call("silent", {"_run": "forged"}, profile=profile(["silent"]), run=run)
check("call: silent marks the run, and the model cannot pass the run itself",
      ok and run.silent is True and "Nothing will be sent" in text)
ok, text = reg.call("setTimer", {"bogus": 1}, profile=profile(None))
check("call: a tool's own error comes back as text", ok is False and text.startswith("Error executing"))

# --- the server -------------------------------------------------------------------
app = Flask(__name__)
app.config['FUNCTION_REGISTRY'] = reg
app.register_blueprint(tool_server.bp)
client = app.test_client()


def rpc(key, method, params=None, rid=1, addr='127.0.0.1'):
    body = {"jsonrpc": "2.0", "method": method, "params": params or {}}
    if rid is not None:
        body["id"] = rid
    headers = {"Authorization": "Bearer " + key} if key else {}
    return client.post('/tools', json=body, headers=headers, environ_base={'REMOTE_ADDR': addr})


check("a profile with no tools list gets no run", tool_server.open_run("c1", profile(None), reg) is None)
check("nor does one with an empty list", tool_server.open_run("c1", profile([]), reg) is None)

r = tool_server.open_run("conv-1", profile(["silent", "listTimers"]), reg)
check("a run is opened for a profile that lists tools", r is not None and len(r.key) >= 32)
config = json.load(open(r.config_path, encoding="utf-8"))["mcpServers"]["gpette"]
check("its config file points the CLI here, with the key in a header",
      config["url"].endswith("/tools") and config["headers"]["Authorization"] == "Bearer " + r.key)
check("the names for --allowedTools", r.allowed_tools() == ["mcp__gpette__listTimers", "mcp__gpette__silent"])

check("no key: 401", rpc("", "tools/list").status_code == 401)
check("a wrong key: 401", rpc("x" * 43, "tools/list").status_code == 401)
check("another machine: 403", rpc(r.key, "tools/list", addr='10.0.0.9').status_code == 403)
check("initialize answers", rpc(r.key, "initialize", {"protocolVersion": "2025-06-18"}).get_json()
      ["result"]["serverInfo"]["name"] == "gpette")
check("a notification gets 202 and no body", rpc(r.key, "notifications/initialized", rid=None).status_code == 202)
listed = rpc(r.key, "tools/list").get_json()["result"]["tools"]
check("tools/list shows the run's tools and only those",
      [t["name"] for t in listed] == ["listTimers", "silent"] and all("inputSchema" in t for t in listed))
out = rpc(r.key, "tools/call", {"name": "setTimer", "arguments": {}}).get_json()["result"]
check("a tool outside the run's list is refused", out["isError"] and "Not a Known" in out["content"][0]["text"])
check("the run is not silent yet", r.silent is False)
out = rpc(r.key, "tools/call", {"name": "silent", "arguments": {}}).get_json()["result"]
check("silent runs and marks the run", out["isError"] is False and r.silent is True)
check("the calls are kept for the log", r.calls == [("setTimer", False), ("silent", True)])
check("an unknown method is a JSON-RPC error", "error" in rpc(r.key, "resources/list").get_json())

other = tool_server.open_run("conv-2", profile(["silent"]), reg)
check("two runs have two keys and their own marks", other.key != r.key and other.silent is False)
tool_server.close_run(r)
check("a closed run's key stops working", rpc(r.key, "tools/list").status_code == 401)
check("its config file is removed", not os.path.exists(r.config_path))
check("the other run still works", rpc(other.key, "tools/list").status_code == 200)
tool_server.close_run(other)

print("ALL OK" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)
