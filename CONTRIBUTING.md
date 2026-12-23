# Contributing

Thanks for helping. Bug reports and pull requests are welcome.

- **Tests:** `python -m unittest discover -s tests -t .` must pass. It is offline and needs no API keys.
- **Dependencies:** the library, server and CLI use only the Python standard library. Please do not add runtime
  dependencies. Optional integrations must import lazily.
- **Scope:** the dashboard is a single self-contained HTML file with no external requests. Keep it that way.
- **Changes to recording or replay** need a test that fails without the change.
- **Licence:** by contributing you agree your contribution is licensed under Apache-2.0.

Questions: oss@grapine.ai. Security problems: see [SECURITY.md](SECURITY.md).
# Contributing

## Documenting code

Public modules, classes, functions, and methods use Google-style docstrings. The
first line is one sentence, ends in a period, and stays within 100 characters.
Callables document each argument and their return value or yielded values;
intentional exceptions are listed under `Raises:`. Every name exported from
`playback.__all__` includes a parseable Python example. Do not leave
`TODO(docs):` in public documentation.

- **R1:** Document every public module, class, function, and method.
- **R2:** Start with a one-sentence summary ending in a period, no longer than 100 characters.
- **R3:** Document every callable parameter under `Args:`.
- **R4:** Use `Returns:` for returned values and `Yields:` for generators.
- **R5:** List intentionally raised exception classes under `Raises:`.
- **R6:** Give every top-level export an `Example:`.
- **R7:** Keep fenced Python examples syntactically valid.

For an exported module constant, place an attribute docstring immediately
after the assignment; include its `Example:` section there.

```python
from playback import Replay

with Replay("fixtures") as replay:
    replay.call("get_order", {"order_id": "order-1"})
```

Run `python scripts/check_docstrings.py --packages playback` before submitting
API or documentation changes.
