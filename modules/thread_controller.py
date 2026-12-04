import json
import time
import queue
import threading
from typing import List, Dict, Any, Callable
import logging

from models.conversation_db import ConversationDB
from modules.thread_joins import get_group
from modules import transcripts, sending, admin_turn
from modules import a2ui_block

from utils.message_logger import log_message_flow, truncate_message

STACK_MAX_WAIT = 60      # a chat that never goes quiet still gets its turn after this (s)
TOOL_ANSWER_WAIT = 120   # a tool call whose answer never comes stops holding its chat after this (s)
NO_ANSWER_TOOLS = ('reset_chat', 'dontReply')   # calls the function registry never answers

class ThreadController:
    def __init__(self, max_continuous_non_user_messages=50):
        self.message_queue = queue.Queue()
        self.handlers: Dict[str, Callable] = {}
        self.db_lock = threading.Lock()
        self.address = ''
        self.conversation_db = ConversationDB()
        self.continuous_non_user_messages = 0
        self.max_continuous_non_user_messages = max_continuous_non_user_messages
        self.queue_locked = False
        
        # Map to track continuous non-user messages per conversation
        self.conversation_message_counters = {}

        # Stacking: when did the last stackable message of each conversation arrive
        self._last_arrival = {}

        # The hold. Messages on their way to the model wait here (message, when it
        # came) while a model runs or their chat is not quiet yet; everything else is
        # passed on as its turn comes. Only the worker touches _held and _open_calls.
        self._held = []
        self._busy = 0                  # model runs going on (chat_controller counts them)
        self._busy_lock = threading.Lock()
        self._open_calls = {}           # conversation -> [tool calls not answered yet, since when]
        self._silenced = set()          # chats whose model's next answer is stored, not sent

        logging.info("ThreadController initialized")

    def add_message(self, message: Dict[str, Any]):
        """Add a message to the processing queue"""
        conversation_id = message.get('conversationId')

        logging.info(f"Adding message to thread controller: {conversation_id}")
        sender_id = message.get('senderInboxId', 'unknown')
        content_preview = truncate_message(message.get('content'))
        log_message_flow("ChatController", "ThreadController", "add_message", sender_id, content_preview)

        # Skip messages without conversation context
        if not conversation_id:
            logging.warning("Skipping message without conversation ID")
            return

        # Addressed to one handler (`target`): a tool's message on its way to Send, or
        # Send's outcome on its way back to the function registry. Queued as it is.
        if message.get('target'):
            self.message_queue.put(message)
            return

        # Track continuous non-user messages per conversation (rate limiting)
        # Skip rate limiting for Proactive messages from the ProactiveSystem
        is_proactive = message['role'] == 'Proactive' or message.get('source') == 'ProactiveSystem'

        # An admin wake-up is written by gpette, not by a person: it counts.
        if message['role'] == 'user' and not admin_turn.is_wake(message):
            logging.info(f"Message from user in conversation {conversation_id}")
            if conversation_id in self.conversation_message_counters:
                self.conversation_message_counters[conversation_id] = 0
        elif not is_proactive:
            logging.info(f"Non-user message in conversation {conversation_id}")
            if conversation_id not in self.conversation_message_counters:
                self.conversation_message_counters[conversation_id] = 0

            self.conversation_message_counters[conversation_id] += 1

            # Check if we should skip this message due to too many non-user messages
            if self.conversation_message_counters[conversation_id] >= self.max_continuous_non_user_messages:
                logging.warning(f"Too many continuous non-user messages in conversation {conversation_id}")
                admin_turn.done(message)
                return

        # Guard: never queue empty assistant messages to XMTP. A tool call often
        # has no text and must still reach FunctionRegistry (SocketIO skips it).
        if message.get('role') == 'assistant' and not message.get('tool_calls'):
            content = message.get('content', {})
            value = content.get('value', '') if isinstance(content, dict) else str(content)
            if not value or not value.strip():
                logging.warning(f"Blocking empty assistant message from queue: conversation={conversation_id}")
                return

        if self._stackable(message):
            self._last_arrival[conversation_id] = time.monotonic()

        if (message.get('role') == 'assistant' and message.get('source') == 'ChatController'
                and not message.get('tool_calls')):
            with self._busy_lock:
                if conversation_id in self._silenced:
                    self._silenced.discard(conversation_id)
                    message['silent'] = True

        # Add message to queue
        logging.info(f"Adding message to queue: conversation={conversation_id}, role={message.get('role')}")
        content_preview = truncate_message(message.get('content'))
        log_message_flow("ThreadController", "MessageQueue", "queue_message", conversation_id, content_preview)
        self.message_queue.put(message)

    def add_system_message(self, content: str, conversation_id=None):
        """Add a system message to the queue"""
        if not conversation_id:
            # Skip messages without conversation context
            logging.warning("Skipping system message without conversation ID")
            return
            
        system_message = {
            "role": "system",
            'address': self.address,
            "timestamp": int(time.time()),
            "content": {"type": "text", "value": content},
            "tool_calls": None,
            "token_count": None,
            "source": "system",
            "conversationId": conversation_id,
            "senderInboxId": self.address
        }
        
        logging.info(f"Adding system message to queue for conversation: {conversation_id}")
        self.message_queue.put(system_message)

    def store_message(self, message: Dict[str, Any]):
        """Store a message in the database"""
        try:
            logging.info(f"Storing message in database: conversation={message.get('conversationId')}, role={message.get('role')}")
            self.conversation_db.store_message(message)
        except Exception as e:
            logging.error(f"Error storing message: {e}")
        transcripts.record(message, message.get('kind'))

    def model_busy(self, busy: bool):
        """The chat controller says a model run began (True) or ended (False). While
        one is going on, the messages for the model wait."""
        with self._busy_lock:
            self._busy = max(0, self._busy + (1 if busy else -1))
            if not busy:
                self._silenced.clear()      # a run that ended with no answer leaves no mark behind

    def silence(self, conversation_id):
        """The `silent` tool: the next answer of this chat's model is kept in the
        history and not sent."""
        with self._busy_lock:
            self._silenced.add(conversation_id)

    @staticmethod
    def _for_model(message):
        """A message on its way to the model: a person's, a timer fire, a tool's answer."""
        return (message.get('role') in ('user', 'Proactive', 'tool')
                and message.get('source') != 'ChatController')

    def register_handler(self, handler_name: str, handler: Callable):
        """Register a handler function for message processing"""
        logging.info(f"Registering handler: {handler_name}")
        self.handlers[handler_name] = handler

    def register_address(self, address: str):
        """Register the AI's address"""
        self.address = address
        logging.info(f"Registered AI address: {address}")

    def get_address(self):
        """Get the AI's address"""
        return self.address

    def process_message(self, message: Dict[str, Any]):
        """Process a message from the queue"""
        conversation_id = message.get('conversationId')
        logging.info(f"Processing message: conversation={conversation_id}, role={message.get('role')}")

        # Addressed to one handler: only that one gets it. What it carries is kept in
        # the history by whoever acts on it (a sent message is stored once it left).
        target = message.get('target')
        if target:
            handler = self.handlers.get(target)
            if handler is None:
                logging.error(f"No handler '{target}' for a message addressed to it")
                return
            try:
                handler(message)
            except Exception as e:
                logging.error(f"Error in handler {target}: {e}")
            return

        # A natural prompt starts a turn and sets its budget of sends (modules/sending.py):
        # a timer fire, a person's message(s) or an admin wake-up, each stacked one counted.
        # A tool's answer is not one and adds nothing.
        stacked = len(message.get('batch') or [])
        if message.get('role') == 'Proactive':
            sending.start_turn(conversation_id, stacked + 1)     # the fire + what rode along
        elif (message.get('role') == 'user'
                and message.get('source', 'SocketIO') in ('SocketIO', admin_turn.SOURCE)
                and message.get('contentType') != 'readReceipt'):
            sending.start_turn(conversation_id, stacked or 1)
        if message.get('role') in ('Proactive', 'user'):
            a2ui_block.start_turn(conversation_id)                  # refused surfaces count per turn
        for m in (message.get('batch') or [message]):
            admin_turn.done(m)              # its turn begins: the same person may ask again

        # Store the message in the database (skip Proactive triggers and read receipts - they're ephemeral;
        # a stacked batch was stored message by message already)
        if message.get('role') != 'Proactive' and message.get('contentType') != 'readReceipt'                 and not message.get('batch'):
            try:
                self.store_message(message)
            except Exception as e:
                logging.error(f"Error storing message: {e}")
        
        # Check for reset_chat function call (backward compatibility)
        message_source = message.get('source', 'unknown')
        self._note_tool_calls(message)
        
        # Check for reset_chat in tool_calls (OpenAI standard)
        if message_source == 'ChatController' and message.get('tool_calls'):
            tool_calls = message['tool_calls']
            if isinstance(tool_calls, str):
                try:
                    tool_calls = json.loads(tool_calls)
                except:
                    logging.error(f"Error parsing tool_calls: {tool_calls}")
            
            if isinstance(tool_calls, list):
                for tool_call in tool_calls:
                    if tool_call.get('function', {}).get('name') == 'reset_chat':
                        logging.info(f"Handling reset_chat tool call for conversation: {conversation_id}")
                        self.handle_reset_chat(conversation_id)
                        return  # Skip sending reset message to handlers

        # Send the message to all registered handlers except the source
        for handler_name, handler in self.handlers.items():
            if handler_name != message_source:  # Skip if handler name matches message source
                if handler_name == 'SocketIO' and message_source in (
                        'FunctionRegistry', sending.SOURCE,
                        admin_turn.SOURCE):
                    continue        # a tool result or a wake-up is for the model, never for the chat

                if message.get('role') == 'Proactive' and handler_name == 'SocketIO':
                    continue

                if message.get('silent') and handler_name == 'SocketIO':
                    logging.info(f"Silent answer kept, not sent: conversation={conversation_id}")
                    continue

                if message_source == 'ChatController' and message.get('tool_calls') and handler_name == 'SocketIO':
                    tool_calls = message['tool_calls']
                    if len(tool_calls) > 0:
                     continue        

                # logging.info(f"Sending message to handler: {handler_name}")
                try:
                    # print(f"Sending message to handler: {handler_name} with handler {handler}")
                    handler(message)
                except Exception as e:
                    logging.error(f"Error in handler {handler_name}: {e}")

    def get_chat_history(self, conversation_id: str, limit: int = 50) -> List[Dict[str, Any]]:
        """Get the chat history for a specific conversation"""
        if not conversation_id:
            logging.warning("Requested chat history without conversation ID")
            return []

        # Thread joining: load history from all grouped conversation IDs
        conversation_ids = get_group(conversation_id)

        logging.info(f"Getting chat history for conversation: {conversation_id} (group: {conversation_ids})")
        # Get conversation history from the new database
        try:
            history = self.conversation_db.get_conversation_history(conversation_ids, limit=limit)
            logging.info(f"Retrieved {len(history)} messages from history")
            return history
        except Exception as e:
            logging.error(f"Error retrieving chat history: {e}")
            return []

    def handle_reset_chat(self, conversation_id: str = None):
        """Reset a conversation by clearing its history"""
        if not conversation_id:
            logging.warning("Attempted to reset chat without conversation ID")
            return

        logging.info(f"Resetting conversation: {conversation_id}")
        # Clear the conversation history
        try:
            self.conversation_db.reset_conversation(conversation_id)
        except Exception as e:
            logging.error(f"Error resetting conversation: {e}")

        # Reset the continuous message counter for this conversation
        self.conversation_message_counters[conversation_id] = 0
        a2ui_block.forget(conversation_id)

        # Create reset confirmation message
        reset_message = {
            "role": "assistant",
            'address': self.address,
            "timestamp": int(time.time()),
            "content": {"type": "text", "value": "Chat has been reset 🤯"},
            "tool_calls": None,
            "token_count": None,
            "source": "system",
            "conversationId": conversation_id,
            "senderInboxId": self.address
        }
        
        # Store the message but don't add it to the queue
        self.store_message(reset_message)
        
        # Send notification to user via sendMessage handler
        for handler_name, handler in self.handlers.items():
            if handler.__name__ == 'sendMessage':
                logging.info("Sending reset confirmation message")
                try:
                    handler(reset_message)
                except Exception as e:
                    logging.error(f"Error sending reset confirmation: {e}")
                break
    
    # --- stacking --------------------------------------------------------------------
    # A person's messages are not answered one by one. When a chat's turn comes, the
    # worker waits until that chat has been quiet for `stack_secs` (the profile's, else
    # [server] stack_secs; each new message restarts the wait), then takes every later
    # message of the same chat out of the queue and answers them in ONE turn. Messages
    # that arrive during the run wait in the queue for the next turn, as before.
    # A chat is one conversation id, and a group seen by one of several inboxes has its
    # own id per inbox (modules/inboxes.py), so a batch is always one chat for one bot.
    #
    # A timer fire of the same chat joins the stack too (since 2026-11-20): a person's
    # messages, admin wake-ups and a timer fire all call the same profile to
    # action, so whatever is waiting when the chat's turn comes is ONE run. The fire
    # carries the others (`batch`) and runs on the timer path. Same profile is given,
    # in a DM and in a group alike: a chat has one profile (a group is matched by its
    # own id, never by who writes), a timer runs only as its chat's profile, and a
    # wake-up for another profile is dropped from the stack (chat_controller). Not a
    # skip_session timer (it runs with no chat behind it). A second fire of the chat
    # rides along like any other waiting message.

    @staticmethod
    def _timer_fire(message):
        """A timer fire that can share its turn with the chat's waiting messages."""
        if message.get('role') != 'Proactive' or message.get('batch') or not message.get('conversationId'):
            return False
        timer = (message.get('proactive_context') or {}).get('timer') or {}
        return bool(timer) and not timer.get('skip_session')

    @staticmethod
    def _stackable(message):
        """A person's text message (not a file, a receipt, a tool result or a timer),
        or an admin wake-up: both wait for the chat's turn and are answered together."""
        if message.get('batch') or not message.get('conversationId') or message.get('role') != 'user':
            return False
        if admin_turn.is_wake(message):
            return True
        return (bool(message.get('senderInboxId'))
                and message.get('contentType') in (None, '', 'text')
                and message.get('source', 'SocketIO') == 'SocketIO')

    def _quiet(self, conversation_id, since):
        """True when the chat has been quiet for its stack_secs, or has waited long enough."""
        from config import Config
        from modules import profiles
        secs = profiles.setting(conversation_id, 'stack_secs', getattr(Config, 'STACK_SECS', 0))
        if secs <= 0:
            return True
        now = time.monotonic()
        return self._last_arrival.get(conversation_id, 0) + secs <= now or now - since >= STACK_MAX_WAIT

    def _note_tool_calls(self, message):
        """The model asked for tools: its chat waits for their answers (see _waits_for_tool)."""
        if message.get('source') != 'ChatController' or not message.get('tool_calls'):
            return
        calls = message['tool_calls']
        if isinstance(calls, str):
            try:
                calls = json.loads(calls)
            except Exception:
                return
        if not isinstance(calls, list):
            return
        n = sum(1 for c in calls if (c.get('function') or {}).get('name') not in NO_ANSWER_TOOLS)
        if n:
            self._open_calls[message.get('conversationId')] = [n, time.monotonic()]

    def _waits_for_tool(self, message):
        """True when this message must wait because its chat's model asked for a tool
        and the answer is not back: the answer goes to the model first. A profile can
        switch this off with `tool_answer_hold = 0` (a model that takes them in any order)."""
        conv = message.get('conversationId')
        entry = self._open_calls.get(conv)
        if not entry:
            return False
        if time.monotonic() - entry[1] >= TOOL_ANSWER_WAIT:
            del self._open_calls[conv]
            return False
        if message.get('role') == 'tool':
            return False
        from config import Config
        from modules import profiles
        return profiles.setting(conv, 'tool_answer_hold', getattr(Config, 'TOOL_ANSWER_HOLD', 1)) > 0

    def _next_turn(self):
        """The next message for the model, taken out of the hold with what shares its
        turn, or None when the model is running or nothing is ready."""
        with self._busy_lock:
            if self._busy:
                return None
        for i, (message, since) in enumerate(self._held):
            if self._waits_for_tool(message):
                continue
            conv = message.get('conversationId')
            if self._only_reactions(conv):
                continue
            if self._stackable(message) and not self._quiet(conv, since):
                return None
            del self._held[i]
            if message.get('role') == 'tool' and conv in self._open_calls:
                self._open_calls[conv][0] -= 1
                if self._open_calls[conv][0] <= 0:
                    del self._open_calls[conv]
            if self._stackable(message) or self._timer_fire(message):
                return self._stack(message, since)
            return message
        return None

    # --- held reactions ----------------------------------------------------------------
    # With `hold_reactions = 1` (the profile's, else [server]) a reaction alone does not
    # start a turn: while everything a chat has waiting is reactions, the chat is skipped.
    # They stay in the hold and go with that chat's next message or timer fire, which
    # take every waiting message of the chat (_take_stack). They live in memory only:
    # a restart drops the ones not delivered yet.

    def _only_reactions(self, conversation_id):
        """True when this chat holds reactions and nothing else, and its profile holds them."""
        waiting = [m for m, _ in self._held if m.get('conversationId') == conversation_id]
        if not waiting or not all(m.get('isReaction') for m in waiting):
            return False
        from config import Config
        from modules import profiles
        return profiles.setting(conversation_id, 'hold_reactions', getattr(Config, 'HOLD_REACTIONS', 0)) > 0

    def _take_stack(self, first, first_since=None):
        """(timer fire or None, messages): `first` plus every later message of its chat
        that can share the turn, taken out of the hold in order. The first timer fire
        carries the turn; a later one is one of the messages. Stops at the chat's first
        message that cannot share a turn (a file), so the chat's order is kept. A held
        reaction that came before `first` goes before it (arrival order)."""
        conv = first.get('conversationId')
        timer = first if self._timer_fire(first) else None
        before = []
        batch = [] if timer else [first]
        keep = []
        blocked = False
        for entry in self._held:
            m = entry[0]
            if not blocked and m.get('conversationId') == conv:
                if self._stackable(m):
                    if m.get('isReaction') and first_since is not None and entry[1] < first_since:
                        before.append(m)
                    else:
                        batch.append(m)
                    continue
                if self._timer_fire(m):
                    if timer is None:
                        timer = m
                    else:
                        batch.append(m)
                    continue
                blocked = True
            keep.append(entry)
        self._held = keep
        return timer, before + batch

    def _stack(self, message, since=None):
        """The message to process: `message` itself, one message carrying the batch,
        or a timer fire carrying the chat's waiting messages."""
        conv = message.get('conversationId')
        timer, batch = self._take_stack(message, since)
        if timer is not None:
            if not batch:
                return timer
            carrier = dict(timer)
            carrier['batch'] = batch
            logging.info(f"Stacked {len(batch)} waiting message(s) onto a timer fire: conversation={conv}")
            return carrier
        return self.as_batch(batch)

    def as_batch(self, batch):
        """One message to process for `batch`: the message itself when it is alone
        (not stored here), else one message carrying all of them (each stored)."""
        if len(batch) == 1:
            return batch[0]
        conv = batch[0].get('conversationId')
        for m in batch:
            self.store_message(m)
        # The turn is the newest person's when a person is in it (their profile, their
        # answer); a stack of wake-ups only stays a wake-up.
        people = [m for m in batch if m.get('senderInboxId')]
        merged = dict((people or batch)[-1])
        merged['batch'] = batch
        logging.info(f"Stacked {len(batch)} messages into one turn: conversation={conv}")
        return merged

    def run(self):
        """Main processing loop for the message queue"""
        logging.info("Starting message processing thread")
        while True:
            try:
                try:
                    # with messages on hold, look again shortly: the model may be free
                    message = self.message_queue.get(timeout=0.1 if self._held else None)
                except queue.Empty:
                    message = None
                while message is not None:      # everything that is waiting, in order
                    logging.info(f"Got message from queue: conversation={message.get('conversationId')}, role={message.get('role')}")
                    if self._for_model(message):
                        self._held.append((message, time.monotonic()))
                    else:
                        self.process_message(message)
                    try:
                        message = self.message_queue.get_nowait()
                    except queue.Empty:
                        message = None
                turn = self._next_turn()
                if turn is not None:
                    self.process_message(turn)
            except Exception as e:
                logging.error(f"Error in message processing loop: {e}")

    def start(self):
        """Start the message processing thread"""
        logging.info("Starting thread controller")
        thread = threading.Thread(target=self.run, daemon=True)
        thread.start()
        logging.info("Thread controller started")
        
    def is_conversation_authenticated(self, conversation_id, inbox_id):
        """Check if a conversation is authenticated for a specific inbox"""
        result = self.conversation_db.is_conversation_authenticated(conversation_id, inbox_id)
        logging.info(f"Conversation authentication check: conversation={conversation_id}, inbox={inbox_id}, result={result}")
        return result
        
    def is_inbox_authenticated(self, inbox_id):
        """Check if an inbox is authenticated"""
        result = self.conversation_db.is_inbox_authenticated(inbox_id)
        logging.info(f"Inbox authentication check: inbox={inbox_id}, result={result}")
        return result
        
    def register_group_member(self, conversation_id, inbox_id, permission_level=0):
        """Register a group member for a conversation"""
        logging.info(f"Registering group member: conversation={conversation_id}, inbox={inbox_id}, permission={permission_level}")
        return self.conversation_db.register_group_member(conversation_id, inbox_id, permission_level)
        
    def get_conversation_participants(self, conversation_id):
        """Get participants for a conversation"""
        logging.info(f"Getting participants for conversation: {conversation_id}")
        return self.conversation_db.get_conversation_participants(conversation_id)