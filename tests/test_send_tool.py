"""The send tool (tools/sendMessage.py): a tool's message goes out through the queue
and Send, and the outcome comes back to the call. A fake daemon answers /dm and /send.
No model, no XMTP.

    python tests/test_send_tool.py

Exit code 1 if any check fails.
"""
import json
import os
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

failures = []


def check(name, ok, detail=""):
    print(("ok   " if ok else "FAIL ") + name + (("  -> " + str(detail)) if detail and not ok else ""))
    if not ok:
        failures.append(name)


X = "a" * 64            # an inbox we write to
Y = "b" * 64
BROKEN = "f" * 64       # the daemon refuses to send to this one


class FakeDaemon:
    def __init__(self):
        self.calls = []
        me = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _json(self, code, obj):
                body = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                self._json(200, {"inboxId": "self0000"})

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}")
                me.calls.append((self.path, body))
                if self.path == "/dm":
                    return self._json(200, {"conversationId": "dm_" + body["inboxId"][:4],
                                            "peerInboxId": body["inboxId"]})
                if self.path == "/send" and body.get("conversationId") == "dm_" + BROKEN[:4]:
                    return self._json(502, {"error": "xmtp refused"})
                self._json(200, {"id": f"m{len(me.calls)}"})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def sends(self):
        return [b for p, b in self.calls if p == "/send"]


D = FakeDaemon()
DATA = tempfile.mkdtemp(prefix="gpette_sendtool_")
CONFIG = os.path.join(DATA, "gpette.toml")
with open(CONFIG, "w", encoding="utf-8") as f:
    f.write(f'''[server]
data_dir = "{DATA.replace(chr(92), "/")}"
stack_secs = 0.3

[daemon]
url = "{D.url}"

[llm]
provider = "claude-code"

[senders]
resolver = ""

[gate]
kind = "none"

[profiles.main]
members = ["owner"]
gate = "open"
send = true
public_profile = "desk"

[profiles.public]
members = ["guest"]
gate = "open"

[profiles.desk]
gate = "password"
workdir = "{DATA.replace(chr(92), "/")}/desk"
per_inbox = true
allowed_tools = ["Read"]

[profiles.club]
members = ["group_club"]
gate = "open"
''')
os.environ["GPETTE_CONFIG"] = CONFIG

from config import Config  # noqa: E402
from modules import profiles, sending  # noqa: E402
from modules.chat_controller import ChatController  # noqa: E402
from server.xmtp_http_bridge import send_request  # noqa: E402
from modules.function_registry import FunctionRegistry  # noqa: E402
from modules.thread_controller import ThreadController  # noqa: E402



tc = ThreadController()
reg = FunctionRegistry(tc)
cc = ChatController(service="claude-code", thread_controller=tc, function_registry=reg)
heard = []                      # what reaches the model


def model(message):
    heard.append(message)


tc.register_handler("FunctionRegistry", reg.receive_Message_FunctionRegistryr)
tc.register_handler("ChatController", model)
tc.register_handler("SocketIO", lambda m: tc.add_message(send_request(m)) if m.get("send") else None)
tc.start()


def start(conv, sender):
    """A person's message reached its turn: the profile is known, the budget is set."""
    p = profiles.resolve_profile(conv, sender, "dm")
    sending.start_turn(conv, 1)
    del D.calls[:]
    del heard[:]
    return p


def in_run(name, args, conv, profile):
    """A call made inside a model's run (the tool server's thread)."""
    box = []
    t = threading.Thread(target=lambda: box.append(reg.call(name, args, conversation_id=conv, profile=profile)))
    t.start()
    t.join(10)
    return box[0] if box else (None, "the call did not return")


# 1. inside a run: the call returns with the outcome, while a model is running
main = start("dm_owner", "owner")
tc.model_busy(True)
ok, text = in_run("sendMessage", {"inbox_id": X, "message": "We are live."}, "dm_owner", main)
tc.model_busy(False)
check("the message left through the queue while the model was running",
      [p for p, _ in D.calls] == ["/dm", "/send"]
      and D.sends()[0] == {"conversationId": "dm_aaaa", "content": "We are live."}, D.calls)
check("the call's answer is the outcome, with the sends left",
      ok is True and f"Message sent to inbox {X}." in text and "2 sends left" in text, text)
check("a first message to someone says their public folder was made", "New public folder" in text, text)
check("the sent message is kept in the other chat's history",
      any((m.get("content") or {}).get("value") == "We are live." for m in tc.get_chat_history("dm_aaaa", limit=5)))
check("nothing of it reached the model as a message", heard == [], heard)

# 2. no target: the chat of the turn
ok, text = in_run("sendMessage", {"message": "Here is your answer."}, "dm_owner", main)
check("with no target it goes to this chat, with no /dm",
      D.calls[-1] == ("/send", {"conversationId": "dm_owner", "content": "Here is your answer."})
      and [p for p, _ in D.calls].count("/dm") == 1, D.calls)
check("and says so", ok and "Message sent to this chat." in text and "1 send left" in text, text)

# 3. not sent, and why
ok, text = in_run("sendMessage", {"inbox_id": BROKEN, "message": "hello"}, "dm_owner", main)
check("a message the daemon refuses: one answer, not sent, with the reason",
      ok is False and "Message NOT sent to inbox" in text and "502" in text and "1 send left" in text, text)
ok, text = in_run("sendMessage", {"inbox_id": Y, "message": "last"}, "dm_owner", main)
ok, text = in_run("sendMessage", {"inbox_id": Y, "message": "one too many"}, "dm_owner", main)
check("no sends left: refused before anything is queued", ok is False and "no sends left" in text, text)
ok, text = in_run("sendMessage", {"inbox_id": X, "message": ""}, "dm_owner", main)
check("an empty message is refused by the tool", "the message is empty" in str(text), text)

guest = start("dm_guest", "guest")
ok, text = in_run("sendMessage", {"inbox_id": X, "message": "spam"}, "dm_guest", guest)
check("a profile without send = true sends nothing", ok is False and "may not send" in text and D.calls == [], (text, D.calls))

# 4. a call that came through the queue (an API or local model): the outcome is its answer
main = start("dm_owner", "owner")
tc.add_message({"role": "assistant", "source": "ChatController", "conversationId": "dm_owner",
                "timestamp": int(time.time() * 1000), "content": {"type": "text", "value": ""},
                "tool_calls": [{"id": "c9", "type": "function",
                                "function": {"name": "sendMessage",
                                             "arguments": json.dumps({"inbox_id": Y, "message": "from a local model"})}}]})
end = time.time() + 10
while not heard and time.time() < end:
    time.sleep(0.05)
check("the message left", D.sends() and D.sends()[-1]["content"] == "from a local model", D.calls)
check("the model gets one tool answer, matched to its call",
      len(heard) == 1 and heard[0].get("role") == "tool" and heard[0].get("tool_call_id") == "c9"
      and f"Message sent to inbox {Y}." in str(heard[0].get("content")), heard)

# 4b. a reaction and a receipt go the same road
from modules import msg_tags  # noqa: E402
main = start("dm_owner", "owner")
MID = "ab12cd" + "0" * 58
tag = msg_tags.remember("dm_owner", MID, "the message to react to") or "m:ab12cd"
ok, text = in_run("react", {"to": "m:" + MID[:6], "emoji": "+1"}, "dm_owner", main)
check("a reaction leaves as a reaction to the full message id",
      ok and "Reaction sent to this chat." in text and D.sends()[-1].get("contentType") == "reaction"
      and D.sends()[-1].get("reference") == MID, (text, D.sends()[-1:]))
ok, text = in_run("react", {"to": "", "emoji": "+1"}, "dm_owner", main)
check("a reaction with no tag is refused by the tool", "needs the tag" in str(text), text)
ok, text = in_run("sendReceipt", {"tx_hash": "0x" + "1" * 64, "inbox_id": X}, "dm_owner", main)
check("a receipt leaves as a transaction reference",
      ok and "Transaction receipt sent" in text and D.sends()[-1].get("contentType") == "transactionReference",
      (text, D.sends()[-1:]))
ok, text = in_run("sendRequest", {"amount": "25", "pay_to": "not-an-address"}, "dm_owner", main)
check("a request that cannot be built is not sent, with the reason", ok is False and "NOT sent" in text, text)

# 5. silent: the model's next answer is kept in the history and not sent
out = []
tc.register_handler("SocketIO", lambda m: tc.add_message(send_request(m)) if m.get("send") else out.append(m))


def answer(conv, text):
    tc.add_message({"role": "assistant", "source": "ChatController", "conversationId": conv,
                    "timestamp": int(time.time() * 1000), "content": {"type": "text", "value": text}})


tc.model_busy(True)                     # a run begins
ok, text = in_run("silent", {}, "dm_owner", main)
answer("dm_owner", "Nothing to report tonight.")
tc.model_busy(False)
answer("dm_owner", "This one is for the person.")
time.sleep(0.6)
check("silent answers the call", ok and "Nothing will be sent" in text, text)
check("the answer after silent is not sent, the one after it is",
      [m["content"]["value"] for m in out] == ["This one is for the person."], out)
check("and the silent answer is in the history",
      any("Nothing to report tonight." in str(m.get("content"))
          for m in tc.get_chat_history("dm_owner", limit=10)))
tc.model_busy(True)
in_run("silent", {}, "dm_owner", main)
tc.model_busy(False)                    # the run ended with no answer at all
answer("dm_owner", "A later turn's answer.")
time.sleep(0.6)
check("a run that ended with no answer does not silence the next turn",
      [m["content"]["value"] for m in out][-1] == "A later turn's answer.", out)

print()
print("FAILED: " + ", ".join(failures) if failures else "all checks passed")
sys.exit(1 if failures else 0)
