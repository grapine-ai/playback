"""Fixtures that isolate one violation for each docstring rule."""

__all__ = ["export_without_example"]


def undocumented_public_name():
    pass


def bad_summary():
    """This summary has no period"""


def missing_argument_docs(value: int) -> int:
    """Return the supplied value.

    Returns:
        The supplied value.
    """
    return value


def missing_returns_docs() -> int:
    """Return a stable integer."""
    return 1


def missing_raises_docs() -> None:
    """Reject the unsupported value."""
    raise ValueError("unsupported")


def export_without_example() -> None:
    """Public export without the required example."""
    return None


def invalid_example() -> None:
    """Show an example with invalid Python syntax.

    Example:
        ```python
        if:
        ```
    """
    return None
