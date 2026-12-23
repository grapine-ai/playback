# Changelog

## 0.2.0

First public release. Record what your agent's tools return once, replay it with the backend off, and see whether a change made the agent better or worse.

- **Record and replay HTTP calls** made through `urllib`, `requests`, `httpx`, `httpx2`, `urllib3` (including `boto3`) and `aiohttp`, with no change to the calls themselves. Model calls always stay live.
- **Record tools that don't use HTTP**, such as databases, MCP and files, with `@pb.recorded_tool`, `pb.run_tool` or `pb.arun_tool`.
- **Safe replays.** A call that is not in the recording fails the case instead of reaching the real service.
- **Check a change from the dashboard.** Mark your agent with `@pb.agent`, save a run as a test, choose what must or must not happen, then press **Check my change**.
- **Gate CI.** `playback-eval check` and `playback-eval run` exit 1 when a check or gate fails.
- **Compare releases with statistics**: pass rates with 95% Wilson intervals and a paired McNemar test.
- **Run it yourself.** `playback-server` serves the dashboard and API and accepts OTLP/JSON traces.
- **No dependencies.** Python 3.10 or newer and the standard library.

Calls made in other processes (`multiprocessing`, subprocesses) are not captured.
