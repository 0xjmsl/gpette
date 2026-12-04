import json
import datetime
import importlib.util
import logging
import os
import ast
import inspect
import secrets
import threading

from modules import sending
from utils.message_logger import log_message_flow

SEND_WAIT = 150          # a call that runs inside a model's run waits this long for its outcome (s)
PENDING = object()       # a call's answer comes later, through the queue


class AskMain:
    """What the `askMain` tool returns: the registry checks the request
    (modules/admin_turn.py) and queues the wake-up for the profile's main."""


class Surface:
    """What the `showSurface` tool returns: the surface in A2UI Express. The registry
    has it checked (modules/a2ui_block.py) and sends it like any message a tool sends."""

    def __init__(self, express):
        self.express = express


class SurfaceLesson:
    """What the `surfaceLesson` tool returns: the registry answers with the lesson of
    the profile's own catalog (modules/a2ui_block.py)."""


class Silence:
    """What the `silent` tool returns: the registry tells the queue to keep the
    model's next answer of this chat in the history and not send it."""
    TEXT = "Ok. Nothing will be sent for this turn. End your turn now."

# Every top-level .py in ./tools whose name does not start with "sys_" is a tool.
# The function inside must have the file's name; its docstring is the description.
TOOLS_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools")


class FunctionRegistry:
    FUNCTIONS_DIR = TOOLS_DIR

    def __init__(self, thread_controller=None):
        self.thread_controller = thread_controller
        self.functions = {}
        self.function_descriptions = {}
        # Messages a tool asked to send that are on their way out: send id -> what the
        # call needs to be answered when Send's outcome comes back through the queue.
        self._sends = {}
        self._sends_lock = threading.Lock()
        self.on_sent = None             # (conversation id, block, profile) -> text for the result

    def get_available_functions(self):
        return [
            filename[:-3]
            for filename in os.listdir(self.FUNCTIONS_DIR)
            if filename.endswith(".py") and not filename.startswith(("sys_", "_"))
        ]

    def load_function(self, function_name):
        file_path = os.path.join(self.FUNCTIONS_DIR, f"{function_name}.py")

        if not os.path.exists(file_path):
            raise FileNotFoundError(f"No file found for function: {function_name}")

        spec = importlib.util.spec_from_file_location(function_name, file_path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        if hasattr(module, function_name):
            return getattr(module, function_name)
        else:
            raise AttributeError(
                f"Function '{function_name}' not found in file {file_path}"
            )

    def get_function_description(self, function_name):
        file_path = os.path.join(self.FUNCTIONS_DIR, f"{function_name}.py")

        with open(file_path, "r", encoding="utf-8") as file:
            tree = ast.parse(file.read())

        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == function_name:
                if (
                    node.body
                    and isinstance(node.body[0], ast.Expr)
                    and isinstance(node.body[0].value, ast.Constant)
                    and isinstance(node.body[0].value.value, str)
                ):
                    return node.body[0].value.value.strip()

        return "No description available."

    # --- one list for every engine ----------------------------------------------------
    # declarations() is what a model is offered, call() is how any engine runs a tool.
    # An API engine gets the declarations as tool definitions and its calls come back
    # through the queue (receive_Message_FunctionRegistryr); an engine that runs its own
    # loop (Claude Code) gets the same two through server/tool_server.py.
    #
    # A tool is a function in tools/<name>.py. Two parameters are filled in by gpette
    # and never shown to the model: `_conversation_id`, and `_run` (the run that is
    # calling: conversation, profile, and the marks a tool may leave on it). A tool
    # that takes `_run` is offered only where there is a run to hand it.

    _JSON_TYPES = {int: "integer", float: "number", bool: "boolean", str: "string",
                   list: "array", dict: "object"}

    def needs_run(self, function_name):
        try:
            return '_run' in inspect.signature(self.load_function(function_name)).parameters
        except Exception:
            return False

    def declarations(self, profile=None, with_run=False):
        """[{name, description, parameters}] for the tools `profile` may call
        (parameters = a JSON schema). A parameter's type comes from its annotation
        (str when it has none)."""
        out = []
        for name in sorted(self.get_available_functions()):
            if profile is not None and getattr(profile, 'tools', None) is not None \
                    and not profile.tool_allowed(name):
                continue
            try:
                function = self.load_function(name)
                if '_run' in inspect.signature(function).parameters and not with_run:
                    continue
                # NEEDS = "<profile setting>" in a tool's file: offered only to a
                # profile that has it (a profile is not told about what it may not do).
                needs = function.__globals__.get('NEEDS')
                if needs and profile is not None and not getattr(profile, needs, None):
                    continue
                described = self.get_function_parameters(name)
                properties, required = {}, []
                for pname, param in inspect.signature(function).parameters.items():
                    if pname.startswith('_') or pname == "api_manager":
                        continue
                    properties[pname] = {
                        "type": self._JSON_TYPES.get(param.annotation, "string"),
                        "description": (described.get(pname) or {}).get("description", ""),
                    }
                    if param.default is inspect.Parameter.empty:
                        required.append(pname)
                schema = {"type": "object", "properties": properties}
                if required:
                    schema["required"] = required
                out.append({"name": name, "description": self.get_function_description(name),
                            "parameters": schema})
            except Exception as e:
                log_message_flow("FunctionRegistry", "SYSTEM", "error", None,
                                 f"Failed to load function '{name}': {str(e)}")
        return out

    def call(self, function_name, parameters, conversation_id=None, run=None, profile=None,
             tool_call_id=None):
        """(ok, result) of one tool call. Refuses a tool the profile was not offered
        (a made-up call included); a tool's own error comes back as text, never raised.

        A tool whose work is a message to send returns it (sending.Outgoing) and the
        message goes out through the queue. A call made inside a model's run (no
        `tool_call_id`) waits here for the outcome. A call that came through the queue
        gives its `tool_call_id` and gets (True, PENDING): the outcome is queued as that
        call's answer when it comes."""
        if function_name not in self.get_available_functions():
            return False, "Not a Known Function."
        if profile is None and conversation_id:
            from modules.profiles import profile_for_conversation
            from models.conversation_db import ConversationDB
            profile = profile_for_conversation(conversation_id, None, ConversationDB())
        if profile is not None and not profile.tool_allowed(function_name):
            return False, "Not a Known Function."
        try:
            function = self.functions[function_name] = self.load_function(function_name)
            accepted = inspect.signature(function).parameters
            if '_run' in accepted and run is None:
                return False, "Not a Known Function."
            parameters = {k: v for k, v in dict(parameters or {}).items() if not k.startswith('_')}
            if conversation_id and '_conversation_id' in accepted:
                parameters['_conversation_id'] = conversation_id
            if '_run' in accepted:
                parameters['_run'] = run
            result = function(**parameters)
            if isinstance(result, sending.Outgoing):
                return self._send(result, conversation_id, profile, tool_call_id)
            if isinstance(result, SurfaceLesson):
                from modules import a2ui_block
                text = a2ui_block.lesson(a2ui_block.spec_of(profile)) if getattr(profile, 'a2ui', False) else ""
                return (True, text) if text else (False, "Surfaces are not available here.")
            if isinstance(result, Surface):
                return self._show_surface(result.express, conversation_id, profile, tool_call_id)
            if isinstance(result, AskMain):
                return self._ask_main(conversation_id, profile)
            if isinstance(result, Silence):
                if self.thread_controller is None or not conversation_id:
                    return False, "There is no chat to stay silent in."
                self.thread_controller.silence(conversation_id)
                return True, Silence.TEXT
            return True, result
        except Exception as e:
            return False, f"Error executing the function: {str(e)}"

    def _show_surface(self, express, conversation_id, profile, tool_call_id=None):
        """A surface: checked against the profile's catalog, then out through the queue."""
        from modules import a2ui_block
        from models.conversation_db import ConversationDB
        if not getattr(profile, 'a2ui', False):
            return False, "Not sent: this profile may not send surfaces."
        if conversation_id and ConversationDB().is_group_conversation(conversation_id):
            return False, "Not sent: surfaces are for private chats."
        outcome, value = a2ui_block.run(express, conversation_id, a2ui_block.spec_of(profile))
        if outcome != 'send':
            return False, value
        block = sending.Outgoing(kind="chat", target="", a2ui=value['a2ui'], fallback=value['fallback'],
                                 message=a2ui_block.stored_text(value))
        return self._send(block, conversation_id, profile, tool_call_id)

    def _ask_main(self, conversation_id, profile):
        """The admin turn: the checks, then the wake-up goes into the queue for the main."""
        from modules import admin_turn
        from models.conversation_db import ConversationDB
        if self.thread_controller is None or not conversation_id or not getattr(profile, 'admin_profile', ''):
            return False, "Not asked: this profile has no main to ask."
        try:
            outcome = admin_turn.ask(profile, conversation_id, ConversationDB())
        except Exception as e:
            logging.exception("FunctionRegistry: askMain failed")
            return False, f"Not asked: {type(e).__name__}: {e}"
        if outcome.get("error"):
            return False, outcome["error"]
        if outcome.get("wake"):
            self.thread_controller.add_message(outcome["wake"])
        return True, "Your main was asked and will read your notes. Now answer the person."

    # --- a tool's message: out through the queue, the outcome back by its id ----------

    def _send(self, block, conversation_id, profile, tool_call_id=None):
        what = sending.what_of(block)
        if self.thread_controller is None or not conversation_id:
            return False, f"Message NOT sent to {what}: there is no chat to send from."
        free = 'a2ui' in block          # a surface has its own switch and no budget
        if not free and not getattr(profile, 'send', False):
            return False, "Not sent: this profile may not send messages."
        if not free and sending.left(conversation_id) <= 0:
            return False, f"Not sent to {what}: no sends left in this turn."
        send_id = secrets.token_hex(8)
        entry = {"block": block, "conversation_id": conversation_id, "profile": profile,
                 "tool_call_id": tool_call_id, "outcome": None,
                 "event": None if tool_call_id else threading.Event()}
        with self._sends_lock:
            self._sends[send_id] = entry
        self.thread_controller.add_message({
            "role": "assistant",
            "source": "FunctionRegistry",
            "target": "SocketIO",
            "conversationId": conversation_id,
            "timestamp": self.get_current_timestamp(),
            "content": {"type": "text", "value": block.get("message", "")},
            "send": {"id": send_id, "block": block, "profile": profile},
        })
        if tool_call_id:
            return True, PENDING
        if not entry["event"].wait(SEND_WAIT):
            with self._sends_lock:
                self._sends.pop(send_id, None)
            return False, f"Message to {what}: no confirmation came back in {SEND_WAIT} s."
        return entry["outcome"]

    def _send_outcome(self, sent):
        """Send's outcome for one message: answer the call that asked for it."""
        with self._sends_lock:
            entry = self._sends.pop(sent.get("id"), None)
        if entry is None:
            logging.warning(f"FunctionRegistry: an outcome for no waiting call ({sent.get('id')})")
            return
        block, conversation_id = entry["block"], entry["conversation_id"]
        what = sending.what_of(block)
        free = 'a2ui' in block
        left_line = "" if free else " " + sending._left_line(conversation_id)
        if sent.get("ok"):
            if not free:
                sending._use(conversation_id)
                left_line = " " + sending._left_line(conversation_id)
            extra = ""
            if self.on_sent:
                try:
                    extra = self.on_sent(sent.get("conversation"), block, entry["profile"]) or ""
                except Exception:
                    logging.exception("FunctionRegistry: on_sent failed (the message did leave)")
            text = f"{sending.label_of(block)} sent to {what}.{(' ' + extra) if extra else ''}{left_line}"
        else:
            text = f"{sending.label_of(block)} NOT sent to {what}: {sent.get('why')}.{left_line}"
        if entry["event"] is not None:              # the call is waiting inside a model's run
            entry["outcome"] = (bool(sent.get("ok")), text)
            entry["event"].set()
            return
        self.thread_controller.add_message({        # the call came through the queue: its answer
            "role": "tool",
            "tool_call_id": entry["tool_call_id"],
            "content": text,
            "timestamp": self.get_current_timestamp(),
            "source": "FunctionRegistry",
            "conversationId": conversation_id,
        })

    def execute_function(self, function_name, parameters, conversation_id=None, tool_call_id=None):
        ok, result = self.call(function_name, parameters, conversation_id=conversation_id,
                               tool_call_id=tool_call_id)
        if result is PENDING:
            return None
        if not ok and result == "Not a Known Function.":
            return {
                "role": "system",
                'address': self.thread_controller.get_address(),
                "timestamp": self.get_current_timestamp(),
                "content": {"type": "functionReturn", "value": "Not a Known Function."},
                "source": "FunctionRegistry",
                "conversationId": "",
            }
        if not ok:
            return {
                "role": "system",
                'address': self.thread_controller.get_address(),
                "timestamp": self.get_current_timestamp(),
                "content": {"type": "functionReturn", "value": result},
                "source": "FunctionRegistry"
            }

        return {
            "role": "system",
            'address': self.thread_controller.get_address(),
            "timestamp": self.get_current_timestamp(),
            "content": {"type": "functionReturn", "value": result},
            "source": "FunctionRegistry"
        }

    def get_current_timestamp(self):
        now = datetime.datetime.now()
        timestamp = int(now.timestamp() * 1000)
        return timestamp

    def list_available_functions(self):
        return self.get_available_functions()

    def get_functions_with_descriptions(self):
        functions = []
        for function_name in self.get_available_functions():
            functions.append(
                {
                    "functionName": function_name,
                    "description": self.get_function_description(function_name),
                }
            )
        return json.dumps(functions)

    def get_function_parameters(self, function_name):
        """Extract parameter information from a function."""
        try:
            # Load the function
            function = self.load_function(function_name)
            
            # Get the docstring to parse for parameter descriptions
            docstring = function.__doc__ or ""
            
            # Get parameter names from inspect
            sig = inspect.signature(function)
            params = {}
            
            for name, param in sig.parameters.items():
                # Skip internal params (injected at runtime, not exposed to LLM)
                if name.startswith('_'):
                    continue
                has_default = param.default != inspect.Parameter.empty
                params[name] = {
                    "required": not has_default,
                    "description": "",  # Will be filled from docstring
                    "default": param.default if has_default else None
                }
            
            # Parse docstring for parameter descriptions
            if "Parameters:" in docstring:
                param_section = docstring.split("Parameters:")[1]
                if "Returns:" in param_section:
                    param_section = param_section.split("Returns:")[0]
                
                param_lines = param_section.strip().split("\n")
                current_param = None
                
                for line in param_lines:
                    line = line.strip()
                    if not line:
                        continue
                    
                    # Check if this is a parameter definition line
                    param_match = line.split("(", 1)[0].strip() if "(" in line else line
                    
                    if param_match in params:
                        current_param = param_match
                        desc = line.split(":", 1)[1].strip() if ":" in line else ""
                        params[current_param]["description"] = desc
                    elif current_param and line:
                        # This is a continuation of the previous parameter description
                        params[current_param]["description"] += " " + line
            
            return params
            
        except Exception as e:
            log_message_flow("FunctionRegistry", "SYSTEM", "error", None, f"param extraction failed: {function_name}")
            return {}

    def get_function_declarations_for_tools(self, profile=None):
        """The declarations in OpenAI tools format (what the API engines are given)."""
        tools = []
        for d in self.declarations(profile):
            parameters = dict(d["parameters"])
            parameters.setdefault("required", [])
            if not parameters["properties"]:
                parameters = {"type": "object", "properties": {}}   # LM Studio wants it bare
            tools.append({"type": "function",
                          "function": {"name": d["name"], "description": d["description"],
                                       "parameters": parameters}})
        return tools

    def receive_Message_FunctionRegistryr(self, message: dict):
        conversationId = message.get("conversationId")

        if message.get("sent"):                 # Send's outcome for a tool's message
            return self._send_outcome(message["sent"])

        if message.get("tool_calls"):
            tool_calls = message["tool_calls"]
            if isinstance(tool_calls, str):
                try:
                    tool_calls = json.loads(tool_calls)
                except:
                    log_message_flow("FunctionRegistry", "SYSTEM", "error", None, "Failed to parse tool_calls")
                    return
            
            if isinstance(tool_calls, list):
                for tool_call in tool_calls:
                    function_info = tool_call.get("function", {})
                    function_name = function_info.get("name")
                    tool_call_id = tool_call.get("id")
                    
                    if function_name == "reset_chat" or function_name == "dontReply":
                        continue
                    
                    # Parse arguments (they come as JSON string in OpenAI format)
                    try:
                        arguments = function_info.get("arguments", "{}")
                        if isinstance(arguments, str):
                            parameters = json.loads(arguments)
                        else:
                            parameters = arguments
                    except json.JSONDecodeError:
                        parameters = {}
                        log_message_flow("FunctionRegistry", "SYSTEM", "error", None, f"Failed to parse arguments for {function_name}")
                    
                    # Execute function and create tool response
                    result = self.execute_function(
                        function_name, parameters, conversation_id=conversationId,
                        tool_call_id=tool_call_id or "call"
                    )
                    if result is None:          # a message on its way out: answered by its outcome
                        continue

                    # Convert to tool response format
                    tool_result = {
                        "role": "tool",
                        "tool_call_id": tool_call_id,
                        "content": result["content"]["value"] if isinstance(result.get("content"), dict) else str(result.get("content", "")),
                        "timestamp": result["timestamp"],
                        "source": "FunctionRegistry",
                        "conversationId": conversationId
                    }

                    self.thread_controller.add_message(tool_result)