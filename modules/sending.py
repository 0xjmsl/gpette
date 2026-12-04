"""Messages a bot sends by itself: to the chat of its turn, to another inbox, or to a
registered group (the `sendMessage` tool and its kin in ./tools).

A tool returns the message as an `Outgoing`. The function registry puts it in the
queue, Send (server/xmtp_http_bridge.py) opens the conversation when it must and sends
it with `_send_one`, and the outcome goes back through the queue to the registry,
which answers the tool call: sent, or not sent and why.

Three things bound it:

- `send = true` on the profile. Off by default; gpette never turns it on.
- A budget per turn. A turn starts from a natural prompt (a timer fire, or one
  or more stacked incoming messages) and gets `[send] per_item` sends for each
  item, `[send] max_per_turn` at most. A tool's answer is not a natural prompt and
  adds nothing. Only a message that was sent uses one up. Every answer says how
  many are left.
- A group must be registered: its id is in some profile's `members`.
"""
import re
import threading

from config import Config
from modules import inboxes

SOURCE = "SendBlock"                      # the `source` a sent message is stored with
_INBOX_RE = re.compile(r"^[0-9a-f]{64}$")

_lock = threading.Lock()
_left = {}                                # the turn's conversation id -> sends left


class Outgoing(dict):
    """What a tool returns when its work is a message to send:
    {kind: 'chat' (the chat of this turn) | 'inbox' | 'group', target, message}, plus
    `to` (a message tag: a reply), `reaction`, `receipt` or `request` for those kinds,
    or `a2ui` (a checked surface, modules/a2ui_block.py; no budget, its own switch).
    The function registry puts it in the queue for Send and answers the call with
    the outcome (modules/function_registry.py)."""


def outgoing(inbox_id="", group_id="", **fields):
    """The Outgoing for a tool: to an inbox, to a group, or (neither given) to the chat
    of the turn. Returns the refusal text when both are given."""
    inbox_id, group_id = str(inbox_id or "").strip(), str(group_id or "").strip()
    if inbox_id and group_id:
        return "Not sent: give inbox_id or group_id, not both."
    kind = "inbox" if inbox_id else "group" if group_id else "chat"
    return Outgoing(kind=kind, target=inbox_id or group_id, **fields)


def what_of(block):
    """How a result line names where a message goes."""
    if block.get('kind') == 'chat':
        return "this chat"
    return f"{'group' if block.get('kind') == 'group' else 'inbox'} {block.get('target')}"


def label_of(block):
    if 'a2ui' in block:
        return 'Surface'
    return ('Transaction receipt' if 'receipt' in block else 'Transaction request' if 'request' in block
            else 'Reaction' if 'reaction' in block else 'Reply' if block.get('to') else 'Message')


# --- reading the block ---------------------------------------------------------------

def _int(name, default):
    try:
        return max(0, int(getattr(Config, name, default)))
    except (TypeError, ValueError):
        return default


def start_turn(conversation_id, items=1):
    """A natural prompt reached its turn: `items` stacked things (messages, a timer
    fire), each worth `[send] per_item`, `[send] max_per_turn` at most."""
    if not conversation_id:
        return
    budget = min(_int('SEND_MAX_PER_TURN', 15), _int('SEND_PER_ITEM', 3) * max(1, int(items or 1)))
    with _lock:
        _left[conversation_id] = budget


def left(conversation_id):
    with _lock:
        return _left.get(conversation_id, 0)


def _use(conversation_id):
    with _lock:
        _left[conversation_id] = max(0, _left.get(conversation_id, 0) - 1)
        return _left[conversation_id]


def _left_line(conversation_id):
    n = left(conversation_id)
    return f"{n} send{'' if n == 1 else 's'} left in this turn."


# --- sending -------------------------------------------------------------------------

def registered_group(group_id):
    """True when some profile lists this group id in its members."""
    key = str(group_id or '').strip().lower()
    if not key:
        return False
    for raw in (Config.PROFILES or {}).values():
        if any(str(m or '').strip().lower() == key for m in (raw.get('members') or [])):
            return True
    return False


def _daemon_for(profile, turn_conversation):
    """(inbox name or None, daemon url) this profile's messages leave through."""
    name = getattr(profile, 'inbox', '') or inboxes.of_conversation(turn_conversation) or None
    url = inboxes.url_of(name) if name else ''
    return name, (url or str(Config.XMTP_DAEMON_URL).rstrip('/'))


def _send_one(block, profile, turn_conversation, call):
    """Send one message. Returns (conversation id, None) or (None, reason)."""
    inbox_name, url = _daemon_for(profile, turn_conversation)
    if block['kind'] == 'inbox':
        target = block['target'].lower().removeprefix('0x')
        if not _INBOX_RE.match(target):
            return None, "that is not an inbox id (64 hex characters)"
        data, why = call(url, '/dm', {'inboxId': target})
        if why:
            return None, why
        conversation = (data or {}).get('conversationId')
        if not conversation:
            return None, "the daemon opened no conversation"
        if inbox_name:
            inboxes.note(conversation, inbox_name)        # replies there leave through this inbox
        xmtp_conversation = conversation
    elif block['kind'] == 'chat':                         # the chat this turn is in
        conversation = turn_conversation
        xmtp_conversation = inboxes.base_conversation(turn_conversation)
    else:
        group = inboxes.base_conversation(block['target'])
        if not registered_group(group):
            return None, "that group is not registered (its id is in no profile's members)"
        conversation = inboxes.group_key(group, inbox_name) if inbox_name else group
        xmtp_conversation = group
    body = {'conversationId': xmtp_conversation, 'content': block.get('message', '')}
    if 'a2ui' in block:
        body = {'conversationId': xmtp_conversation, 'contentType': 'a2ui',
                'a2ui': block['a2ui'], 'fallback': block.get('fallback') or ''}
    elif 'receipt' in block or 'request' in block:
        from modules import money_msgs
        build = money_msgs.receipt_body if 'receipt' in block else money_msgs.request_body
        built, summary = build(block.get('receipt') or block.get('request'))
        if built is None:
            return None, summary
        body = {'conversationId': xmtp_conversation, **built}
        block['message'] = f"({summary})"     # what the chat's history keeps of it
    elif block.get('to'):
        from modules import msg_tags
        reference, why = msg_tags.resolve(xmtp_conversation, block['to'])
        if why:
            return None, why
        body['reference'] = reference
        if 'reaction' in block:
            body.update(contentType='reaction', content=block['reaction'])
            # what the chat's history keeps of it
            block['message'] = f"(reaction {block['reaction']} to {msg_tags.describe(xmtp_conversation, reference)})"
        else:
            body['contentType'] = 'reply'
    data, why = call(url, '/send', body)
    if why:
        return None, why
    if body.get('contentType') not in ('reaction', 'a2ui'):
        from modules import msg_tags
        msg_tags.remember(xmtp_conversation, (data or {}).get('id'), block.get('message', ''))
    return conversation, None
