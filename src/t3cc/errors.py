from resumove.errors import MoveError


class T3ccError(MoveError):
    """A failure the CLI reports as a one-line message instead of a traceback."""
