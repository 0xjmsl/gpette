from modules.sending import outgoing

NEEDS = "send"      # offered to a profile with send = true


def sendMessage(message: str, inbox_id: str = "", group_id: str = "", reply_to: str = ""):
    """
    Send a message now and keep working: the answer says whether it was sent.

    With no inbox_id and no group_id the message goes to the chat you are answering
    (use it to answer first and carry on with work the person need not wait for).
    With inbox_id it goes to that person, and opens a conversation with them if there
    is none. With group_id it goes to that group.

    Parameters:
        message (str): The text to send
        inbox_id (str): An inbox id (64 hex characters), to write to that person
        group_id (str): The id of a group you belong to, to write to that group
        reply_to (str): The tag of an earlier message of that chat, to send this as a reply to it

    Returns:
        str: Whether the message was sent, and how many sends are left in this turn
    """
    message = str(message or "").strip()
    if not message:
        return "Not sent: the message is empty."
    block = outgoing(inbox_id, group_id, message=message)
    if reply_to and not isinstance(block, str):
        block["to"] = str(reply_to).strip()
    return block
