"""
Claude Code CLI provider (subscription auth).

Runs ``claude -p`` (Claude Code's non-interactive print mode) as a subprocess
for each request, so games are billed against the Claude subscription the CLI
is logged in with (``claude auth login``) instead of an Anthropic API key.

How a request maps onto the CLI:
  - The system message becomes ``--system-prompt`` (replacing Claude Code's
    own coding-agent prompt).
  - Earlier user/assistant turns are flattened into a transcript inside a
    single user message, because print mode cannot accept assistant turns.
  - The user message (text + optional board PNG) is written to stdin as
    ``--input-format stream-json``, which also carries image blocks.
  - ``--output-format stream-json --include-partial-messages`` gives live
    text deltas; the final ``result`` line reports success or failure.

The subprocess runs with tools, MCP servers, slash commands, settings files
and session persistence disabled, from an empty temporary directory so no
project CLAUDE.md is picked up. ``ANTHROPIC_API_KEY``/``ANTHROPIC_AUTH_TOKEN``
are removed from its environment: if either were set, the CLI would use it
and bill the API instead of the subscription.

The CLI is driven through ``subprocess.Popen`` plus reader threads rather
than ``asyncio.create_subprocess_exec`` so it works on any event loop
(Windows selector loops do not support asyncio subprocesses).
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import shutil
import subprocess
import tempfile
import threading
from typing import Any, AsyncIterator

from chessharness.providers.base import (
    REASONING_EFFORTS,
    LLMProvider,
    Message,
    ProviderError,
)

logger = logging.getLogger(__name__)

PROVIDER_NAME = "claude_code"

# Env var that overrides where the `claude` executable is found.
CLI_PATH_ENV = "CHESSHARNESS_CLAUDE_CLI"

# Credentials that would make the CLI bill the API instead of the subscription.
_API_CREDENTIAL_ENV_VARS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")

# Variables a running Claude Code session sets for its own child processes.
# If ChessHarness is started from inside Claude Code (a terminal or agent), the
# `claude -p` players would otherwise believe they are nested in that session
# (and receive its session id and messaging token). User settings such as
# CLAUDE_CONFIG_DIR are deliberately kept.
_SESSION_ENV_VARS = (
    "CLAUDECODE",
    "CLAUDE_PID",
    "CLAUDE_EFFORT",
    "CLAUDE_AGENT_SDK_VERSION",
    "CLAUDE_CODE_ENTRYPOINT",
    "CLAUDE_CODE_EXECPATH",
    "CLAUDE_CODE_SSE_PORT",
    "CLAUDE_CODE_TASK_LIST_ID",
    "CLAUDE_CODE_STARTER_READS_FOLDER_SETTINGS",
)
_SESSION_ENV_PREFIXES = (
    "CLAUDE_CODE_SESSION",
    "CLAUDE_CODE_CHILD_",
    "CLAUDE_CODE_MESSAGING_",
)

_EOF = object()


def find_claude_cli() -> str | None:
    """Return the path of the `claude` executable, or None if not installed."""
    override = os.environ.get(CLI_PATH_ENV, "").strip()
    if override:
        return override if os.path.isfile(override) else shutil.which(override)
    return shutil.which("claude")


def subscription_env() -> dict[str, str]:
    """Environment for CLI subprocesses: no API credentials, no parent session."""
    env = dict(os.environ)
    for key in (*_API_CREDENTIAL_ENV_VARS, *_SESSION_ENV_VARS):
        env.pop(key, None)
    for key in [k for k in env if k.startswith(_SESSION_ENV_PREFIXES)]:
        del env[key]
    return env


def cli_auth_status(timeout: float = 15.0) -> dict[str, Any] | None:
    """Return parsed ``claude auth status`` output, or None when unavailable.

    Blocking; call through ``asyncio.to_thread`` from async code.
    """
    cli = find_claude_cli()
    if not cli:
        return None
    try:
        proc = subprocess.run(
            [cli, "auth", "status"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=subscription_env(),
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


class ClaudeCodeProvider(LLMProvider):
    """Claude models through the logged-in Claude Code CLI."""

    def __init__(
        self,
        model: str,
        supports_vision_override: bool | None = None,
        cli_path: str | None = None,
    ) -> None:
        self._model = model
        self._supports_vision_override = supports_vision_override
        self._cli_path = cli_path or find_claude_cli()
        self._last_response_metadata: dict[str, object] | None = None
        self._active: set[subprocess.Popen] = set()
        self._workdir: tempfile.TemporaryDirectory | None = None

    @property
    def supports_vision(self) -> bool:
        if self._supports_vision_override is not None:
            return self._supports_vision_override
        return self._model.startswith("claude-")

    @property
    def last_response_metadata(self) -> dict[str, object] | None:
        return self._last_response_metadata

    async def close(self) -> None:
        for proc in list(self._active):
            _kill(proc)
        self._active.clear()
        if self._workdir is not None:
            self._workdir.cleanup()
            self._workdir = None

    async def complete(
        self,
        messages: list[Message],
        *,
        reasoning_effort: str | None = None,
    ) -> str:
        chunks: list[str] = []
        async for chunk in self.stream(messages, reasoning_effort=reasoning_effort):
            chunks.append(chunk)
        return "".join(chunks).strip()

    async def stream(
        self,
        messages: list[Message],
        *,
        reasoning_effort: str | None = None,
    ) -> AsyncIterator[str]:
        self._last_response_metadata = None
        if not self._cli_path:
            raise ProviderError(
                PROVIDER_NAME,
                "Claude Code CLI not found. Install Claude Code and run "
                f"`claude auth login`, or set {CLI_PATH_ENV} to the executable.",
                kind="auth",
                retryable=False,
            )

        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[object] = asyncio.Queue()
        stderr_lines: list[str] = []
        proc = self._spawn(self._build_args(messages, reasoning_effort))
        self._active.add(proc)

        def pump_stdout() -> None:
            try:
                assert proc.stdout is not None
                for line in proc.stdout:
                    loop.call_soon_threadsafe(queue.put_nowait, line)
            except Exception as exc:  # pragma: no cover - pipe torn down
                loop.call_soon_threadsafe(queue.put_nowait, exc)
            finally:
                loop.call_soon_threadsafe(queue.put_nowait, _EOF)

        def pump_stderr() -> None:
            try:
                assert proc.stderr is not None
                for line in proc.stderr:
                    stderr_lines.append(line.rstrip())
                    del stderr_lines[:-20]
            except Exception:  # pragma: no cover
                pass

        def write_stdin(payload: str) -> None:
            try:
                assert proc.stdin is not None
                proc.stdin.write(payload)
                proc.stdin.close()
            except (OSError, ValueError):
                pass  # process exited early; its result/stderr explains why

        payload = json.dumps(self._build_input(messages)) + "\n"
        threading.Thread(target=write_stdin, args=(payload,), daemon=True).start()
        threading.Thread(target=pump_stdout, daemon=True).start()
        threading.Thread(target=pump_stderr, daemon=True).start()

        result: dict[str, Any] | None = None
        assistant_text: list[str] = []
        streamed_any = False
        try:
            while True:
                item = await queue.get()
                if item is _EOF:
                    break
                if isinstance(item, Exception):
                    raise item
                event = _parse_line(item)  # type: ignore[arg-type]
                if event is None:
                    continue
                kind = event.get("type")
                if kind == "stream_event":
                    delta = _text_delta(event.get("event"))
                    if delta:
                        streamed_any = True
                        yield delta
                elif kind == "assistant":
                    assistant_text.append(_assistant_text(event.get("message")))
                elif kind == "result":
                    result = event
            await asyncio.to_thread(proc.wait)
        except BaseException:
            _kill(proc)
            raise
        finally:
            self._active.discard(proc)

        if result is None:
            detail = "; ".join(line for line in stderr_lines if line) or (
                f"exit code {proc.returncode}"
            )
            raise ProviderError(
                PROVIDER_NAME, f"Claude Code CLI produced no result: {detail}"
            )

        self._last_response_metadata = _result_metadata(result)
        if result.get("is_error"):
            raise _result_error(result)

        # Some failures (and very short replies) arrive without text deltas;
        # fall back to the final text so the caller still gets the answer.
        if not streamed_any:
            text = str(result.get("result") or "".join(assistant_text))
            if text:
                yield text

    def _build_args(
        self, messages: list[Message], reasoning_effort: str | None
    ) -> list[str]:
        system_text = next((m.content for m in messages if m.role == "system"), "")
        args = [
            self._cli_path or "claude",
            "-p",
            "--model", self._model,
            "--input-format", "stream-json",
            "--output-format", "stream-json",
            "--verbose",
            "--include-partial-messages",
            "--tools", "",
            "--strict-mcp-config",
            "--setting-sources", "",
            "--disable-slash-commands",
            "--no-session-persistence",
        ]
        if system_text:
            args += ["--system-prompt", system_text]
        if reasoning_effort in REASONING_EFFORTS:
            args += ["--effort", reasoning_effort]
        return args

    def _build_input(self, messages: list[Message]) -> dict[str, Any]:
        turns = [m for m in messages if m.role != "system"]
        current = turns[-1] if turns else Message(role="user", content="")
        earlier = turns[:-1]

        text = current.content
        if earlier:
            transcript = "\n\n".join(
                f"[{m.role}]\n{m.content}" for m in earlier
            )
            text = (
                "Earlier turns of this conversation, oldest first:\n\n"
                f"{transcript}\n\n"
                "--- Current turn ---\n\n"
                f"{current.content}"
            )

        content: list[dict[str, Any]] = []
        if current.image_bytes and self.supports_vision:
            content.append({
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": "image/png",
                    "data": base64.b64encode(current.image_bytes).decode(),
                },
            })
        content.append({"type": "text", "text": text})
        return {"type": "user", "message": {"role": "user", "content": content}}

    def _spawn(self, args: list[str]) -> subprocess.Popen:
        if self._workdir is None:
            # Empty cwd: keeps project CLAUDE.md files out of the prompt.
            self._workdir = tempfile.TemporaryDirectory(prefix="chessharness-claude-")
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            return subprocess.Popen(
                args,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                cwd=self._workdir.name,
                env=subscription_env(),
                creationflags=creationflags,
            )
        except OSError as exc:
            raise ProviderError(
                PROVIDER_NAME,
                f"Could not start Claude Code CLI ({args[0]}): {exc}",
                cause=exc,
                kind="auth",
                retryable=False,
            ) from exc


def _kill(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            pass


def _parse_line(line: str) -> dict[str, Any] | None:
    line = line.strip()
    if not line.startswith("{"):
        return None
    try:
        event = json.loads(line)
    except json.JSONDecodeError:
        return None
    return event if isinstance(event, dict) else None


def _text_delta(event: object) -> str:
    if not isinstance(event, dict) or event.get("type") != "content_block_delta":
        return ""
    delta = event.get("delta")
    if isinstance(delta, dict) and delta.get("type") == "text_delta":
        return str(delta.get("text") or "")
    return ""


def _assistant_text(message: object) -> str:
    if not isinstance(message, dict):
        return ""
    blocks = message.get("content")
    if not isinstance(blocks, list):
        return ""
    return "".join(
        str(b.get("text") or "")
        for b in blocks
        if isinstance(b, dict) and b.get("type") == "text"
    )


def _result_metadata(result: dict[str, Any]) -> dict[str, object]:
    metadata: dict[str, object] = {}
    for key in ("session_id", "stop_reason", "terminal_reason", "duration_ms", "num_turns"):
        value = result.get(key)
        if value is not None:
            metadata[key] = value
    usage = result.get("usage")
    if isinstance(usage, dict):
        metadata["usage"] = {
            key: usage[key]
            for key in (
                "input_tokens",
                "output_tokens",
                "cache_creation_input_tokens",
                "cache_read_input_tokens",
            )
            if key in usage
        }
    model_usage = result.get("modelUsage")
    if isinstance(model_usage, dict) and model_usage:
        metadata["models"] = sorted(model_usage)
    return metadata


def _result_error(result: dict[str, Any]) -> ProviderError:
    message = str(result.get("result") or result.get("terminal_reason") or "unknown error")
    status = result.get("api_error_status")
    if isinstance(status, int):
        message = f"{message} (status code: {status})"
    lowered = message.casefold()
    if "usage credits" in lowered:
        # Model not covered by the plan (e.g. Fable on Pro); retrying won't help.
        return ProviderError(PROVIDER_NAME, message, kind="rate_limit", retryable=False)
    if "usage limit" in lowered or "limit reached" in lowered:
        # Subscription windows reset in hours, not seconds.
        return ProviderError(PROVIDER_NAME, message, kind="rate_limit", retryable=False)
    if "not logged in" in lowered or "/login" in lowered:
        return ProviderError(PROVIDER_NAME, message, kind="auth", retryable=False)
    if status == 404:
        return ProviderError(PROVIDER_NAME, message, kind="upstream", retryable=False)
    return ProviderError(PROVIDER_NAME, message)
