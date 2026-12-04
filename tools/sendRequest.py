from modules.sending import outgoing

NEEDS = "send"      # offered to a profile with send = true


def sendRequest(amount: str, pay_to: str, token: str = "", note: str = "",
                inbox_id: str = "", group_id: str = ""):
    """
    Ask someone to pay: their app shows the request with a pay button. It moves nothing
    by itself.

    With no inbox_id and no group_id it goes to the chat you are answering.

    Parameters:
        amount (str): The amount asked for, as a number
        pay_to (str): The address that gets paid
        token (str): The token's symbol (the configured one when left out)
        note (str): A few words on what the payment is for
        inbox_id (str): An inbox id, to send it to that person
        group_id (str): A group id, to send it to that group

    Returns:
        str: Whether the request was sent, and how many sends are left in this turn
    """
    fields = {"amount": str(amount or "").strip(), "payto": str(pay_to or "").strip()}
    for key, value in (("token", token), ("note", note)):
        if str(value or "").strip():
            fields[key] = str(value).strip()
    return outgoing(inbox_id, group_id, request=fields)
