"""Transaction receipts and requests (modules/money_msgs.py, send_block RECEIPT:/REQUEST:).
A fake daemon answers /dm and /send. No Claude, no XMTP, no chain.

    python tests/test_money_msgs.py

Exit code 1 if any check fails.
"""
import json
import os
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

failures = []


def check(name, ok, detail=""):
    print(("ok   " if ok else "FAIL ") + name + (("  -> " + str(detail)) if detail and not ok else ""))
    if not ok:
        failures.append(name)


X = "a" * 64
CONV = "dm_" + X[:4]
TX = "0x" + "ab" * 32
PAYER = "0x" + "11" * 20
PAYEE = "0x" + "22" * 20
TOKEN = "0x" + "33" * 20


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

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}")
                me.calls.append((self.path, body))
                if self.path == "/dm":
                    return self._json(200, {"conversationId": CONV, "peerInboxId": body["inboxId"]})
                self._json(200, {"id": f"{len(me.calls):06x}" + "e" * 58})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def sends(self):
        return [b for p, b in self.calls if p == "/send"]


D = FakeDaemon()
DATA = tempfile.mkdtemp(prefix="gpette_money_")
CONFIG = os.path.join(DATA, "gpette.toml")
with open(CONFIG, "w", encoding="utf-8") as f:
    f.write(f'''[server]
data_dir = "{DATA.replace(chr(92), "/")}"

[daemon]
url = "{D.url}"

[senders]
resolver = ""

[gate]
kind = "none"

[money]
token_address = "{TOKEN}"

[profiles.main]
members = ["owner"]
gate = "open"
send = true
''')
os.environ["GPETTE_CONFIG"] = CONFIG

from config import Config  # noqa: E402
from modules import money_msgs, profiles, send_block  # noqa: E402

# --- amounts ------------------------------------------------------------------------------
check("2.5 at 18 decimals", money_msgs.to_raw("2.5", 18) == 2500000000000000000)
check("a million is exact", money_msgs.to_raw("1000000", 18) == 10 ** 24)
check("too many decimal places is refused", money_msgs.to_raw("0.0000001", 6) is None)
check("zero and words are refused", money_msgs.to_raw("0", 18) is None and money_msgs.to_raw("ten", 18) is None)
check("back to a readable amount", money_msgs.to_human(2500000000000000000, 18) == "2.5")
check("a float from the wire reads too", money_msgs.to_human(1e20, 18) == "100")

# --- incoming lines -----------------------------------------------------------------------
receipt = {"networkId": "4489", "reference": TX, "metadata": {
    "transactionType": "transfer", "currency": "OX", "amount": 1e20, "decimals": 18,
    "fromAddress": PAYER, "toAddress": PAYEE}}
line = money_msgs.incoming_line({"contentType": "transactionReference", "transactionReference": receipt})
check("a receipt becomes a line", line and line.startswith("[transaction receipt: 100 OX, transaction " + TX)
      and "network 4489" in line and PAYER in line and PAYEE in line, line)
check("the line says it is the sender's word", "before relying on it" in line, line)
bare = money_msgs.incoming_line({"contentType": "transactionReference",
                                 "transactionReference": {"networkId": "1", "reference": TX}})
check("a receipt with no details still reads", bare and bare.startswith("[transaction receipt: transaction " + TX), bare)

data = "0xa9059cbb" + PAYEE[2:].rjust(64, "0") + format(25 * 10 ** 18, "x").rjust(64, "0")
request = {"version": "1.0", "chainId": "0x1189", "from": "", "calls": [
    {"to": TOKEN, "data": data, "value": "0x0",
     "metadata": {"transactionType": "transfer", "currency": "OX", "amount": "1", "decimals": 18,
                  "description": "coffee"}}]}
line = money_msgs.incoming_line({"contentType": "walletSendCalls", "walletSendCalls": request})
check("a request reads the amount from the call, not the label",
      line and "pay 25 OX to " + PAYEE in line and TOKEN in line and 'note "coffee"' in line, line)
check("the line says nothing was paid", "Nothing was paid" in line, line)
odd = money_msgs.incoming_line({"contentType": "walletSendCalls", "walletSendCalls": {
    "chainId": "0x1", "calls": [{"to": PAYEE, "value": "0x10", "data": "0xdeadbeef"}]}})
check("a call that is not a token transfer is described plainly",
      odd and "call " + PAYEE in odd and "16 of the chain's coin" in odd, odd)
check("other kinds give no line", money_msgs.incoming_line({"contentType": "text"}) is None)

# --- building what is sent ----------------------------------------------------------------
built, summary = money_msgs.receipt_body({"hash": TX})
check("a receipt with the hash alone", built == {"contentType": "transactionReference",
      "transactionReference": {"networkId": "4489", "reference": TX}}, built)
built, summary = money_msgs.receipt_body({"hash": TX, "amount": "100", "payer": PAYER, "payee": PAYEE})
meta = (built or {}).get("transactionReference", {}).get("metadata", {})
check("a full receipt carries the six details", meta == {
    "transactionType": "transfer", "currency": "OX", "amount": 1e20, "decimals": 18,
    "fromAddress": PAYER, "toAddress": PAYEE}, meta)
check("its summary is readable", summary.startswith("transaction receipt: 100 OX"), summary)
check("half the details is refused", money_msgs.receipt_body({"hash": TX, "amount": "5"})[0] is None)
check("a bad hash is refused", money_msgs.receipt_body({"hash": "0x1234"})[0] is None)

built, summary = money_msgs.request_body({"amount": "25", "payto": PAYEE, "note": "coffee"})
req = (built or {}).get("walletSendCalls", {})
check("a request is one transfer call", built and built["contentType"] == "walletSendCalls"
      and req["chainId"] == "0x1189" and req["calls"][0]["to"] == TOKEN and req["calls"][0]["data"] == data
      and req["calls"][0]["value"] == "0x0", req)
check("its label matches the call", req["calls"][0]["metadata"] == {
    "transactionType": "transfer", "currency": "OX", "amount": str(25 * 10 ** 18), "decimals": 18,
    "description": "coffee"}, req["calls"][0]["metadata"])
check("what we build reads back the same", "pay 25 OX to " + PAYEE in money_msgs.request_line(req))
check("no PAYTO is refused", money_msgs.request_body({"amount": "25"})[0] is None)
Config.MONEY_TOKEN_ADDRESS = ""
check("no token contract is refused", "token contract" in (money_msgs.request_body({"amount": "1", "payto": PAYEE})[1] or ""))
check("the block may name the contract", money_msgs.request_body(
    {"amount": "1", "payto": PAYEE, "tokenaddress": TOKEN, "token": "USDC", "decimals": "6"})[0] is not None)
Config.MONEY_TOKEN_ADDRESS = TOKEN

# --- the send block -----------------------------------------------------------------------
b = send_block.parse(f"[SEND_XMTP_MESSAGE]\n{{INBOXID: {X},\nRECEIPT: {TX},\nAMOUNT: 100, TOKEN: OX, PAYER: {PAYER}, PAYEE: {PAYEE}}}")
check("a receipt block", b == [{"kind": "inbox", "target": X, "receipt": {
    "hash": TX, "amount": "100", "token": "OX", "payer": PAYER, "payee": PAYEE}}], b)
b = send_block.parse(f"[SEND_XMTP_MESSAGE]\n{{INBOXID: {X},\nREQUEST: 25,\nTOKEN: OX,\nPAYTO: {PAYEE},\nNOTE: coffee, two cups}}")
check("a request block, one key per line, a note with a comma", b == [{"kind": "inbox", "target": X, "request": {
    "amount": "25", "token": "OX", "payto": PAYEE, "note": "coffee, two cups"}}], b)
b = send_block.parse('[SEND_XMTP_MESSAGE]\n{"inboxId": "%s", "receipt": "%s"}' % (X, TX))
check("json receipt", b == [{"kind": "inbox", "target": X, "receipt": {"hash": TX}}], b)
b = send_block.parse(f"[SEND_XMTP_MESSAGE]\n{{INBOXID: {X},\nMESSAGE: the receipt: 0xabc, REQUEST: none}}")
check("a plain message that mentions the words stays a message", b and "message" in b[0] and "receipt" not in b[0], b)

p = profiles.Profile(name="main", send=True)
send_block.start_turn("turn1", items=2)
out = send_block.run(f"[SEND_XMTP_MESSAGE]\n{{INBOXID: {X},\nRECEIPT: {TX},\nAMOUNT: 100, PAYER: {PAYER}, PAYEE: {PAYEE}}}", p, "turn1")
s = D.sends()[-1]
check("the receipt left as a transactionReference", s.get("contentType") == "transactionReference"
      and s["transactionReference"]["reference"] == TX and s["conversationId"] == CONV, s)
check("the result names it", "Transaction receipt sent" in out, out)
out = send_block.run(f"[SEND_XMTP_MESSAGE]\n{{INBOXID: {X},\nREQUEST: 25, PAYTO: {PAYEE}}}", p, "turn1")
s = D.sends()[-1]
check("the request left as walletSendCalls", s.get("contentType") == "walletSendCalls"
      and s["walletSendCalls"]["calls"][0]["data"] == data, s)
check("the result names it too", "Transaction request sent" in out, out)
before = len(D.sends())
out = send_block.run(f"[SEND_XMTP_MESSAGE]\n{{INBOXID: {X},\nRECEIPT: not-a-hash}}", p, "turn1")
check("a bad receipt is not sent and says why", len(D.sends()) == before and "NOT sent" in out
      and "transaction hash" in out, out)
left_before = send_block.left("turn1")
out = send_block.run(f"[SEND_XMTP_MESSAGE]\n{{INBOXID: {X},\nMESSAGE: plain}}", p, "turn1")
check("a plain message still works", len(D.sends()) == before + 1 and "contentType" not in D.sends()[-1]
      and send_block.left("turn1") == left_before - 1, D.sends()[-1])

print(f"\n{len(failures)} failed" if failures else "\nall passed")
sys.exit(1 if failures else 0)
