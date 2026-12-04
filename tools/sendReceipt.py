from modules.sending import outgoing

NEEDS = "send"      # offered to a profile with send = true


def sendReceipt(tx_hash: str, amount: str = "", token: str = "", payer: str = "", payee: str = "",
                inbox_id: str = "", group_id: str = ""):
    """
    Send a transaction receipt: a pointer to a payment that was made, which the other
    side's app shows as a card. It pays nothing. Never send one for a payment that did
    not happen.

    The hash alone is enough. The details (amount, payer, payee) go all together or not
    at all. With no inbox_id and no group_id it goes to the chat you are answering.

    Parameters:
        tx_hash (str): The transaction hash (0x and 64 hex characters)
        amount (str): The amount paid, as a number
        token (str): The token's symbol (the configured one when left out)
        payer (str): The address that paid
        payee (str): The address that was paid
        inbox_id (str): An inbox id, to send it to that person
        group_id (str): A group id, to send it to that group

    Returns:
        str: Whether the receipt was sent, and how many sends are left in this turn
    """
    fields = {"hash": str(tx_hash or "").strip()}
    for key, value in (("amount", amount), ("token", token), ("payer", payer), ("payee", payee)):
        if str(value or "").strip():
            fields[key] = str(value).strip()
    return outgoing(inbox_id, group_id, receipt=fields)
