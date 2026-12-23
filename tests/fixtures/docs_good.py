"""A fixture that demonstrates every required Google-style section."""

__all__ = ["checked_value"]


def checked_value(value: int) -> int:
    """Return a non-negative value after validation.

    Args:
        value: Integer to validate.

    Returns:
        The validated integer.

    Raises:
        ValueError: If the value is negative.

    Example:
        ```python
        result = checked_value(3)
        print(result)
        ```
    """
    if value < 0:
        raise ValueError("value must be non-negative")
    return value
