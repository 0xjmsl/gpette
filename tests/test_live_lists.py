"""The lists in gpette.toml that are read again without a restart (modules/profiles.py,
refresh_lists): `members` of a profile that hands out no power, and [plugins.*]. No model,
no daemon.

    python tests/test_live_lists.py

Exit code 1 if any check fails.
"""
import json
import logging
import os
import sys
import tempfile

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
TMP = tempfile.mkdtemp(prefix="gpette_live_")
PATH = os.path.join(TMP, "gpette.toml")
os.environ["GPETTE_CONFIG"] = PATH

PROFILES = {
    "owner": {"members": ["o1"], "admin": True, "gate": "open", "allowed_tools": ["Bash"]},
    "shell": {"members": ["s1"], "gate": "open", "allowed_tools": ["Bash"]},
    "reader": {"members": ["r1"], "gate": "open", "allowed_tools": ["Read"]},
    "inherits": {"members": ["i1"], "gate": "open", "allowed_tools": [], "inherit_user_settings": True},
    "sender": {"members": ["w1"], "gate": "open", "allowed_tools": [], "tools": ["sendMessage"]},
    "behind": {"members": ["b1"], "gate": "password", "allowed_tools": ["Bash"]},
    "club": {"members": ["c1", "c2"], "gate": "open", "allowed_tools": [], "tools": ["silent"], "model": "one"},
    "bound": {"members": ["n1"], "inbox": "alice", "gate": "open", "allowed_tools": [], "tools": ["silent"]},
}
turn = 0


def save(profiles, plugins=None, raw=None):
    """Write the file the way an editor does, with a save time of its own."""
    global turn
    out = [f"[storage]\ndata_dir = {json.dumps(TMP.replace(os.sep, '/'))}"]
    out += ["[claude_code]\nallowed_tools = []\ninherit_user_settings = false", '[llm]\nservice = "claude-code"']
    for name, p in profiles.items():
        out.append(f"[profiles.{name}]\n" + "\n".join(f"{k} = {json.dumps(v)}" for k, v in p.items()))
    for name, p in (plugins or {}).items():
        out.append(f"[plugins.{name}]\n" + "\n".join(f"{k} = {json.dumps(v)}" for k, v in p.items()))
    with open(PATH, "w", encoding="utf-8") as f:
        f.write(raw if raw is not None else "\n\n".join(out))
    turn += 1
    os.utime(PATH, (1_700_000_000 + turn, 1_700_000_000 + turn))


save(PROFILES, {"boxes": {"names": ["a"]}})
import config  # noqa: E402
from config import Config, plugin_settings  # noqa: E402

config.Config.INBOXES = {}
from modules import profiles  # noqa: E402

lines = []


class Keep(logging.Handler):
    def emit(self, record):
        lines.append(record.getMessage())


logging.getLogger().addHandler(Keep())
logging.getLogger().setLevel(logging.INFO)
failures = []


def check(name, ok, detail=""):
    print(("ok   " if ok else "FAIL ") + name + (("  -> " + str(detail)) if detail and not ok else ""))
    if not ok:
        failures.append(name)


def who(sender):
    return profiles.resolve_profile("dm-" + sender, sender, "dm").name


def edit(**members):
    return {n: {**p, "members": members.get(n, p["members"])} for n, p in PROFILES.items()}


check("at the start: a member is matched, a stranger is not", who("c1") == "club" and who("x") == "default")

save(edit(club=["c1", "x"], behind=["b1", "y"]), {"boxes": {"names": ["a", "b"]}})
check("a member added to a profile with no tools counts on the next message", who("x") == "club")
check("a member taken off that profile is out on the next message", who("c2") == "default")
check("a profile behind its own gate is live, whatever tools it has", who("y") == "behind")
check("[plugins.*] is read again", plugin_settings("boxes") == {"names": ["a", "b"]})

for name in ("owner", "shell", "reader", "inherits", "sender"):
    lines.clear()
    save(edit(**{name: PROFILES[name]["members"] + ["evil"]}))
    check(f"a member added to '{name}' waits for a restart, and the log says so",
          who("evil") == "default" and any(f"'{name}' changed" in x for x in lines), lines)

p = edit(owner=["o1", "evil"])
p["owner"].update({"admin": False, "allowed_tools": [], "gate": "password"})
save(p)
check("an edit that makes the owner look harmless does not open its list: the running profile decides",
      who("evil") == "default")

p = edit(club=["c1", "z"])
p["club"]["model"] = "two"
p["new"] = {"members": ["q"], "gate": "open", "allowed_tools": []}
save(p)
check("only the list is taken: another key of the profile waits", who("z") == "club"
      and Config.PROFILES["club"]["model"] == "one")
check("a profile added to the file waits", who("q") == "default" and "new" not in Config.PROFILES)

save(edit(bound=[]))
who("c1")
check("an emptied list of a profile bound to an inbox waits (empty = everyone there)",
      Config.PROFILES["bound"]["members"] == ["n1"])

save(edit(club=["c1", "k"]))
who("c1")
for label, raw in (("does not parse", "[profiles.club\nmembers = ["),
                   ("holds a member that is not text", '[profiles.club]\nmembers = [1]'),
                   ("holds a list that is not one", '[profiles.club]\nmembers = "c1"'),
                   ("is not UTF-8", None)):
    lines.clear()
    save({}, raw=raw or "")
    if raw is None:
        with open(PATH, "wb") as f:
            f.write(b"\xff\xfe\x00bad")
    ok = who("k") == "club" and who("k") == "club"
    check(f"a file that {label} changes nothing, and is said once",
          ok and sum("stay as they were" in x for x in lines) == 1, lines)

os.remove(PATH)
check("a file that is gone changes nothing", who("k") == "club")
save(edit(club=["c1"]))
check("the next good save is taken", who("k") == "default" and who("c1") == "club")

lines.clear()
for _ in range(50):
    who("c1")
check("an unchanged file is not read again", not lines, lines)

save(edit(club=["c1", "t1"]))
prof, why = profiles.profile_for_timer({"conversation_id": "dm-t1", "profile": "club", "owner_inbox": "t1"}, False)
check("a timer sees the live list too", prof is not None and prof.name == "club", why)

print(f"\n{len(failures)} failed" if failures else "\nall passed")
sys.exit(1 if failures else 0)
