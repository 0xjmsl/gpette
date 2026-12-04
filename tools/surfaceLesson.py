from modules.function_registry import SurfaceLesson

NEEDS = "a2ui"      # offered to a profile with a2ui = true


def surfaceLesson():
    """
    Get the rules for writing a surface (A2UI Express) and the list of every component
    and function you may use. Call it once before your first showSurface.

    Parameters:
        None

    Returns:
        str: The lesson
    """
    return SurfaceLesson()
