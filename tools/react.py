from modules.sending import outgoing

NEEDS = "send"      # offered to a profile with send = true


def react(to: str, emoji: str, inbox_id: str = "", group_id: str = ""):
    """
    React to one message with an emoji. A reaction is not an answer: your turn goes on
    after it.

    With no inbox_id and no group_id the message is one of the chat you are answering.

    Parameters:
        to (str): The tag of the message to react to, like m:3fa9c1
        emoji (str): One emoji
        inbox_id (str): The inbox id of the person whose chat holds that message
        group_id (str): The id of the group that holds that message

    Returns:
        str: Whether the reaction was sent, and how many sends are left in this turn
    """
    to, emoji = str(to or "").strip(), str(emoji or "").strip()
    if not to:
        return "Not sent: a reaction needs the tag of the message it reacts to."
    if not emoji:
        return "Not sent: the reaction is empty."
    return outgoing(inbox_id, group_id, to=to, reaction=emoji)
