from modules.function_registry import Silence


def silent():
    """
    Send nothing in answer to this turn. Call it when no message should go to the chat
    (a timer fire with nothing to report, a message that needs no answer). After it,
    your next answer is kept in the chat's history and not delivered, so call it last
    and then stop.
    Do not use it when a person is waiting for an answer.

    Parameters:
        None

    Returns:
        str: Confirmation that nothing will be sent
    """
    return Silence()
