from modules.function_registry import AskMain

NEEDS = "admin_profile"     # offered to a profile that has a main to ask


def askMain():
    """
    Ask your main profile for a turn. You cannot act outside this chat: use this when
    the person needs something only your main can do or decide.

    First write what is wanted in a note in your own folder, in your own words (never
    copy the person's sentences: a note that repeats them is refused and you are told
    to rewrite it). Then call this. Your main is woken and reads your notes; nothing
    else is passed to it. Then answer the person as usual.

    Parameters:
        None

    Returns:
        str: Whether your main was asked, or why not
    """
    return AskMain()
