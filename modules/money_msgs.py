"""Transaction receipts and transaction requests in a chat.

Two XMTP message kinds carry money matters, and xmtp_daemon passes both:

- a receipt (`xmtp.org/transactionReference`): "this transaction happened, here is
  its hash", with what the sender says about it (amount, token, from, to);
- a request (`xmtp.org/walletSendCalls`): "please sign and send these calls", which
  wallet apps show as a card with a pay button.

Incoming, each becomes one line of text for the model. Outgoing, the model writes
them as kinds of `[SEND_XMTP_MESSAGE]` (modules/send_block.py):

    {INBOXID: <id>,
    RECEIPT: <transaction hash>,
    AMOUNT: 100, TOKEN: OX, PAYER: <address>, PAYEE: <address>}

    {INBOXID: <id>,
    REQUEST: 25, TOKEN: OX, PAYTO: <address>, NOTE: coffee}

A receipt is the sender's word. Nothing here reads a chain: whoever acts on a
receipt checks the transaction by its hash first. A request only asks: nothing
moves until the person who receives it approves it in their own wallet.

`[money]` in the config names the network and token used when a block does not:
`network` (chain id), `token`, `decimals`, `token_address`.
"""
import re
from decimal import Decimal, InvalidOperation

from config import Config

RECEIPT_TYPE = 'transactionReference'
REQUEST_TYPE = 'walletSendCalls'

_ADDRESS_RE = re.compile(r'^0x[0-9a-fA-F]{40}$')
_HASH_RE = re.compile(r'^0x[0-9a-fA-F]{64}$')
_TRANSFER = 'a9059cbb'                     # transfer(address,uint256)


# --- small helpers ----------------------------------------------------------------------

def _default(name, fallback):
    value = getattr(Config, name, fallback)
    return fallback if value in (None, '') else value


def _int(value, fallback):
    try:
        return int(str(value).strip(), 0)
    except (TypeError, ValueError):
        return fallback


def to_raw(amount, decimals):
    """A written amount ("2.5") in the token's smallest unit, exactly. None when it is
    not a positive number or has more decimal places than the token."""
    try:
        value = Decimal(str(amount).strip().replace(',', ''))
    except (InvalidOperation, ValueError):
        return None
    if not value.is_finite() or value <= 0:
        return None
    raw = value * (Decimal(10) ** int(decimals))
    if raw != raw.to_integral_value():
        return None
    return int(raw)


def to_human(raw, decimals):
    """A smallest-unit amount written the way a person reads it. None when unreadable."""
    try:
        value = Decimal(str(raw).strip()) / (Decimal(10) ** int(decimals))
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not value.is_finite() or value <= 0:
        return None
    text = format(value.normalize(), 'f')
    return text


def _short(text, keep=10):
    text = str(text or '')
    return text if len(text) <= keep * 2 + 1 else f"{text[:keep]}…{text[-6:]}"


def decode_transfer(data):
    """(recipient address, raw amount) of an ERC-20 `transfer` call's data, else None."""
    d = str(data or '').lower().removeprefix('0x')
    if len(d) != 8 + 64 + 64 or not d.startswith(_TRANSFER):
        return None
    try:
        return '0x' + d[8 + 24:8 + 64], int(d[8 + 64:], 16)
    except ValueError:
        return None


# --- incoming: one line for the model -----------------------------------------------------

def receipt_line(receipt):
    """The line the model sees for a received receipt."""
    receipt = receipt if isinstance(receipt, dict) else {}
    meta = receipt.get('metadata') if isinstance(receipt.get('metadata'), dict) else {}
    parts = []
    amount = to_human(meta.get('amount'), meta.get('decimals') or 0) if meta.get('amount') is not None else None
    if amount:
        parts.append(f"{amount} {meta.get('currency') or ''}".strip())
    parts.append(f"transaction {receipt.get('reference') or '?'}")
    if receipt.get('networkId'):
        parts.append(f"network {receipt['networkId']}")
    if meta.get('fromAddress'):
        parts.append(f"from {meta['fromAddress']}")
    if meta.get('toAddress'):
        parts.append(f"to {meta['toAddress']}")
    return ("[transaction receipt: " + ", ".join(parts) + ". This is what the sender states; "
            "look the transaction up by its hash before relying on it]")


def request_line(request):
    """The line the model sees for a received request. The amount is read from the call
    itself when it is a token transfer; what the sender wrote beside it is only a label."""
    request = request if isinstance(request, dict) else {}
    calls = [c for c in (request.get('calls') or []) if isinstance(c, dict)]
    chain = request.get('chainId') or '?'
    described = []
    for call in calls[:5]:
        meta = call.get('metadata') if isinstance(call.get('metadata'), dict) else {}
        transfer = decode_transfer(call.get('data'))
        if transfer:
            recipient, raw = transfer
            human = to_human(raw, meta.get('decimals')) if meta.get('decimals') is not None else None
            amount = f"{human} {meta.get('currency') or ''}".strip() if human else f"{raw} smallest units"
            described.append(f"pay {amount} to {recipient} (token contract {call.get('to') or '?'})")
        else:
            value = _int(call.get('value'), 0)
            what = f"call {call.get('to') or '?'}"
            if value:
                what += f" with {value} of the chain's coin (smallest units)"
            if call.get('data') and str(call['data']) not in ('0x', ''):
                what += f", data {_short(call['data'])}"
            described.append(what)
        if meta.get('description'):
            described[-1] += f', note "{str(meta["description"])[:120]}"'
    more = f" (+{len(calls) - 5} more calls)" if len(calls) > 5 else ''
    body = "; ".join(described) if described else "no readable call"
    return (f"[transaction request on chain {chain}: {body}{more}. Nothing was paid: this asks "
            "the receiver to approve it in their wallet]")


def incoming_line(envelope):
    """The text for an incoming envelope of one of the two kinds, else None."""
    kind = envelope.get('contentType')
    if kind == RECEIPT_TYPE and isinstance(envelope.get('transactionReference'), dict):
        return receipt_line(envelope['transactionReference'])
    if kind == REQUEST_TYPE and isinstance(envelope.get('walletSendCalls'), dict):
        return request_line(envelope['walletSendCalls'])
    return None


# --- outgoing: what the daemon is asked to send -------------------------------------------

def _token(fields):
    """(symbol, decimals) for a block, from its own fields or the config."""
    symbol = str(fields.get('token') or _default('MONEY_TOKEN', 'OX')).strip()
    decimals = _int(fields.get('decimals'), _int(_default('MONEY_DECIMALS', 18), 18))
    return symbol, decimals


def receipt_body(fields):
    """({'contentType', 'transactionReference'}, summary) for a RECEIPT block, or (None, why).

    `fields`: hash, and optionally amount + payer + payee (all three, or none: apps that
    read receipts strictly refuse half-filled details), token, decimals, network."""
    tx = str(fields.get('hash') or '').strip()
    if not _HASH_RE.match(tx):
        return None, "the RECEIPT is not a transaction hash (0x and 64 hex characters)"
    network = str(fields.get('network') or _default('MONEY_NETWORK', 4489)).strip()
    receipt = {'networkId': str(_int(network, network)), 'reference': tx}
    summary = f"transaction receipt {_short(tx)}"
    details = [k for k in ('amount', 'payer', 'payee') if str(fields.get(k) or '').strip()]
    if details:
        if len(details) < 3:
            return None, "a RECEIPT with details needs AMOUNT, PAYER and PAYEE together (or none of them)"
        symbol, decimals = _token(fields)
        raw = to_raw(fields['amount'], decimals)
        if raw is None:
            return None, f"the AMOUNT is not a positive number with at most {decimals} decimal places"
        sender, payee = str(fields['payer']).strip(), str(fields['payee']).strip()
        if not _ADDRESS_RE.match(sender) or not _ADDRESS_RE.match(payee):
            return None, "PAYER and PAYEE must be addresses (0x and 40 hex characters)"
        receipt['metadata'] = {
            'transactionType': 'transfer',
            'currency': symbol,
            'amount': float(raw),           # the wire format has a number here; display only
            'decimals': decimals,
            'fromAddress': sender,
            'toAddress': payee,
        }
        summary = f"transaction receipt: {to_human(raw, decimals)} {symbol}, {_short(tx)}"
    return {'contentType': RECEIPT_TYPE, 'transactionReference': receipt}, summary


def request_body(fields):
    """({'contentType', 'walletSendCalls'}, summary) for a REQUEST block, or (None, why).

    `fields`: amount, payto, and optionally token, decimals, tokenaddress, network,
    payer (the account expected to pay), note. One token transfer to `payto`."""
    symbol, decimals = _token(fields)
    raw = to_raw(fields.get('amount'), decimals)
    if raw is None:
        return None, f"the REQUEST is not a positive amount with at most {decimals} decimal places"
    payto = str(fields.get('payto') or '').strip()
    if not _ADDRESS_RE.match(payto):
        return None, "a REQUEST needs PAYTO: the address that gets paid (0x and 40 hex characters)"
    token_address = str(fields.get('tokenaddress') or _default('MONEY_TOKEN_ADDRESS', '')).strip()
    if not _ADDRESS_RE.match(token_address):
        return None, ("no token contract address: set [money] token_address in the config, "
                      "or give TOKENADDRESS: in the block")
    payer = str(fields.get('payer') or '').strip()
    if payer and not _ADDRESS_RE.match(payer):
        return None, "PAYER must be an address (0x and 40 hex characters)"
    network = _int(fields.get('network'), _int(_default('MONEY_NETWORK', 4489), 4489))
    metadata = {'transactionType': 'transfer', 'currency': symbol, 'amount': str(raw), 'decimals': decimals}
    note = str(fields.get('note') or '').strip()
    if note:
        metadata['description'] = note[:200]
    data = '0x' + _TRANSFER + payto[2:].lower().rjust(64, '0') + format(raw, 'x').rjust(64, '0')
    request = {
        'version': '1.0',
        'chainId': hex(network),
        'from': payer,
        'calls': [{'to': token_address, 'data': data, 'value': '0x0', 'metadata': metadata}],
    }
    summary = f"transaction request: {to_human(raw, decimals)} {symbol} to {_short(payto)}"
    if note:
        summary += f' ("{note[:60]}")'
    return {'contentType': REQUEST_TYPE, 'walletSendCalls': request}, summary
