import json
import datetime
import logging
import threading
import time
from modules.thread_controller import ThreadController
from modules.function_registry import FunctionRegistry
from models.claudeCodeService import ClaudeCodeService
from utils.message_logger import log_message_flow, truncate_message
import os
from modules.prompts import default_system_prompt, chat_note
from modules.context_compactor import compact as compact_context
from modules.thread_joins import get_group
from config import Config
from models.conversation_db import ConversationDB
from modules import sender_names
from memory.manager import MemoryManager
from modules.profiles import resolve_profile, profile_for_conversation, profile_for_timer, register_outreach
from modules import group_pace, sending, admin_turn

# For a profile with `no_reply_token` on: an answer that is exactly this sends nothing back.
NO_REPLY_TOKEN = "[NO_REPLY]"


def is_no_reply_text(text) -> bool:
    """The no-reply token alone, or on its own last non-empty line."""
    if not isinstance(text, str):
        return False
    tokens = (NO_REPLY_TOKEN, NO_REPLY_TOKEN.strip("[]"))
    if text.strip().strip("`*\"' .").upper() in tokens:
        return True
    lines = [l for l in text.strip().splitlines() if l.strip()]
    return bool(lines) and lines[-1].strip().strip("`*\"' .").upper() in tokens


class ChatController:
    def __init__(self, service="lmstudio", thread_controller: ThreadController = None, function_registry: FunctionRegistry = None):
        self.thread_controller = thread_controller
        self.function_registry = function_registry
        self.service = self._create_service(service)
        self._profile_services = {}    # (provider, model) -> service, for profiles that name one
        self._conversation_db = ConversationDB()
        self._memory = MemoryManager() if Config.MEMORY_ENABLED else None
        if function_registry is not None:       # a message a tool sent is kept in its chat's history
            function_registry.on_sent = self._store_sent

    def _service_for(self, profile):
        """The LLM service a profile runs on. No `provider` = the active service
        (the one /api/config can switch). A named provider gets its own instance,
        built on first use and kept; `model` is set on it for API providers.
        Claude Code is one instance only (it owns claude_sessions.json); its
        model, like the rest of its environment, rides on the profile."""
        provider = profile.provider if profile else None
        if not provider:
            return self.service
        if provider == "claude-code":
            if isinstance(self.service, ClaudeCodeService):
                return self.service
            key = ("claude-code", "")
        else:
            key = (provider, profile.model or "")
        svc = self._profile_services.get(key)
        if svc is None:
            svc = self._create_service(provider)
            if profile.model and provider != "claude-code" and hasattr(svc, "model"):
                svc.model = profile.model
            self._profile_services[key] = svc
        return svc

    def _tools_for(self, profile):
        """Tool declarations (OpenAI format) this profile may call."""
        tools = self.function_registry.get_function_declarations_for_tools(profile)
        return tools

    def _create_service(self, service):
        # Provider SDKs are imported on first use, so only the ones you use need installing.
        if service == "gemini":
            from models.geminiService import GeminiService
            return GeminiService()
        elif service == "ollama":
            from models.ollamaService import OllamaService
            return OllamaService()
        elif service == "lmstudio":
            from models.lmStudioService import LMStudioService
            return LMStudioService()
        elif service == "claude":
            from models.claudeService import ClaudeService
            return ClaudeService()
        elif service == "openai":
            from models.openAIService import OpenAIService
            return OpenAIService()
        elif service == "claude-code":
            return ClaudeCodeService()

        raise ValueError(f"Unknown LLM service: '{service}'. Valid options: gemini, ollama, lmstudio, claude, openai, claude-code")

    def get_chat_history(self, mode=None):
        return self.thread_controller.get_chat_history(mode)

    def get_system_prompt(self, profile=None) -> str:
        # API engines. (Claude Code ignores this prompt; it gets the same note
        # appended in claudeCodeService._run_claude.)
        offered = [t.get("function", {}).get("name") for t in (self._tools_for(profile) or [])]
        blocks = (chat_note(profile, tools=offered, no_reply=self._no_reply_on(profile))
                  if profile is not None else "")
        if profile is not None and profile.system_prompt:
            return f"{profile.system_prompt}\n\n{blocks}\n"
        base_prompt = default_system_prompt()  # fresh each call: it carries the current time
        return f"{base_prompt}\n{blocks}\n" if blocks else f"{base_prompt}\n"

    def _resolve_sender_name(self, inbox_id):
        """Resolve a sender's display name, using DB cache first, then live resolution."""
        if not inbox_id:
            return None, None

        # Check DB cache
        cached = self._conversation_db.get_resolved_contact(inbox_id)
        if cached:
            return cached.get('display_name'), cached.get('resolution_source')

        # Get eth address from DB if available
        eth_address = self._conversation_db.get_participant_address(inbox_id)

        # Live resolution (a plug-in, or a short inbox id). Only real names are cached.
        name, source = sender_names.resolve(inbox_id, address=eth_address)
        if source != 'fallback':
            self._conversation_db.store_resolved_contact(inbox_id, eth_address, name, source)
        return name, source

    def _prepare_messages_with_sender_context(self, message, conversation_history, system_prompt, conversation_id, is_group):
        """
        Enrich messages with sender identity for the LLM.
        - Group chats: prefix each user message with 'sendername: '
        - 1:1 chats: add resolved name to system prompt
        """
        enhanced_prompt = system_prompt

        if is_group:
            # Collect unique participant names for system prompt context
            participant_names = set()

            # Prefix history messages
            for msg in conversation_history:
                if msg.get('role') == 'user' and msg.get('senderInboxId'):
                    sender_name, _ = self._resolve_sender_name(msg['senderInboxId'])
                    if sender_name:
                        participant_names.add(sender_name)
                        content = msg.get('content')
                        if isinstance(content, dict) and content.get('type') == 'text':
                            content['value'] = f"{sender_name}: {content['value']}"

            # Prefix current message (a stacked batch carries its own per-line names)
            sender_inbox = message.get('senderInboxId')
            if sender_inbox and not message.get('prefixed'):
                sender_name, _ = self._resolve_sender_name(sender_inbox)
                if sender_name:
                    participant_names.add(sender_name)
                    content = message.get('content')
                    if isinstance(content, dict) and content.get('type') == 'text':
                        content['value'] = f"{sender_name}: {content['value']}"

            if participant_names:
                names_list = ', '.join(sorted(participant_names))
                enhanced_prompt += (
                    f"\n---\nGROUP CONVERSATION\n"
                    f"Participants: {names_list}\n"
                    f"Each user message is prefixed with the sender's name followed by a colon. "
                    f"Address users by their name when responding.\n---\n"
                )
        else:
            # 1:1 conversation - resolve the user's name for system prompt
            sender_inbox = message.get('senderInboxId')
            if sender_inbox:
                checked = sender_names.checked_line(sender_inbox)
                if checked:
                    message['senderChecked'] = checked      # for Claude Code (no system prompt)
                    enhanced_prompt += f"\n---\n{checked}\n---\n"
                sender_name, source = self._resolve_sender_name(sender_inbox)
                if sender_name and source != 'fallback':
                    message['senderName'] = sender_name     # for Claude Code (no system prompt)
                    enhanced_prompt += (
                        f"\n---\nThe user's resolved name is: {sender_name} (source: {source}). "
                        f"If the user asks to be called something else, use that name instead.\n---\n"
                    )

        return enhanced_prompt

    # def get_functions_list(self, mode) -> str:
    #     try:
    #         functions_with_descriptions = self.function_registry.get_functions_with_descriptions(mode)
    #         parsed_functions = json.loads(functions_with_descriptions)
    #         return "\n".join(
    #             [f"- {func.get('functionName', 'Unknown')}: {func.get('description', 'No description')}"
    #              for func in parsed_functions]
    #         )
    #     except json.JSONDecodeError:
    #         return "Error: Unable to parse function descriptions. Advice to tell Admin to check functions"
    #     except Exception as e:
    #         return f"Error: Unable to parse function descriptions. {e}"
        
    def receive_Message_ChatController(self, message: dict):
        """A message for the model. The turn (its preparation and the model's run) goes
        on a thread of its own, so the queue keeps moving; the thread controller is told
        when it begins and ends, and holds the next messages for the model meanwhile."""
        self.thread_controller.model_busy(True)
        threading.Thread(target=self._run_turn, args=(message,), daemon=True).start()

    def _run_turn(self, message: dict):
        try:
            self._turn(message)
        except Exception:
            logging.exception("ChatController: a turn failed")
        finally:
            self.thread_controller.model_busy(False)

    def _turn(self, message: dict):
        conversation_id = message.get("conversationId")

        # Check for Proactive trigger
        if message.get("role") == "Proactive":
            return self._handle_proactive_message(message)

        try:

            sender_id = message.get('senderInboxId', 'unknown')
            content_preview = truncate_message(message.get('content'))
            log_message_flow("CLIENT", "ChatController", "user_message", sender_id, content_preview)
            # Classification rides on the envelope (set by xmtp_daemon, carried
            # through standardize_message) — no DB lookup on the hot path.
            is_group = message.get("kind") == "group"
            # Which environment answers: a human message is matched by group id,
            # then sender; a tool result (no sender) reuses its conversation's profile.
            if message.get("role") == "user" and message.get("senderInboxId"):
                profile = resolve_profile(conversation_id, message.get("senderInboxId"), message.get("kind"))
            else:
                profile = profile_for_conversation(conversation_id, message.get("kind"), self._conversation_db)
            # Admin wake-ups are only for the profile they were meant for, and
            # only while it may still be woken (the config can change under a running gpette).
            if not self._wake_ups_ok(message, profile):
                log_message_flow("ChatController", "SYSTEM", "admin_turn_dropped", conversation_id,
                                 f"a wake-up reached profile {profile.name}, which it was not meant for: dropped")
                return None
            service = self._service_for(profile)
            conversation_history = self.thread_controller.get_chat_history(
                conversation_id, limit=Config.COMPACTION_AFTER + 20)
            # Exclude the current user input from history — it is passed separately
            # to send_message(). A stacked batch (thread_controller) is N stored messages.
            batch = message.get("batch") or []
            drop = max(len(batch), 1)
            conversation_history = conversation_history[:-drop] if conversation_history else []
            if batch:
                self._merge_batch(message, batch, is_group)
            if is_group and message.get("role") == "user":
                self._append_text(message, group_pace.note(conversation_id, self._quiet_way(profile)))

            # The saved summary always applies; a fold (a model call) never runs mid tool loop.
            conversation_history, context_note = compact_context(
                conversation_history, service, conversation_id, self._conversation_db,
                fold=message.get("role") != "tool", profile=profile, incoming=message)
            system_prompt = self.get_system_prompt(profile)
            if context_note:
                system_prompt = system_prompt + context_note
                message['contextNote'] = context_note   # for Claude Code (no system prompt)

            # Enrich with sender identity (group prefixes or 1:1 name in system prompt)
            system_prompt = self._prepare_messages_with_sender_context(
                message, conversation_history, system_prompt, conversation_id, is_group
            )

            # Memory search — inject relevant past context
            if self._memory and message.get("role") != "tool":
                query = message.get("content")
                if isinstance(query, dict):
                    query = query.get("value", "")
                memory_context = self._memory.search(query, conversation_id)
                if memory_context:
                    system_prompt += memory_context

            # Get function declarations in OpenAI tools format (the profile's subset)
            tools = self._tools_for(profile)

            # Send message to service with tools declarations
            service_response = service.send_message(
                message,
                conversation_history,
                system_prompt,
                json.dumps(tools) if tools else None,
                is_group=is_group,
                profile=profile,
            )
            if self._nothing_to_send(service_response, profile, conversation_id, "turn"):
                return None
            # A group answer: a bot that posted there less than
            # group_reply_secs ago is held back (its tools already ran).
            if is_group and not service_response.get("tool_calls") and                     not self._group_may_send(conversation_id, service_response.get("content"), "group_turn"):
                return None
            now = datetime.datetime.now()
            timestamp = int(now.timestamp() * 1000)
            final_response = {
                "role": "assistant",
                'address': self.thread_controller.get_address(),
                "content": service_response.get("content"),
                "timestamp": timestamp,
                "conversationId": service_response.get("conversationId"),
                "tool_calls": service_response.get("tool_calls"),
                "token_count": service_response.get("token_count"),
                "source": "ChatController"
            }
            # Memory indexing — store this interaction for future recall
            if self._memory:
                self._memory.index_conversation(conversation_id, conversation_history + [message, final_response])

            return self.thread_controller.add_message(final_response)
        except Exception as e:
            log_message_flow("ChatController", "SYSTEM", "error", None, str(e))
            return self.thread_controller.add_message(self.system_message("error", "Error sending message 😤"))

    def system_message(self, type: str, msg: str):
        current_time = int(time.time())
        return {
            "role": "system",
            'address': self.thread_controller.get_address(),
            "timestamp": current_time,
            "content": {"type": type, "value": msg},
            "tool_calls": None,
            "source": "ChatController"
        }

    def get_current_service(self):
        return self.service.__class__.__name__

    def change_service(self, new_service: str):
        try:
            del self.service
            self.service = self._create_service(new_service)
            return self.system_message("message", f"Service changed to {new_service}")
        except Exception as e:
            log_message_flow("ChatController", "SYSTEM", "service_change_error", None, str(e))
            return self.system_message("error", f"Error changing service to {new_service}")

    def _handle_proactive_message(self, message: dict):
        """Handle proactive system trigger (model-agnostic).

        Builds a tool-call + tool-return pair, stores to DB, then sends to
        whichever model is active. Each model's send_message() handles its
        own format conversion internally.
        """
        conversation_id = message.get("conversationId")
        proactive_context = message.get("proactive_context", {})

        try:
            timer_data = proactive_context.get('timer')
            if not timer_data:
                log_message_flow("ChatController", "SYSTEM", "warning", conversation_id, "Proactive message without timer data, ignoring")
                return None

            # A fire runs as what the timer says: its profile, its inbox, its
            # conversation. Timer fires have no envelope, so kind comes from the DB
            # (the conversation row was committed by an earlier real message).
            # A timer whose profile is missing, gone from the config, or no longer
            # the profile of that chat does not run. There is no fallback.
            is_group = self._conversation_db.is_group_conversation(conversation_id)
            profile, refused = profile_for_timer({**timer_data, "conversation_id": conversation_id}, is_group)
            # What was waiting in this chat when the fire's turn came (thread_controller
            # stacking): a person's messages and admin wake-ups, answered in this run.
            extras = message.get("batch") or []
            if profile is None:
                log_message_flow("ChatController", "SYSTEM", "timer_refused", conversation_id,
                                 f"timer={timer_data.get('timer_id')} did not fire: {refused}")
                return self._answer_alone(extras)   # the fire is refused, the messages are not
            extras = [m for m in extras if not admin_turn.is_wake(m)
                      or (m.get("adminProfile") == profile.name and profile.admin)]
            # Another fire of this chat that was waiting too: it rides along when it
            # would run as this same profile.
            extras = [m for m in extras if not self._is_fire(m)
                      or self._same_profile_fire(m, conversation_id, is_group, profile)]
            # A person in a one-to-one chat is named as waiting for an answer.
            people = [] if is_group else [m for m in extras
                                          if not admin_turn.is_wake(m) and not self._is_fire(m)]

            skip_session = bool(timer_data.get('skip_session', False))
            tool_name = "timer_fired"
            log_message_flow("ProactiveSystem", "ChatController", "timer_trigger", conversation_id,
                             f"timer={timer_data.get('timer_id')} profile={profile.name} skip_session={skip_session}")

            context_text = self._format_timer_context(timer_data)
            if is_group:
                context_text += "\n\n" + group_pace.note(conversation_id, self._quiet_way(profile))

            now = datetime.datetime.now()
            ts_ms = int(now.timestamp() * 1000)
            call_id = f"call_proactive_{int(now.timestamp())}"

            # 1. Fake assistant message that "made" the tool call
            fake_assistant = {
                "role": "assistant",
                "content": {"type": "text", "value": ""},
                "timestamp": ts_ms,
                "conversationId": conversation_id,
                "tool_calls": [{"id": call_id, "type": "function", "function": {"name": tool_name, "arguments": "{}"}}],
                "source": "ProactiveSystem"
            }

            # 2. Tool return carrying the context/instructions
            tool_return = {
                "role": "tool",
                "content": context_text,
                "tool_call_id": call_id,
                "timestamp": ts_ms + 1,
                "conversationId": conversation_id,
                "source": "ProactiveSystem"
            }

            # Store both directly (bypass ThreadController to avoid SocketIO dispatch / FunctionRegistry execution)
            self._conversation_db.store_message(fake_assistant)
            self._conversation_db.store_message(tool_return)
            stored = 0                          # what this turn adds to the history after the fire
            for i, m in enumerate(extras):
                if self._is_fire(m):                # stored as the first fire is: a call and its return
                    other_id = f"{call_id}_{i}"
                    self._conversation_db.store_message({
                        **fake_assistant, "timestamp": ts_ms + 2 + 2 * i,
                        "tool_calls": [{"id": other_id, "type": "function",
                                        "function": {"name": tool_name, "arguments": "{}"}}]})
                    self._conversation_db.store_message({
                        **tool_return, "timestamp": ts_ms + 3 + 2 * i, "tool_call_id": other_id,
                        "content": self._format_timer_context(m["proactive_context"]["timer"])})
                    stored += 2
                else:
                    self.thread_controller.store_message(m)
                    stored += 1

            service = self._service_for(profile)

            # Build system prompt
            system_prompt = self.get_system_prompt(profile)

            # Get conversation history (skip if skip_session)
            if skip_session:
                conversation_history = []
            else:
                conversation_history = self.thread_controller.get_chat_history(
                    conversation_id, limit=Config.COMPACTION_AFTER + 20)
                drop = 1 + stored               # this turn's input is passed separately
                conversation_history = conversation_history[:-drop] if conversation_history else []
                conversation_history, context_note = compact_context(
                    conversation_history, service, conversation_id, self._conversation_db,
                    profile=profile, incoming=tool_return)
                if context_note:
                    system_prompt = system_prompt + context_note
                    tool_return['contextNote'] = context_note   # for Claude Code (no system prompt)

            # The stored fire stays the timer's own text; the model gets it with the
            # waiting messages under it.
            if extras:
                tool_return = {**tool_return,
                               "content": context_text + self._waiting_text(extras, people, is_group)}

            # Get function declarations so the LLM can use tools in its response
            tools = self._tools_for(profile)

            # Call LLM — each model handles skip_session internally
            service_response = service.send_message(
                tool_return,
                conversation_history,
                system_prompt,
                json.dumps(tools) if tools else None,
                skip_session=skip_session,
                is_group=is_group,
                profile=profile,
            )

            if self._nothing_to_send(service_response, profile, conversation_id,
                                     f"timer={timer_data.get('timer_id')}"):
                return None
            if is_group and not self._group_may_send(conversation_id, service_response.get("content"), "timer"):
                return None

            ts_response = int(datetime.datetime.now().timestamp() * 1000)
            final_response = {
                "role": "assistant",
                "address": self.thread_controller.get_address(),
                "content": service_response.get("content"),
                "timestamp": ts_response,
                "conversationId": conversation_id,
                "tool_calls": service_response.get("tool_calls"),
                "token_count": service_response.get("token_count"),
                "source": "ChatController"
            }

            # Thread joins: broadcast to all conversations in the group
            group = get_group(conversation_id)
            if len(group) > 1:
                for conv_id in group:
                    msg = dict(final_response)
                    msg["conversationId"] = conv_id
                    self.thread_controller.add_message(msg)
                return

            return self.thread_controller.add_message(final_response)

        except Exception as e:
            log_message_flow("ChatController", "SYSTEM", "proactive_error", None, str(e))
            return None

    @staticmethod
    def _wake_ups_ok(message, profile):
        """False when this turn is nothing but admin wake-ups that are not for
        `profile`. Wake-ups for another profile inside a stack are taken out of it."""
        def ok(m):
            return not admin_turn.is_wake(m) or (m.get("adminProfile") == profile.name and profile.admin)
        batch = message.get("batch")
        if not batch:
            return ok(message)
        kept = [m for m in batch if ok(m)]
        if not kept:
            return False
        if len(kept) != len(batch):
            message["batch"] = kept
        return True

    def _store_sent(self, conversation_id, block, profile=None):
        """Keep a sent message in its own chat's history, so whoever answers there
        later sees what was said. A first message to someone puts them on the inbox
        list for the sender's public profile and makes their folder. Returns text to
        add to the result line ('' = none)."""
        made = ""
        if block.get("kind") == "inbox":
            self._conversation_db.commit_conversation(conversation_id, "dm")
            if profile is not None:
                made = register_outreach(profile, block.get("target"))
        self.thread_controller.store_message({
            "role": "assistant",
            "address": self.thread_controller.get_address(),
            "conversationId": conversation_id,
            "content": {"type": "text", "value": block.get("message", "")},
            "timestamp": int(datetime.datetime.now().timestamp() * 1000),
            "source": sending.SOURCE,
        })
        return made

    def _group_may_send(self, conversation_id, content, what):
        """True (and the post is counted) when a group answer goes out."""
        if not group_pace.allowed(conversation_id):
            log_message_flow("ChatController", "SYSTEM", f"{what}_held", conversation_id,
                             "posted here less than group_reply_secs ago: answer not sent")
            return False
        group_pace.mark(conversation_id)
        return True

    def _answer_alone(self, extras):
        """Messages that were stacked onto a timer fire that did not run: they get
        their own turn, as if the fire had not been there."""
        if not extras:
            return None
        fires = [m for m in extras if self._is_fire(m)]
        if fires:                           # a waiting fire carries the rest, as it would have
            carrier = dict(fires[0])
            carrier["batch"] = [m for m in extras if m is not fires[0]]
            return self._handle_proactive_message(carrier)
        message = self.thread_controller.as_batch(extras)
        if len(extras) == 1:
            self.thread_controller.store_message(message)
        return self._turn(message)

    @staticmethod
    def _is_fire(message):
        return message.get("role") == "Proactive"

    def _same_profile_fire(self, fire, conversation_id, is_group, profile):
        """True when a second timer fire of the chat would run as `profile`."""
        timer = (fire.get("proactive_context") or {}).get("timer") or {}
        other, refused = profile_for_timer({**timer, "conversation_id": conversation_id}, is_group)
        if other is None or other.name != profile.name:
            log_message_flow("ChatController", "SYSTEM", "timer_refused", conversation_id,
                             f"timer={timer.get('timer_id')} did not ride along: "
                             f"{refused or 'another profile'}")
            return False
        return True

    def _waiting_text(self, extras, people, is_group=False):
        """What is added under a timer fire's text when messages of the same chat
        were waiting: each one, in order (in a group, with its sender's name), and
        what that means for the answer."""
        lines = []
        for m in extras:
            if self._is_fire(m):
                lines.append("Another timer fired: "
                             + self._format_timer_context(m["proactive_context"]["timer"]))
                continue
            c = m.get("content")
            text = c.get("value", "") if isinstance(c, dict) else str(c or "")
            if is_group and not admin_turn.is_wake(m):
                name, _ = self._resolve_sender_name(m.get("senderInboxId"))
                text = f"{name or 'someone'}: {text}"
            lines.append(text)
        text = ("\n\nAlso waiting in this chat when the timer fired. Handle these in this same "
                "turn, after or along with the timer's work:\n" + "\n".join(lines))
        if people:
            text += "\n\nA person wrote: end this turn with your answer to them."
        return text

    def _merge_batch(self, message, batch, is_group):
        """Several messages of one chat answered in one turn: one text, in order.
        In a group each line starts with its sender's name."""
        lines = []
        for m in batch:
            c = m.get("content")
            text = c.get("value", "") if isinstance(c, dict) else str(c or "")
            if is_group:
                name, _ = self._resolve_sender_name(m.get("senderInboxId"))
                text = f"{name or 'someone'}: {text}"
            lines.append(text)
        message["content"] = {"type": "text", "value": "\n".join(lines)}
        message["prefixed"] = is_group

    @staticmethod
    def _append_text(message, line):
        c = message.get("content")
        if isinstance(c, dict) and c.get("type") == "text":
            message["content"] = {**c, "value": f"{c.get('value', '')}\n\n{line}"}

    def _no_reply_on(self, profile):
        """The profile's [NO_REPLY] switch (`no_reply_token`). Not written = on only
        for a Claude Code profile that cannot be given the `silent` tool."""
        if getattr(profile, 'no_reply_token', None) is not None:
            return bool(profile.no_reply_token)
        service = self._service_for(profile)
        return isinstance(service, ClaudeCodeService) and not service.loads_tool_server(profile)

    def _quiet_way(self, profile):
        """How this profile stays silent, for the line a group turn gets ('' = no way)."""
        service = self._service_for(profile)
        if isinstance(service, ClaudeCodeService):
            from server import tool_server
            has_tool = service.loads_tool_server(profile) and \
                'silent' in tool_server.tool_names(profile, self.function_registry)
        else:
            has_tool = any(t.get("function", {}).get("name") == 'silent' for t in (self._tools_for(profile) or []))
        if has_tool:
            return "call the silent tool"
        return f"answer exactly {NO_REPLY_TOKEN}" if self._no_reply_on(profile) else ""

    def _nothing_to_send(self, service_response, profile, conversation_id, what) -> bool:
        """The one check on a model's answer, where it arrives: True when it sends
        nothing. An empty answer (no text, no tool call) never goes out. With the
        profile's [NO_REPLY] switch on, neither does the token alone or on its own
        last line (a closing note before it is meant for nobody)."""
        if service_response.get("tool_calls"):
            return False
        content = service_response.get("content")
        text = content.get("value") if isinstance(content, dict) else content
        if not str(text or "").strip():
            log_message_flow("ChatController", "SYSTEM", "empty_answer", conversation_id, f"{what}: nothing sent")
            return True
        if self._no_reply_on(profile) and is_no_reply_text(text):
            log_message_flow("ChatController", "SYSTEM", "no_reply", conversation_id,
                             f"{what}: answered {NO_REPLY_TOKEN}, nothing sent")
            return True
        return False

    def _format_timer_context(self, timer: dict) -> str:
        """Format a timer's data into prompt text for the AI"""
        description = timer.get('description', 'Timer')
        instructions = timer.get('instructions', '')
        timer_type = timer.get('timer_type', 'one_shot')

        recurring_note = " (Recurring timer, will fire again automatically.)" if timer_type == 'recurring' else ""

        return f"Timer fired: {description}. Instructions: {instructions}{recurring_note}"