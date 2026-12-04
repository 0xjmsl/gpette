from modules.function_registry import Surface

NEEDS = "a2ui"      # offered to a profile with a2ui = true


def showSurface(surface: str):
    """
    Show the person an interface their app draws (buttons, a form, a list, a card), or
    update one you already showed. Private chats only.

    The surface is written in A2UI Express, as your instructions describe: it starts
    with surface("<id>"). It is checked before it is sent; if it is refused the answer
    says why, and you call again with it fixed. To update a surface, use the same id
    and assign its data ($/path = value).

    Parameters:
        surface (str): The surface in A2UI Express

    Returns:
        str: Whether the surface was sent, or why it was refused
    """
    return Surface(surface)
