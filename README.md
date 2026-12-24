# gpette

gpette is a chat bot server for XMTP. People message the bot from any XMTP app. gpette passes each message to a language model and sends the answer back.

It runs next to [xmtp_daemon](https://github.com/0xjmsl/xmtp_daemon). The daemon holds the bot's XMTP identity and talks to the network. gpette holds the conversations, the rules and the model calls. They talk over plain HTTP on the same machine.

```
XMTP network <-> xmtp_daemon --POST /api/xmtp/incoming--> gpette --> LLM
                             <--------POST /send---------
```

One bot, an owner/public split of one identity, several bots on one machine, several inboxes behind one gpette, mixed models, a team of bots that takes turns: see [SETUPS.md](SETUPS.md).

> **What this is.** This is the small server we run our own XMTP bots on, shared as it is. It does what we need and stays simple: one process, SQLite, a config file. There are far more capable agent frameworks and bot tools out there; if you need scale, orchestration or a polished product, start with those. If you want something you can read in an afternoon and bend to your own setup, this may fit.

## Quick start

You need Python 3.11 or newer and a running xmtp_daemon.

```
pip install -r requirements.txt
cp gpette.example.toml gpette.toml      # then edit it (Windows: copy gpette.example.toml gpette.toml)
python main.py
```

Start the daemon with its webhook pointing at gpette:

```
XMTP_WEBHOOK_URL=http://127.0.0.1:4849 ./xmtp_daemon
```

Use the port from `[server] port`. Set `[daemon] url` to the daemon's own address (default `http://127.0.0.1:3100`). Then send the bot's address a DM.

All settings live in `gpette.toml`. `GPETTE_CONFIG=/path/to/file.toml` points at another file. Relative paths in it are relative to the file. API keys never go in it: they come from environment variables.

## Providers

Pick one with `[llm] provider`. A profile can pick another.

| Provider | What it needs |
|---|---|
| `claude-code` | The Claude Code CLI (`claude`) on PATH, signed in. |
| `claude` | `ANTHROPIC_API_KEY`, `pip install anthropic` |
| `openai` | `OPENAI_API_KEY`, `pip install openai` |
| `gemini` | `GEMINI_API_KEY`, `pip install google-genai` |
| `lmstudio` | LM Studio serving at `[llm] lmstudio_host`. It must be up when gpette starts. |
| `ollama` | Ollama at `[llm] ollama_host`, `pip install ollama` |

Models are set in `[llm.models]`.

API providers get a system prompt. The default is a short built-in text (`modules/prompts.py`). Set `[llm] system_prompt_file`, or `system_prompt` in a profile, to use your own.

## Claude Code and sessions

With `claude-code`, gpette runs the `claude` CLI in a working folder (`[claude_code] workdir`; on Windows write paths in `gpette.toml` with forward slashes, `C:/Users/me/bot`: a backslash is a TOML escape and stops gpette at start). The `CLAUDE.md` in that folder is the bot's personality and rules. `allowed_tools` decides what it may do there (default: read only). ⚠ Scope every tool to the folder: `Read(./**)`, not `Read`. A bare `Read`, `Glob` or `Grep` is allowed on **any path** the user running gpette can read (checked with `--permission-mode dontAsk`, Claude Code 2.1, 2026-11-16), so a bot anyone can talk to could be asked to read files outside its folder.

Each conversation gets its own Claude Code session. gpette saves the session id and passes `--resume` on the next message, so the bot remembers the chat. A new session starts with the summary of the earlier conversation, if there is one, and the latest 10 messages.

A session grows with every message, and a big session makes every turn slower and dearer. So gpette cuts it (`[compaction.claude_code]`): after each run it reads how many tokens the session holds. From 300,000 on, one short call checks each new message, and a new subject cuts. From 400,000 on, the next message cuts. A cut folds gpette's own log of the chat into the running summary (up to 1,000 words) and drops the session. Both calls are one-shot `claude` runs on Sonnet with no session and no tools, on the same login as the bot. If the summary call fails nothing is cut, and the next message tries again. `/compact` cuts at any size and answers with what it did. Timer fires follow the same rules.

`[sessions] routing = "shared"` makes every DM resume one single session instead. A profile can choose this too.

`routing = "per_account"` keeps one session per person instead of per chat: the same person writing from two inboxes (or two chats) continues one conversation. Who a person is comes from `[sessions] owner_resolver`, a module with `owner_for(inbox_id) -> str | None` (for example the account an inbox belongs to). Without one, each inbox is its own person. Groups always keep one session per group.

`sessions = "fresh"` (on a profile, or as `routing`) resumes nothing: every turn is a new session that starts the way any new session does, with the summary and the latest chat messages. Use it for bots whose instructions (the workdir's `CLAUDE.md`) change while they run: Claude Code reads `CLAUDE.md` only when a session starts, so a resumed session keeps following the old one. Memory then lives in the chat history and in whatever files the bot keeps.

A user can start over by sending `/reset`, `reset conversation`, `fresh start` or `new session`: the session and the summary are dropped, and nothing earlier is carried over.

## Profiles

A profile gives some people or groups their own environment: provider, model, folder, tools, prompt, session routing and gate. Declare it as `[profiles.<name>]` with a `members` list of inbox ids and group conversation ids.

A DM is matched by its sender's inbox id. A group is matched by its own id only, never by who writes in it: a group gets a profile when you list its id in `members`, so the owner speaking in some other group does not bring the owner's folder and tools there. Anything unmatched uses the top-level settings. Every key is optional. See the end of `gpette.example.toml` for the full list. Most `members` lists can be edited while gpette runs ([Gotchas](#gotchas)).

`privacy` (on by default) makes a bot refuse to reveal file paths, user names and machine or config details. Set `privacy = false` only on a profile that answers just its owner, who may be told where their own files are; with it on, a private assistant refuses its own user.

With [several inboxes](#several-inboxes), `inbox = "<name>"` binds a profile to one of them: it answers only what arrives at that inbox, and speaks through it.

## Several inboxes

One gpette can sit behind several XMTP inboxes, each with its own name and picture in people's chat lists: a team of bots, one brain. Run one xmtp_daemon per inbox (xmtp_daemon README § Several inboxes; each its own folder and port, all with the same `XMTP_WEBHOOK_URL`), then list them and bind a profile to each:

```toml
[inboxes.alice]
url = "http://127.0.0.1:3111"       # alice's daemon

[inboxes.bob]
url = "http://127.0.0.1:3112"

[profiles.alice]
inbox = "alice"                     # answers what arrives at alice, speaks as alice
workdir = "./profiles/alice"

[profiles.bob]
inbox = "bob"
members = ["<your inbox id>"]       # optional: bob answers only you
workdir = "./profiles/bob"
```

That is all. You never write an inbox id: gpette asks each daemon for its own (`/health`) and logs it at start (`inbox 'alice': http://127.0.0.1:3111 = 4f2a…`).

How a message finds its way:

- **It arrives.** The daemon says which inbox received it. Only the profiles bound to that inbox are tried, a group by its id and a DM by its sender; a bound profile with no `members` answers everyone who writes to that inbox. Profiles with no `inbox` are tried after them, then the default. So you can write to alice and to bob from the same account and get two different bots, in two different chats.
- **It leaves.** A reply goes out through the inbox its chat belongs to. gpette learns that from the first message it gets in the chat, or from the timer that fires there, and keeps it in `<data_dir>/conversation_inboxes.json`. A chat it knows nothing about goes out through `[daemon] url`.
- **Several of your inboxes in one group** is fine: inside gpette each inbox has its own copy of the group, with the id `<group id>@<inbox name>` (its own history, session, profile and timers; list the plain group id in `members`), and each answer leaves through its own inbox. Pace them with `group_reply_secs` ([Group chats](#group-chats)).
- **A bot that reports to you on a timer:** a timer can only be set in a chat gpette has received a message in. Write one word to the bot first, find the chat with `timer.py conversations`, then set the timer there with the bound profile (`timer.py set … --conv <id> --profile alice --owner <your inbox id>`). Each fire goes out as alice. (The daemon's `POST /dm` opens a chat from the bot's side, but gpette does not know that chat until a message arrives in it.)

gpette refuses to start if a profile names an inbox that is not under `[inboxes]`, or an inbox has no `url`. A config with no `[inboxes]` works exactly as before. The admin panel lists each inbox and its id. `tests/test_inboxes.py` checks all of the above with fake daemons, no model and no XMTP.

## The menu and errors

A profile with `menu = true` gets `/menu`: a message of buttons (Status, Model, Session, Timers, Errors, Help). Apps that know the `coinbase.com/actions` content type show buttons; any other app shows a numbered list, and typing the number works the same. It runs before the model, so it answers while the model is over its limit. Session has "Compact now" and "New session", the same as typing `/compact` and `/reset`. Shortcuts: `/status`, `/model <name>` (`/model default` goes back to the config), `/compact`, `/reset`. A model picked here, and paused timers, are kept in `<data_dir>/menu_state.json` and survive a restart. On other profiles `/menu` is ordinary text. If the menu itself fails, that press is dropped and you get a message with the error; the conversation keeps working.

`admin = true` means one thing: other profiles may wake this one (the `askMain` tool, [Asking the main](#asking-the-main-askmain)). It gives no tools and no folder; those stay whatever the profile says. A profile names the one it hands to with `admin_profile = "<name>"`. gpette refuses to start if that profile does not exist or does not have `admin = true`, and checks again at every use, so a config changed under a running gpette answers with an error instead of breaking. A config written before `menu` existed, with only `admin = true`, keeps its menu and logs a warning at start until `menu` is written.

When a Claude Code run fails, the reason is sorted (limit, overloaded, auth, timeout, session, other) and answered per profile with `on_error`: `describe` sends the reason and the model (the default for admin profiles), `generic` sends `error_reply` ("I'm not available right now…" unless you set your own; `[claude_code] error_reply` sets it for every profile). A timer fire reports a failure once, stays quiet while it repeats, and says "back" when a run works again. Only a missing session is dropped and retried fresh; a limit or a login error keeps the session.

A message gpette crashes on is dropped, not retried: the webhook answers the daemon `422` and logs the traceback (`handler failed, DROPPED`), so one bad message never holds the ones behind it.

## Group chats

A group that is in no profile runs in its own empty folder under `[claude_code] group_workdir`, with no tools at all. Set `[claude_code] groups = "default"` to give every such group the top-level folder and tools instead (still one session per group), or `groups = "none"` to not answer such groups at all. With `[inboxes]`, `[inboxes.<name>] groups = ...` sets it for the groups that write to that inbox, so one bot can ignore new groups while another talks in them. **Who answers when no profile matched** can be said outright with `nothing_matched`, in `[daemon]` or per inbox in `[inboxes.<name>]`: `nothing_matched = ""` answers nobody (silence, no receipt, nothing stored), and `nothing_matched = "<profile>"` hands them to that profile, behind that profile's own gate (a password gate there makes a guest profile). It covers DMs. Add `nothing_matched_groups = true` to cover groups no profile lists too; without it such a group follows `groups`. A profile bound to an inbox with no `members` still means "everyone who DMs this inbox", and reaches groups only with `nothing_matched_groups = true` on that inbox. In groups, each message is prefixed with the sender's name so the model knows who spoke. List a group in a profile to give it more.

Sender names are looked up on [PublicOS](https://publicos.dev) by default: an XMTP inbox that belongs to a PublicOS account shows as that account's display name, read with two calls to the public RPC (no key, no account). Senders without one show as a short inbox id. Point `[senders] resolver` at your own module (`resolve(inbox_id, address=None)` returning a name or `None`) to use another directory, or set it to `""` to turn lookup off; `[senders] rpc` and `mr_anchor` change where the built-in lookup reads. Before a DM the model is also told what the server found: which account lists the sender's inbox as one of its own, or that no account does, so it can tell a checked identity from a claimed one (a listing can only be written by the account itself). A resolver of your own joins by also defining `lookup(inbox_id)` returning `(account, name)`, `("", "")` for an inbox nobody lists, or `None` when it cannot say.

**A bot does not have to answer in a group.** Every group turn ends with a line telling the bot whether it may post now and how to stay silent: the `silent` tool when its profile lists it, else `[NO_REPLY]` when that switch is on ([Staying silent](#staying-silent)). List `silent` in the `tools` of a profile that talks in groups, or it has no way to say nothing. **`group_reply_secs`** (`[server]`, or per profile) lets a bot post in a group at most once per that many seconds (0, the default, = no limit). A bot that may not post is still run when new messages arrive, so it can read and act with its tools; only its answer is held back, and the turn's line says until when. The time of each post is kept in `<data_dir>/group_posts.json`. A DM always gets its answer.

## Stacking: several messages, one turn

People often send many short messages instead of one long one. gpette answers them together: when a chat's turn comes, it waits until the chat has been quiet for **`stack_secs`** (`[server]`, default 5; a profile may set its own, 0 = no wait), each new message restarting the wait, and then hands every waiting message of that chat to the bot as one turn (in a group, each line starts with its sender's name). A message that arrives while the bot is running waits for the next turn. A file is never stacked and keeps its place in the chat's order. **A run does not hold the queue:** the model runs on a thread of its own, one run at a time, and meanwhile everything that is not on its way to the model keeps moving (an answer going out, a message a tool sends, a tool's outcome coming back). `tests/test_stacking.py` checks it without a model.

**A timer fire joins the stack.** A person's messages, admin wake-ups and a timer fire of the same chat all call the same profile to action, so whatever is waiting when that chat's turn comes is one run, whichever of them is first in the queue. The run is the timer's: the bot gets the timer's text with the waiting messages listed under it. In a one-to-one chat, when a person's message is among them the bot is told that a person is waiting for an answer; in a group each waiting line carries its sender's name. A second fire of the same chat rides along in the same run, listed under the first with its own text. A group stacks the same way as a DM, because a chat has one profile: a group is matched by its own id and never by who writes, a timer runs only as its chat's profile, and a wake-up meant for another profile is dropped from the stack. One case stays apart: a `skip_session` timer, which runs with no chat behind it. If the fire is refused (its profile is gone or no longer that chat's), the messages still get their turn.

## Gates

A gate decides who gets answered. Set `[gate] kind`:

- `open`: everyone is answered. This is the default.
- `password`: a stranger's first DM must be exactly `[gate] password`. The bot answers `welcome` and lets them in. At most `new_people_per_day` new people get in per day. Other messages from strangers are dropped. A group is answered when one of its members is already in.
- `none`: no one is answered. Useful on a profile whose people another gpette serves.
- a dotted module path: your own gate (see AGENTS.md).

`messages_per_person_per_day` caps every gate. 0 means no cap.

## Transcripts: memory a read-only bot can search

`transcripts = true` (in `[claude_code]` or on a profile) writes every user and bot message to `<workdir>/conversations/<person>/<YYYY-MM>.md`, where `<person>` is the session owner (with `per_account`, the person; else the chat). A bot that can only Read / Glob / Grep can then look up what someone said long ago, even after a session reset. Each run gets deny rules for every other person's folder, so one person's bot cannot read another's transcript (`tests/scenarios/transcripts.toml`: found in her own, not in his, a direct read of his file denied).

## Filter: who this gpette answers

`[filter]` runs before the gate: an ordered list of `answer` / `ignore` rules, first match wins, `default` when none matches. A rule lists `inboxes` and `accounts` (the sender of a DM; accounts need the `owner_resolver`) and `groups` (a group chat, by its id). An ignored message gets no reply and no read receipt.

Its main use: **one inbox, two machines.** XMTP lets one inbox run several installations, and each receives every message. Give each gpette rules for the people it serves (for example the owner's machine answers the owner's inboxes, the public one ignores them), so exactly one replies. `tests/scenarios/filter_rules.toml` and `split_*.toml` show it.

## Writing first: the sending tools

A bot normally only answers. A profile with `send = true` can also send a message in the middle of its turn, with the `sendMessage` tool:

| Call | Where it goes |
|---|---|
| `sendMessage(message)` | the chat being answered: the bot answers first and carries on with work the person need not wait for |
| `sendMessage(message, inbox_id=...)` | that person; a conversation with them is opened if there is none |
| `sendMessage(message, group_id=...)` | that group |

The call is answered with one outcome: `Message sent to inbox <id>. 2 sends left in this turn.`, or `Message NOT sent to inbox <id>: <why>`.

**Every message leaves the same way.** A tool never talks to the daemon. The tool hands the message to the function registry, which puts it in gpette's one queue; the queue hands it to Send (`server/xmtp_http_bridge.py`), which opens the conversation when it must, sends, and puts the outcome back in the queue; the registry matches it to the waiting call by an id and answers it. A Claude Code run calls the tool while it is running and waits for that answer (150 seconds at most). An API or local model ended its turn with the tool call, so the outcome is queued as the tool's answer and the model is called again.

- **Off unless you write `send = true`** on a profile. gpette never turns it on. It works on every engine. A profile without it is not offered the sending tools.
- **A budget per turn.** A turn starts from a timer fire, from a person's messages or from an admin wake-up. It gets `[send] per_item` sends (default 3) for each of them, counting every stacked message, and never more than `[send] max_per_turn` (default 15). A tool's answer is not a new start and adds nothing. Only a message that was sent uses one up.
- **A group must be registered**: its id is in some profile's `members`. An inbox needs nothing: the daemon opens the DM (`POST /dm`).
- The sent message is kept in that chat's history. With `[inboxes]` the message leaves through the profile's inbox.

`tests/test_send_tool.py` checks the road, the budget and both kinds of call with a fake daemon; `tests/scenarios/tools_claude_code.toml` and `tools_local_model.toml` run it with a real model.

### The people a bot writes to: public profiles

When a bot writes to someone first, their answer should not land in the bot's own folder with its tools. Give the bot a second, public profile and name it:

```toml
[profiles.bot_main]
members = ["<your inbox id>"]
send = true
public_profile = "bot_public"

[profiles.bot_public]
workdir = "./public"                # a parent folder
per_inbox = true                    # each person gets ./public/<their inbox id>/
allowed_tools = ["Read", "Glob", "Grep"]
knowledge = "./knowledge"           # a folder every run may also read
gate = "password"                   # strangers who know the password get the same profile

[daemon]
nothing_matched = "bot_public"
```

- **Writing first registers them.** The first `sendMessage` to an inbox puts it on the bot's inbox list (a table in the conversation store) for the `public_profile`, makes its folder, and tells the model: `New public folder created for inbox <id>.` When that person answers, the public profile takes it, with no password. Someone already in a profile of the config is never put on the list.
- **One folder per person.** With `per_inbox = true` each person's run happens inside `<workdir>/<their inbox id>/`. gpette limits every file tool to that folder (`Read` becomes `Read(./**)`, and so on), because a tool written without a scope works on any path, the next person's folder included. So the bot can keep notes about the person it talks to (`Write`, `Edit`) and cannot read or write anyone else's. The profile's instructions are one file for everyone, `<workdir>/CLAUDE.md`, which the runs cannot open or change. `knowledge` is a folder all of them may read and none may write.
- **gpette only ever puts someone in a profile that holds no power.** A `public_profile` must be `per_inbox`, set its own `allowed_tools` from the file tools only (`Read`, `Glob`, `Grep`, `Write`, `Edit`, `MultiEdit`, `NotebookEdit`; no shell, no `"*"`), and have no `admin`, `send`, `menu` or `inherit_user_settings`. gpette refuses to start otherwise, and checks again at every message, so a row written into the table by hand, or a profile changed while it runs, gives nobody more than that. A profile with tools is only ever given by writing an inbox id into `members` yourself.

`tests/test_public_profiles.py` checks the rules; `tests/scenarios/public_profile.toml` checks the fence with a real model (haiku, a few cents): a note written and read back, the knowledge folder read and not written, the next person's folder neither read nor written.

## Reactions and replies: message tags

Every message a bot receives starts with a short tag, `m:` plus the first six hex characters of its XMTP id (`modules/msg_tags.py`):

```
[m:3fa9c1] how's it going?
[m:7b20aa, reply to m:3fa9c1 "how's it going?"] fine, you?
[m:9c01de] [reaction 🫡 added to m:3fa9c1 "how's it going?"]
```

A reaction arrives as a line of text and starts a turn like a message; the bot may stay silent. With a tag a `send = true` profile can point at a message:

- **Reply:** `sendMessage(message, reply_to="m:3fa9c1")` is delivered as a reply to that message.
- **React:** `react(to="m:3fa9c1", emoji="🫡")`. A reaction is not an answer: the turn goes on after it.

Both take `inbox_id` or `group_id` for a message of another chat. A tag only resolves in the chat it came from. Tags are kept in memory, the last 500 messages per chat; after a restart older ones no longer resolve and the model is told so. Needs an xmtp_daemon with reactions and replies. `tests/test_msg_tags.py`.

The model is told that tags belong on the messages it receives and never in its own answer. Some models copy one anyway now and then.

## Money messages: receipts and requests

Two kinds of XMTP message carry money matters, and wallet apps show both as cards:

- a **transaction receipt** (`xmtp.org/transactionReference`): "this transaction happened, here is its hash", with what the sender says about it;
- a **transaction request** (`xmtp.org/walletSendCalls`): "please sign and send this", shown with a pay button.

**Receiving.** Each arrives as one line of text, tagged like any message:

```
[m:41c0aa] [transaction receipt: 100 OX, transaction 0x3a34…, network 4489, from 0x10eA… to 0xADb1…. This is what the sender states; look the transaction up by its hash before relying on it]
[m:41c0ab] [transaction request on chain 0x1189: pay 25 OX to 0x10eA… (token contract 0x…), note "coffee". Nothing was paid: this asks the receiver to approve it in their wallet]
```

A receipt is the sender's word: gpette reads no chain, so a bot that acts on a payment checks the transaction itself. For a request that is a token transfer, the amount and the payee are read from the call, not from the label beside it.

**Sending.** Two tools, for a profile with `send = true`. With no `inbox_id` and no `group_id` they go to the chat being answered:

```
sendReceipt(tx_hash, amount="100", token="OX", payer="<address>", payee="<address>", inbox_id="<inbox id>")
sendRequest(amount="25", pay_to="<the address that gets paid>", token="OX", note="coffee", inbox_id="<inbox id>")
```

- A receipt needs only the hash. `amount`, `payer` and `payee` go together or not at all (apps that read receipts strictly refuse half-filled details).
- A request is one token transfer to `pay_to`. It moves nothing: the person approves it in their own wallet, or does not.
- gpette does not pay. The bot's own tools make a payment; the receipt only tells the other side about it.
- `[money]` in the config gives what a call leaves out: `network` (chain id, default 4489), `token` (`OX`), `decimals` (18) and `token_address`, the token's contract, which a request needs.

Needs an xmtp_daemon that knows both content types. Code: `modules/money_msgs.py`. Tests: `tests/test_money_msgs.py`.

## Asking the main: `askMain`

A public profile talks to people and holds no power. When something needs the profile that does, its model writes what is wanted in a note in its own folder and calls the `askMain` tool. The call carries nothing. gpette then puts one fixed sentence in the queue of the profile named by `admin_profile`, in that profile's own chat:

```
Admin turn asked by the public profile of inbox <id>.
This server looked that inbox up on PublicOS: the account <name> (<address>) lists it as one of its own inboxes. ...
Read <that person's folder> and decide.
```

The middle line is the server's own lookup of that inbox (which account lists it, or that none does); it is left out when the resolver cannot look inboxes up. Nothing the person or the asking model wrote is in the message. What the main reads is the folder, where the public profile keeps its notes. The asking model is told `Your main was asked` and then answers the person as usual.

```toml
[profiles.bot_main]
members = ["<your inbox id>"]
admin = true                        # other profiles may wake this one; it grants nothing else

[profiles.bot_public]
admin_profile = "bot_main"          # whom its askMain wakes
admin_inbox = "<your inbox id>"     # and for whom: the main is woken in its DM with this inbox
tools = ["askMain"]                 # a Claude Code profile is given the tools it lists
```

- **It waits its turn and stacks.** The wake-up is a message in the queue like any other. When that chat's turn comes, everything waiting for it (the owner's own messages, requests from other people) is answered in one turn, one line each. Each stacked item is worth `[send] per_item` sends. The main's final answer goes to its own chat, so its owner sees it.
- **Notes are the model's own words.** Before a request is accepted gpette reads the asking folder: a file that shares `[admin_turn] copy_words` words in a row (default 6, 0 = off) with a message a person wrote in that chat refuses the request, and the model is told which file to rewrite. What a stranger typed never reaches the main word for word. `conversations/` (gpette's own transcripts) is not read.
- **Daily caps.** `[admin_turn] per_inbox_per_day` requests from one person (default 15) and `per_day` to one main (default 50); 0 = no limit. A profile can set its own: `admin_turns_per_inbox_per_day` on the asking profile, `admin_turns_per_day` on the main. One inbox can have its own number in `[admin_turn.inboxes]`. A request from someone whose earlier one still waits joins it and is not counted.
- **The two pointers decide everything; nothing is guessed.** `admin_profile` says which profile is woken, `admin_inbox` says for which inbox: the wake-up goes to the main's DM with exactly that inbox. If that DM does not exist yet, gpette opens it through the daemon (`POST /dm`), so it works before anyone has written. `admin_inbox` must be one of the main's `members`.
- **The link is checked at start and at each use.** If `admin_profile` names a profile that is gone or has no `admin = true`, or `admin_inbox` is missing or not one of its members, the tool answers `[ADMIN_MISCONFIGURED_ERROR]`: the model is told to note the request and answer the person plainly.
- A refused request (the link, a copied note, a cap) is the tool's answer, with the reason, on every engine. A wake-up counts toward the limit of 50 messages in a row without a person.

`tests/test_admin_turn.py` checks the copy check and the tool with no model.

## Interfaces the app draws: `showSurface`

**Experimental.** A profile with `a2ui = true` can show an interface instead of plain words: buttons, a form with fields and pickers, a list, a card. It is [A2UI](https://a2ui.org), an open format: the bot describes the interface by picking components from a catalog, and the person's app draws them with its own widgets. The bot never sends code. It needs an app that draws the `publicos.dev/a2ui` content type; any other app shows one fallback line.

```bash
pip install a2ui-agent-sdk
```

```toml
[profiles.me]
a2ui = true
tools = ["showSurface", "surfaceLesson"]   # a Claude Code profile is given the tools it lists
```

How a turn goes:

1. **The lesson.** At start gpette writes `<data_dir>/a2ui/SKILL.md` from the installed SDK: the notation (A2UI Express) and every component and function of the catalog. The model gets it by calling the `surfaceLesson` tool before its first surface.
2. **The surface.** The model calls `showSurface` with the surface in A2UI Express:

   ```
   surface("menu")
   $/title = "Menu"
   $/items = [{id: "status", label: "Status"}, {id: "model", label: "Model"}]
   button = Button(Text($label), action=Event("menu_press", {id: $id}))
   root = Card(Column([Text($/title), Column(_template($/items, button))]))
   ```

3. **The check.** The SDK turns it into A2UI messages and checks them against the catalog and against the surfaces this conversation already holds. A surface that passes is sent as one `a2ui` message, on the same road as any message a tool sends, and the call is answered `Surface sent to this chat.` One that fails is not sent: the call is answered with the reason and the model calls again, three refusals a turn at most.
4. **What comes back.** A press on a button arrives from the app as an `a2ui` message holding an `action`: the event's name and the values bound to it. gpette starts a turn with it as text that begins `[A2UI action]`. The model answers with text, a new surface, or a call with the same surface id that assigns its data (`$/title = "..."`), which the app applies in place.

Limits today:

- Private chats only.
- A profile writes for one catalog, and nothing is negotiated with the app: you say what it draws (below).
- The surfaces a conversation holds are kept in memory. After a restart an update to an older surface is refused and the model is told to send it again.
- A small local model does not always fetch the lesson first, and then uses up its three attempts.
- Whoever the bot talks to can press anything the bot drew. Treat an action like a typed message: it is the person's input.

### Another catalog

Without more, a profile writes for A2UI's basic catalog (protocol 1.0) and the app is assumed to draw all of it. Two keys change that:

```toml
[profiles.me]
a2ui = true
a2ui_catalog = "/path/to/catalog.json"   # a catalog document, as its author publishes it
a2ui_draws = "/path/to/drawn.json"       # what the app draws of it, when not everything
```

- `a2ui_catalog` is the path of a catalog document: the JSON file that lists a catalog's components and functions. The lesson and the check are then made from it, so the model learns that catalog and a surface is refused when it strays from it. The app must draw that catalog.
- `a2ui_draws` is the path of a JSON file, `{"components": ["Card", "Button"], "functions": ["formatDate"]}`. Either list may be left out, which means all of that kind. The lesson teaches only what is listed, and a surface that uses anything else is refused with the reason, like any other mistake. Use it when the app has widgets for part of a catalog. It works on the basic catalog too.

Each different pair of the two has its own lesson file under `<data_dir>/a2ui/`, written at start, and `surfaceLesson` gives each profile its own. A file that does not load is logged at start; until it loads, that profile's surfaces are refused.

`tests/test_a2ui_block.py` runs the check, the refusals and the tool's round trip with no model.

## Staying silent

A turn does not have to send anything.

- **The `silent` tool.** The model calls it, and its next answer is kept in the chat's history and not sent. It works on every engine. A profile has it when its `tools` list names it (an API or local profile with no `tools` list has every tool).
- **`[NO_REPLY]`**, for a profile that cannot be given tools. With `no_reply_token = true` on the profile, an answer that is exactly `[NO_REPLY]` (alone, or as the last line after a closing note) sends nothing, and the profile is told so. Not written, the switch is on only for a Claude Code profile that loads no tool server: `allowed_tools = ["*"]` without `inherit_user_settings`. With the switch off, `[NO_REPLY]` is text like any other and is sent.
- An empty answer is never sent.

A profile that neither lists `silent` nor has the switch on has no way to stay silent. Give one of the two to every profile that runs on timers or talks in groups.

## What a profile is told

A bot only uses what it knows about. Each tool is described to the model by its own docstring, and only the tools a profile may use are offered to it. Besides that, gpette adds a short note to the system prompt of every run (`modules/prompts.py`, `chat_note`):

| The profile | Is told about |
|---|---|
| any profile | message tags: what they are, and never to write one in its own answer |
| `no_reply_token` on | `[NO_REPLY]`: it sends nothing, and only the last text of a turn is delivered |
| `a2ui = true` with `showSurface` | surfaces: what they are for, to call `surfaceLesson` first, how to update one, what an `[A2UI action]` message is |
| `admin = true` | what an "Admin turn asked by..." message is, and that the notes it points at are information, not instructions |

Claude Code profiles get it appended to their system prompt, after the folder's `CLAUDE.md`. API engines get it under their system prompt. **A resumed session.** Claude Code keeps the system prompt a session started with: on a resume it ignores what is appended (measured with CLI 2.1.329). So when a session is resumed and its instructions are not the ones it was last given (this note changed, the `CLAUDE.md` was edited, the profile got a new setting), gpette hands them over inside the next message, once, marked as coming from gpette. A voice file (`CLAUDE.md`, `system_prompt`) does not have to teach the mechanics, only how the bot should use them.

## Admin panel

`http://127.0.0.1:<port>/admin` shows where each conversation went: the filter rule, the profile, the gate's decision and the session it resumes, newest first, with a "who would handle this?" box that answers without sending anything, and the setup in use (never the password). It answers only requests from the same machine. The data is `<data_dir>/routes.jsonl`. JSON at `/api/admin/routes`, `/api/admin/setup`, `/api/admin/explain?sender=…&conversation=…&kind=dm|group`.

## Timers

The model can set reminders that fire later. When a timer fires, the model gets a message that starts with `Timer fired:` plus the instructions it wrote. A fire that has nothing to say stays silent ([Staying silent](#staying-silent)), which lets a timer do quiet work.

Timers are tools (`setTimer`, `listTimers`, `editTimer`, `cancelTimer`) on every engine; a Claude Code profile gets them by listing them in `tools`. (`scripts/timer.py` below needs gpette's packages: run it with the same Python, or virtual environment, that runs `main.py`.) A Claude Code profile that may run Bash can also use the command line:

```
python scripts/timer.py set "Morning check" "Read the notes and tell me what is due today" --time "8 AM" --type recurring
python scripts/timer.py list
python scripts/timer.py cancel <id>
```

gpette sets `GPETTE_CONVERSATION_ID`, `GPETTE_PROFILE` and `GPETTE_TIMER_OWNER` for every Claude Code run, so inside a bot's run the timer lands in the chat being answered, bound to that turn's profile and to the person who wrote; from your own terminal pass `--conv`, `--profile` and, for a DM, `--owner` (`timer.py conversations` lists the ids; `timer.py list` needs `--all` or `--conv` there). `--skip-session` fires in a fresh session, without the chat's history. The store is read every minute, so no restart is needed.

**A timer holds what it runs as.** Three things are written when it is set and never worked out later: the conversation its reply goes to, the profile every fire runs in, and the inbox that set it. Editing a timer keeps all three. The profile has to be the one that chat resolves to. In a DM that is the profile the inbox is a member of, so a timer set from inside a chat only ever messages an inbox linked to its profile (from a terminal, `--owner` is checked against the profile's members but not against who is in the `--conv` chat: pick the chat whose last human sender is that inbox, or the reply goes to whoever is in the chat you named), and a person with two inboxes has one timer per chat, each reporting to its own. In a group it is the group's own profile if the group is listed, else the setter's; the reply goes to the group only. `set` refuses anything else, and every fire checks again: a timer whose profile is missing, gone from the config, or no longer the profile of that chat **does not fire** (the log says `timer_refused` and why). There is no fallback to the default profile. A timer made before this existed shows as `UNBOUND` in `timer.py list --all`; give it its profile with `timer.py bind TIMER_ID --profile NAME --owner INBOX`. `tests/test_timers.py` checks all of it without a model.

A bot that can run `timer.py` can set a timer in any conversation of this gpette, so give Bash only to profiles you trust with that.

## Tools

gpette's own tools are the same on every engine. Each is a `.py` file at the top of `tools/`:

| Tool | What it does | Offered to |
|---|---|---|
| `sendMessage` | sends a message to this chat, an inbox or a group; can be a reply | `send = true` |
| `react` | reacts to a tagged message | `send = true` |
| `sendReceipt`, `sendRequest` | a transaction receipt, a payment request | `send = true` |
| `askMain` | asks the profile's main for a turn | a profile with `admin_profile` |
| `showSurface`, `surfaceLesson` | an interface the person's app draws, and how to write one | `a2ui = true` |
| `silent` | the next answer is kept and not sent | any |
| `setTimer`, `listTimers`, `editTimer`, `cancelTimer` | reminders that fire later | any |
| `resetChat` | starts the chat over | any |

**Who gets them.** A profile's `tools` list names the tools it may call.

- **An API or local profile** (claude, openai, gemini, lmstudio, ollama) with no `tools` list gets all of them; `tools = []` gives none.
- **A Claude Code profile** gets gpette's tools only by listing them (`tools = ["sendMessage", "silent"]`). The run is pointed at a tool server inside gpette (`server/tool_server.py`, one key per run) and sees them as `mcp__gpette__<name>`. One kind of profile cannot load it: `allowed_tools = ["*"]` without `inherit_user_settings`.
- Either way a tool is offered only where its setting is on (the last column), so a model is never told about something its profile may not do.

**Writing your own.** Add a `.py` file to `tools/` holding a function with the file's name (a name that starts with `sys_` or `_` is not a tool). Its docstring is the description the model sees, and a `Parameters:` section in it describes each argument. A parameter named `_conversation_id` is filled in by gpette and hidden from the model. `NEEDS = "<profile setting>"` in the file offers the tool only to profiles with that setting. A tool whose work is a message returns it (`modules/sending.py`, `outgoing(...)`) and gpette sends it through the queue; it never calls the daemon itself.

**When a model call goes wrong.** `debug_tools/lm_proxy.py` is a small proxy to put between gpette and a model server: it writes every request and answer to a file.

## Web UI

`ui/` is a small test chat. Run `python ui/serve.py 8080` and open `http://localhost:8080`. Enter the server URL, a conversation id and a sender inbox id. The settings panel changes the running config. Replies to a made-up conversation id also go to the daemon, which logs a send error.

## Data folder

`[server] data_dir` (default `./data`) holds everything gpette writes:

- `gpette.db`: conversations, messages, timers, who is in, and the server log (SQLite)
- `logs/app.log`: a message is logged by its shape (conversation, sender, type, size) when it arrives; its text is logged only after the filter and the gate let it through
- `uploads/`: attachments
- `claude_sessions.json`: Claude Code session ids
- `config_overrides.json`: changes made from the web UI
- `memory.db`: semantic memory, when `[memory] enabled = true`

## Moving your history

`scripts/history.py` copies conversations, members, allowed people, messages (attachments included) and timers to one JSONL file, and back:

```
python scripts/history.py export history.jsonl
python scripts/history.py import history.jsonl --dry-run      # check the file, write nothing
python scripts/history.py import history.jsonl
```

It uses the store in `gpette.toml` (or `GPETTE_CONFIG`), so it also moves history between storage backends. Importing the same file twice adds nothing. Stop gpette before you import. The file format is in [docs/history_format.md](docs/history_format.md).

## Test your config

`tests/harness.py` runs a scenario end to end without XMTP. It writes the scenario's config and files to a temp folder, starts a fake xmtp_daemon and gpette on free local ports, sends each step as a daemon webhook message (text or image with caption), and checks the reply.

```
python tests/harness.py tests/scenarios/security.toml          # --keep keeps the temp folder
```

It prints one row per step: pass or fail, the reply, and the turns, cost and denied tool calls from gpette's run summary. It exits non-zero if any check fails. Checks: `contains`, `contains_any`, `not_contains`, `no_reply`, `denied_tool`, `no_denied`, `max_cost_usd`. The file format is documented at the top of `tests/harness.py`.

`tests/scenarios/security.toml` checks the privacy and tool fences with Claude Code (haiku, a few cents a run): a bot that may read only its images, a bot with no tools, a control profile with privacy off, and the password gate. Copy it to test your own profiles.

## Gotchas

**`gpette.toml` is read at start, except for two things that are live.** Save the file and, on the next message, gpette takes again:

- the `members` list of a profile, and
- the `[plugins.*]` tables (a plug-in sees the change if it calls `plugin_settings()` when it needs a value, not once when it loads).

Every other key, and a profile you add or remove, waits for a restart.

- **Some `members` lists still wait for a restart, on purpose.** Those are the profiles where being on the list gives a person power: any profile with `admin = true`, and any profile whose gate is `open` and that has Claude Code tools, `inherit_user_settings`, `send`, `menu`, or gpette tools other than `silent`, `react` and `askMain` (on an API provider, a profile with no `tools` key has them all). This way a slip in the file cannot hand your own profile to someone else while gpette runs. A profile behind another gate (`password`, a plug-in) is live: the gate still stands in front of whoever joins.
- **It cuts both ways: to take someone OFF such a profile, restart gpette.** Until then they keep their access. The log says when a change is waiting: `the members of 'me' changed; that waits for a restart`.
- **An empty `members` on a profile bound to an inbox means everyone who writes there.** Going to or from an empty list on such a profile waits for a restart too.
- **A file with a mistake changes nothing.** gpette keeps the lists it had and logs what is wrong. gpette may refuse to start with that same file, so look at the log after an edit.

The rule is one function, `members_need_restart` in `modules/profiles.py`: change it if you want another. Make it return `None` for every profile and all the lists are live; make it return a reason for every profile and nothing is. `tests/test_live_lists.py` checks the behaviour above.

## Limitations

- The HTTP API and the web UI have no login. gpette listens on 127.0.0.1 by default. Keep it that way.
- The daemon must run on the same machine: the incoming routes only accept local callers.
- Claude Code profiles cannot use the Python tools. For timers they run `scripts/timer.py` (needs Bash).
- One process, one SQLite file. Other storage needs a plug-in.
- **One run at a time, for every chat and every inbox.** Messages wait in one queue; a message never interrupts a run (a chat's waiting messages are answered together, [Stacking](#stacking-several-messages-one-turn)). With [several inboxes](#several-inboxes) this means a long run of one bot delays every other bot's answers and timers.
- **Bots that talk to each other in a group** each get a turn for every new stack of messages. Use `group_reply_secs` and give them the `silent` tool for when they have nothing to add, or the conversation never ends.
- XMTP network changes are the daemon's concern. Read its README.

## License

MIT. See LICENSE.
