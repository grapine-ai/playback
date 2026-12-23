---
title: Install
---

# Install

This page shows how to install `playback` in a virtual environment, check that its commands work and upgrade it.

## Requirements

Playback requires Python 3.10 or later. The package metadata declares `requires-python = ">=3.10"` and no runtime dependencies: the SDK, local server and CLI use only the standard library.

## Create a virtual environment

On POSIX systems:

```text
python -m venv .venv
. .venv/bin/activate
```

On Windows PowerShell:

```text
python -m venv .venv
.\.venv\Scripts\Activate.ps1
```

## Install

```text
python -m pip install playback
```

## Optional extras

The `playback` package defines two optional extras:

| Extra | Installs | Used by |
|---|---|---|
| `claude` | `anthropic` | Example model classes and the LLM judge |
| `openai` | `openai` | Example model classes and the LLM judge |

The library itself needs neither package; both are imported lazily only when an Anthropic or OpenAI-compatible client is used. Install an extra only if your own code or the LLM judge needs that provider SDK:

```text
python -m pip install "playback[claude]"
python -m pip install "playback[openai]"
```

## Check the install

The package installs two console scripts, `playback-eval` and `playback-server`. Check that the command line tool responds:

```text
playback-eval --help
```

## Upgrade

```text
python -m pip install --upgrade playback
```
