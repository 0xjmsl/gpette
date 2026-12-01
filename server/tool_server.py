"""The tool server: gpette's tools for an engine that runs its own loop (Claude Code).

An API engine is handed the tool list and gpette runs each call itself. Claude Code
runs its tools inside its own process, so it is given this route instead: the same
list (modules/function_registry.py), served over MCP (streamable HTTP, JSON answers).

    POST /tools        one JSON-RPC message: initialize, tools/list, tools/call, ping

A run, not a caller, is what this route knows. Before gpette starts a run whose
profile lists `tools`, open_run() makes a key for it and writes the small config file
the CLI is pointed at (--mcp-config); the key travels in the Authorization header of
every request. With the key the route knows the conversation and the profile, lists
only that profile's tools and runs only those. close_run() ends the key when the run
ends. No key, an unknown key or a closed one: 401.

The route answers only requests from this machine, whatever [server] host is set to.
"""
import json
import logging
import os
import secrets
import tempfile
import threading

from flask import Blueprint, abort, current_app, jsonify, request

from config import Config

bp = Blueprint('tool_server', __name__)
LOCAL = {'127.0.0.1', '::1', 'localhost'}
SERVER_NAME = 'gpette'                  # the model sees a tool as mcp__gpette__<name>
PROTOCOL = '2025-03-26'

_lock = threading.Lock()
_runs = {}                              # key -> Run


class Run:
    """One model run that may call tools: who it is for, what it may call, and the
    marks its tools leave for gpette to act on when the run ends."""

    def __init__(self, conversation_id, profile, tools):
        self.key = secrets.token_urlsafe(32)
        self.conversation_id = conversation_id
        self.profile = profile
        self.tools = list(tools)        # the names offered, in order
        self.silent = False             # the `silent` tool was called: deliver nothing
        self.calls = []                 # (tool name, ok) of every call, for the log
        self.config_path = ''

    def allowed_tools(self):
        """The names as Claude Code's --allowedTools wants them."""
        return [f"mcp__{SERVER_NAME}__{name}" for name in self.tools]


def tool_names(profile, registry=None):
    """The registry tools a Claude Code run of `profile` is given. A profile gets tools
    only by listing them (`tools = [...]`): no list, no tool server."""
    if profile is None or getattr(profile, 'tools', None) is None:
        return []
    registry = registry or _registry()
    return [d["name"] for d in registry.declarations(profile, with_run=True)]


def open_run(conversation_id, profile, registry=None):
    """A Run for this conversation and profile, with its config file written, or None
    when the profile lists no tool."""
    names = tool_names(profile, registry)
    if not names:
        return None
    run = Run(conversation_id, profile, names)
    config = {"mcpServers": {SERVER_NAME: {
        "type": "http",
        "url": f"http://127.0.0.1:{int(getattr(Config, 'API_PORT', 4849))}/tools",
        "headers": {"Authorization": "Bearer " + run.key}}}}
    # A file, not an argument: the CLI loaded nothing from the same JSON passed as a
    # string on Windows. It holds the run's key, so it lives outside every bot folder
    # and is removed with the run.
    fd, run.config_path = tempfile.mkstemp(prefix="gpette_run_", suffix=".json")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(config, f)
    with _lock:
        _runs[run.key] = run
    return run


def close_run(run):
    if run is None:
        return
    with _lock:
        _runs.pop(run.key, None)
    try:
        os.remove(run.config_path)
    except OSError:
        pass


def _registry():
    registry = current_app.config.get('FUNCTION_REGISTRY') if current_app else None
    if registry is None:
        from modules.function_registry import FunctionRegistry
        registry = FunctionRegistry()
    return registry


def _run_of_request():
    header = request.headers.get('Authorization', '')
    key = header[7:] if header.startswith('Bearer ') else ''
    with _lock:
        return _runs.get(key) if key else None


@bp.before_request
def _local_only():
    if request.remote_addr not in LOCAL:
        abort(403)


@bp.route('/tools', methods=['POST'])
def tools():
    run = _run_of_request()
    if run is None:
        return jsonify({"error": "no such run"}), 401
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"jsonrpc": "2.0", "id": None,
                        "error": {"code": -32700, "message": "one JSON-RPC message expected"}}), 400
    if "id" not in body:
        return "", 202                  # a notification: nothing to answer
    rid, method, params = body["id"], body.get("method"), body.get("params") or {}
    registry = _registry()

    if method == "initialize":
        result = {"protocolVersion": params.get("protocolVersion") or PROTOCOL,
                  "capabilities": {"tools": {}},
                  "serverInfo": {"name": SERVER_NAME, "version": "1"}}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        offered = {d["name"]: d for d in registry.declarations(run.profile, with_run=True)}
        result = {"tools": [{"name": n, "description": offered[n]["description"],
                             "inputSchema": offered[n]["parameters"]}
                            for n in run.tools if n in offered]}
    elif method == "tools/call":
        name = params.get("name")
        if name not in run.tools:
            ok, text = False, "Not a Known Function."
        else:
            ok, text = registry.call(name, params.get("arguments") or {},
                                     conversation_id=run.conversation_id, run=run,
                                     profile=run.profile)
        run.calls.append((name, ok))
        logging.info(f"tool_server: conv={run.conversation_id} "
                     f"profile={getattr(run.profile, 'name', '?')} tool={name} ok={ok}")
        result = {"content": [{"type": "text", "text": text if isinstance(text, str) else json.dumps(text)}],
                  "isError": not ok}
    else:
        return jsonify({"jsonrpc": "2.0", "id": rid,
                        "error": {"code": -32601, "message": "no such method"}})
    return jsonify({"jsonrpc": "2.0", "id": rid, "result": result})
