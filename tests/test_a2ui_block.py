"""<a2ui> (modules/a2ui_block.py): the block, its check, the fixes a turn gets, what
comes back from the app, and the round trip through the thread controller and the
chat controller. The model is a script. No Claude, no XMTP.

Needs the A2UI agent SDK (pip install a2ui-agent-sdk); without it the test says so
and stops with exit code 1.

    python tests/test_a2ui_block.py

Exit code 1 if any check fails.
"""
import json
import os
import sys
import tempfile
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

failures = []


def check(name, ok, detail=""):
    print(("ok   " if ok else "FAIL ") + name + (("  -> " + str(detail)[:600]) if detail and not ok else ""))
    if not ok:
        failures.append(name)


DATA = tempfile.mkdtemp(prefix="gpette_a2ui_")
CONFIG = os.path.join(DATA, "gpette.toml")
with open(CONFIG, "w", encoding="utf-8") as f:
    f.write(f'''[server]
data_dir = "{DATA.replace(chr(92), "/")}"
stack_secs = 0.3

[daemon]
url = "http://127.0.0.1:9"

[llm]
provider = "claude-code"

[senders]
resolver = ""

[gate]
kind = "none"

[profiles.main]
members = ["owner"]
gate = "open"
a2ui = true

[profiles.plain]
members = ["guest"]
gate = "open"

[profiles.club]
members = ["group_club"]
gate = "open"
a2ui = true

[profiles.wide]
members = ["wide_user"]
gate = "open"
a2ui = true
a2ui_catalog = "{DATA.replace(chr(92), "/")}/own_catalog.json"
a2ui_draws = "{DATA.replace(chr(92), "/")}/draws.json"
''')
os.environ["GPETTE_CONFIG"] = CONFIG

from config import Config  # noqa: E402
from modules import a2ui_block, profiles, prompts  # noqa: E402
from modules.chat_controller import ChatController  # noqa: E402
from modules.function_registry import FunctionRegistry  # noqa: E402
from modules.thread_controller import ThreadController  # noqa: E402

ok, why = a2ui_block.available()
if not ok:
    print(f"FAIL the A2UI agent SDK did not load: {why}\n     pip install a2ui-agent-sdk")
    sys.exit(1)

MENU = '''<a2ui>
surface("menu")
$/title = "Assistant menu"
$/items = [{id: "status", label: "Status"}, {id: "model", label: "Model"}]
btn = Button(Text($label), action=Event("menu_press", {id: $id}))
root = Card(Column([Text("Pick one"), Text($/title), Column(_template($/items, btn))]))
</a2ui>'''
UPDATE = '''<a2ui>
surface("menu")
$/title = "Pick a model"
$/items = [{id: "opus", label: "Opus"}, {id: "back", label: "Back"}]
</a2ui>'''
BAD = '''<a2ui>
surface("x")
root = Card(Column([Text("hi"), WalletSigner("1000")]))
</a2ui>'''
# What the Flutter renderer (a2ui_flutter 0.4.0) sends for a press on "Model".
PRESS = {"messages": [{"version": "1.0", "action": {
    "name": "menu_press", "surfaceId": "menu", "sourceComponentId": "btn",
    "timestamp": "2026-11-23T07:05:39.347799Z", "context": {"id": "model"}}}]}


def kinds(parts):
    return ["a2ui" if "a2ui" in p else "text" for p in parts]


def keys(part):
    return [next(iter(k for k in m if k != "version")) for m in part["a2ui"]["messages"]]


# --- the check -----------------------------------------------------------------------------
outcome, part = a2ui_block.run(MENU, "c1")
check("a surface that passes comes back as A2UI messages", outcome == "send" and keys(part) == ["createSurface"]
      and part["a2ui"]["messages"][0]["createSurface"]["surfaceId"] == "menu", (outcome, part))
check("the payload is plain JSON", json.loads(json.dumps(part["a2ui"])) == part["a2ui"])
check("the fallback line holds the surface's own words", "Pick one" in part["fallback"], part["fallback"])
check("the history line names the surface", "surface menu" in a2ui_block.stored_text(part),
      a2ui_block.stored_text(part))
BARE = MENU.replace("<a2ui>", "").replace("</a2ui>", "").strip()
a2ui_block.forget("c_bare")
outcome, bare = a2ui_block.run(BARE, "c_bare")
check("the tags are not needed: the tool passes what goes between them",
      outcome == "send" and keys(bare) == ["createSurface"], (outcome, bare))

outcome, part = a2ui_block.run(UPDATE, "c1")
check("a later call for the same surface is data patches, no new surface",
      outcome == "send" and keys(part) == ["updateDataModel", "updateDataModel"], (outcome, part))
outcome, result = a2ui_block.run(UPDATE, "c_other")
check("the same update in a chat that never got the surface is refused",
      outcome == "refused" and "Surface not found" in result, (outcome, result))

a2ui_block.start_turn("c2")
outcome, result = a2ui_block.run(BAD, "c2")
check("a component that is not in the catalog is refused, with the reason",
      outcome == "refused" and result.startswith("Nothing was sent") and "WalletSigner" in result, (outcome, result))
check("the answer says how many attempts are left", "2 more attempts" in result, result)
outcome, result = a2ui_block.run(BAD, "c2")
check("the second failure leaves one", outcome == "refused" and "1 more attempt " in result, result)
outcome, result = a2ui_block.run(BAD, "c2")
check("the third is the last", outcome == "refused" and "No more attempts in this turn" in result, result)
outcome, result = a2ui_block.run(MENU, "c2")
check("after that even a good surface waits for the next turn",
      outcome == "refused" and "no more attempts" in result, (outcome, result))
a2ui_block.start_turn("c2")
outcome, part = a2ui_block.run(MENU, "c2")
check("a new turn starts the count over, and a refused surface left nothing behind",
      outcome == "send" and keys(part) == ["createSurface"], (outcome, part))
a2ui_block.forget("c1")
outcome, result = a2ui_block.run(UPDATE, "c1")
check("after forget() (a reset chat) the old surface is gone", outcome == "refused", (outcome, result))
check("an empty surface is refused", a2ui_block.run("  ", "c1")[0] == "refused")

# --- what comes back -----------------------------------------------------------------------
text = a2ui_block.incoming_text(PRESS)
check("a button press reads as text for the model",
      text.startswith(a2ui_block.ACTION) and '"menu_press"' in text and '"menu"' in text
      and '{"id": "model"}' in text, text)
text = a2ui_block.incoming_text({"messages": [{"version": "1.0", "action": {
    "name": "answer", "surfaceId": "q", "sourceComponentId": "yes_button", "context": {}}}]})
check("the press names the button, so two buttons with one event can be told apart",
      'button "yes_button"' in text, text)
check("a form's fallback line carries its input labels",
      "Your name" in a2ui_block._fallback([{"updateComponents": {"components": [
          {"id": "f", "component": "TextField", "label": "Your name"}]}}]))
text = a2ui_block.incoming_text({"messages": [{"version": "1.0", "error": {
    "code": "UNKNOWN_COMPONENT_TYPE", "surfaceId": "menu", "message": "no such component"}}]})
check("an error from the app reads as one line", "UNKNOWN_COMPONENT_TYPE" in text and "menu" in text, text)
check("a payload with nothing in it is empty text", a2ui_block.incoming_text({"messages": [{"x": 1}]}) == "")
check("so is a missing payload", a2ui_block.incoming_text(None) == "")

# --- the showSurface tool: checked, then out through the queue ---------------------------
import threading  # noqa: E402
import time  # noqa: E402
from modules.function_registry import FunctionRegistry  # noqa: E402
from modules.thread_controller import ThreadController  # noqa: E402
from server.xmtp_http_bridge import send_request  # noqa: E402

tc = ThreadController()
registry = FunctionRegistry(tc)
ChatController(service="claude-code", thread_controller=tc, function_registry=registry)   # keeps what was sent
sent = []


def fake_daemon(url, path, body):
    sent.append((path, body))
    return {"id": "x" * 64}, None


tc.register_handler("FunctionRegistry", registry.receive_Message_FunctionRegistryr)
tc.register_handler("ChatController", lambda m: None)
tc.register_handler("SocketIO", lambda m: tc.add_message(send_request(m, call=fake_daemon)) if m.get("send") else None)
tc.start()
main = profiles.resolve_profile("dm_owner", "owner", "dm")
plain = profiles.resolve_profile("dm_guest", "guest", "dm")


def in_run(args, conv, profile):
    box = []
    t = threading.Thread(target=lambda: box.append(registry.call("showSurface", args, conversation_id=conv, profile=profile)))
    t.start()
    t.join(10)
    return box[0] if box else (None, "the call did not return")


names = lambda p: {d["name"] for d in registry.declarations(p)}
check("a profile with a2ui = true is offered showSurface", "showSurface" in names(main), names(main))
check("a profile without it is not", "showSurface" not in names(plain), names(plain))
note = prompts.chat_note(main, tools=["showSurface"])
check("it is told about surfaces and which tool gives the lesson",
      "showSurface" in note and "surfaceLesson" in note and len(note) < 4000, note[:300])
a2ui_block.write_skill()
ok, lesson = registry.call("surfaceLesson", {}, conversation_id="dm_owner", profile=main)
check("surfaceLesson gives the lesson of the profile's catalog", ok and "Button(" in lesson and len(lesson) > 5000, len(lesson))
check("and nothing to a profile without a2ui",
      registry.call("surfaceLesson", {}, conversation_id="dm_guest", profile=plain)[0] is False)
check("a profile without a2ui is told nothing of it", "Surfaces:" not in prompts.chat_note(plain, tools=["showSurface"]))

ok, text = in_run({"surface": BARE}, "dm_owner", main)
check("a good surface is sent, with no send budget needed",
      ok is True and text.startswith("Surface sent to this chat."), text)
body = sent[-1][1] if sent else {}
check("it left as one a2ui message with its fallback",
      sent and sent[-1][0] == "/send" and body.get("contentType") == "a2ui" and body.get("conversationId") == "dm_owner"
      and "createSurface" in body["a2ui"]["messages"][0] and "Pick one" in body.get("fallback", ""), sent[-1:])
check("the history keeps a line for it",
      any("surface menu" in str(m.get("content")) for m in tc.get_chat_history("dm_owner", limit=5)))
before = len(sent)
ok, text = in_run({"surface": BAD.replace("<a2ui>", "").replace("</a2ui>", "")}, "dm_owner", main)
check("a bad surface is not sent and the tool says why",
      ok is False and "WalletSigner" in text and "Call showSurface again" in text and len(sent) == before, text)
ok, text = in_run({"surface": BARE}, "dm_guest", plain)
check("a profile without a2ui = true cannot send one", ok is False and "may not send surfaces" in text, text)

print(f"\n{'ALL OK' if not failures else str(len(failures)) + ' FAILED'}")
sys.exit(1 if failures else 0)
