def silent(_run=None):
    """
    Send nothing in answer to this turn. Call it when no message should go to the chat
    (a timer fire with nothing to report, a message that needs no answer). After it,
    nothing you write in this turn is delivered, so call it last and then stop.
    Do not use it when a person is waiting for an answer.

    Parameters:
        None

    Returns:
        str: Confirmation that nothing will be sent
    """
    _run.silent = True
    return "Ok. Nothing will be sent for this turn. End your turn now."
