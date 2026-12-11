"""ClaudeCodeProvider tests, driven by a fake `claude` CLI script."""

import json
import os
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest.mock import patch

from chessharness.config import ProviderConfig
from chessharness.providers import create_provider
from chessharness.providers.base import Message, ProviderError
from chessharness.providers.claude_code import ClaudeCodeProvider

# Prints a canned stream-json session. It records its argv, stdin and the
# credential env vars it saw to RECORD_PATH so tests can inspect the request.
_FAKE_CLI = textwrap.dedent(
    """
    import json, os, sys
    record = {
        "argv": sys.argv[1:],
        "stdin": sys.stdin.read(),
        "api_key": os.environ.get("ANTHROPIC_API_KEY"),
        "auth_token": os.environ.get("ANTHROPIC_AUTH_TOKEN"),
    }
    with open(os.environ["RECORD_PATH"], "w", encoding="utf-8") as f:
        json.dump(record, f)
    mode = os.environ.get("FAKE_MODE", "ok")

    def emit(obj):
        print(json.dumps(obj), flush=True)

    emit({"type": "system", "subtype": "init"})
    if mode == "ok":
        for text in ("## Move\\n", "e2e4"):
            emit({"type": "stream_event", "event": {
                "type": "content_block_delta", "index": 0,
                "delta": {"type": "text_delta", "text": text}}})
        emit({"type": "result", "subtype": "success", "is_error": False,
              "result": "## Move\\ne2e4", "stop_reason": "end_turn",
              "usage": {"input_tokens": 3, "output_tokens": 4},
              "modelUsage": {"claude-opus-5-5": {}}})
    elif mode == "no_deltas":
        emit({"type": "result", "subtype": "success", "is_error": False,
              "result": "e7e5"})
    elif mode == "limit":
        emit({"type": "result", "subtype": "success", "is_error": True,
              "result": "Claude AI usage limit reached", "api_error_status": 429})
    elif mode == "missing_model":
        emit({"type": "result", "subtype": "success", "is_error": True,
              "result": "There's an issue with the selected model",
              "api_error_status": 404})
    elif mode == "crash":
        print("boom", file=sys.stderr, flush=True)
        sys.exit(3)
    """
)


class _ScriptedProvider(ClaudeCodeProvider):
    """Runs the fake CLI through the current Python interpreter."""

    def __init__(self, script: str, **kwargs) -> None:
        super().__init__(model="claude-opus-5-5", cli_path=sys.executable, **kwargs)
        self._script = script

    def _build_args(self, messages, reasoning_effort):
        args = super()._build_args(messages, reasoning_effort)
        return [args[0], self._script, *args[1:]]


class ClaudeCodeProviderTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self.script = str(tmp / "fake_claude.py")
        Path(self.script).write_text(_FAKE_CLI, encoding="utf-8")
        self.record_path = tmp / "record.json"
        env = {
            "RECORD_PATH": str(self.record_path),
            "ANTHROPIC_API_KEY": "sk-should-not-leak",
            "ANTHROPIC_AUTH_TOKEN": "tok-should-not-leak",
        }
        self._env = patch.dict(os.environ, env)
        self._env.start()

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()

    def _record(self) -> dict:
        return json.loads(self.record_path.read_text(encoding="utf-8"))

    async def _run(self, mode: str, messages: list[Message], **kwargs) -> tuple[str, _ScriptedProvider]:
        os.environ["FAKE_MODE"] = mode
        provider = _ScriptedProvider(self.script)
        try:
            chunks = [c async for c in provider.stream(messages, **kwargs)]
        finally:
            await provider.close()
        return "".join(chunks), provider

    async def test_streams_deltas_and_builds_request(self) -> None:
        messages = [
            Message("system", "You are White."),
            Message("user", "Turn 1"),
            Message("assistant", "## Move\nd2d4"),
            Message("user", "Your move.", image_bytes=b"\x89PNG"),
        ]
        text, provider = await self._run("ok", messages, reasoning_effort="high")

        self.assertEqual(text, "## Move\ne2e4")
        self.assertEqual(provider.last_response_metadata["usage"]["output_tokens"], 4)
        self.assertEqual(provider.last_response_metadata["models"], ["claude-opus-5-5"])

        record = self._record()
        argv = record["argv"]
        self.assertIn("-p", argv)
        self.assertEqual(argv[argv.index("--model") + 1], "claude-opus-5-5")
        self.assertEqual(argv[argv.index("--system-prompt") + 1], "You are White.")
        self.assertEqual(argv[argv.index("--effort") + 1], "high")
        self.assertEqual(argv[argv.index("--tools") + 1], "")
        self.assertIsNone(record["api_key"])
        self.assertIsNone(record["auth_token"])

        payload = json.loads(record["stdin"])
        content = payload["message"]["content"]
        self.assertEqual(content[0]["type"], "image")
        self.assertEqual(content[-1]["type"], "text")
        self.assertIn("[assistant]\n## Move\nd2d4", content[-1]["text"])
        self.assertTrue(content[-1]["text"].endswith("Your move."))

    async def test_falls_back_to_result_text_without_deltas(self) -> None:
        text, _ = await self._run("no_deltas", [Message("user", "go")])
        self.assertEqual(text, "e7e5")

    async def test_usage_limit_is_final_rate_limit(self) -> None:
        with self.assertRaises(ProviderError) as ctx:
            await self._run("limit", [Message("user", "go")])
        self.assertEqual(ctx.exception.kind, "rate_limit")
        self.assertFalse(ctx.exception.retryable)

    async def test_missing_model_is_not_retried(self) -> None:
        with self.assertRaises(ProviderError) as ctx:
            await self._run("missing_model", [Message("user", "go")])
        self.assertFalse(ctx.exception.retryable)

    async def test_crash_without_result_reports_stderr(self) -> None:
        with self.assertRaises(ProviderError) as ctx:
            await self._run("crash", [Message("user", "go")])
        self.assertIn("boom", str(ctx.exception))

    async def test_missing_cli_raises_auth_error(self) -> None:
        provider = ClaudeCodeProvider(model="claude-opus-5-5")
        provider._cli_path = None
        with self.assertRaises(ProviderError) as ctx:
            async for _ in provider.stream([Message("user", "go")]):
                pass
        self.assertEqual(ctx.exception.kind, "auth")


class ClaudeCodeFactoryTests(unittest.TestCase):
    def test_factory_needs_no_token(self) -> None:
        provider = create_provider(
            "claude_code", "claude-sonnet-5-5", {"claude_code": ProviderConfig()}
        )
        self.assertIsInstance(provider, ClaudeCodeProvider)
        self.assertTrue(provider.supports_vision)


if __name__ == "__main__":
    unittest.main()


def test_subscription_env_drops_credentials_and_parent_claude_session() -> None:
    from unittest.mock import patch as _patch

    from chessharness.providers.claude_code import subscription_env

    inherited = {
        "ANTHROPIC_API_KEY": "sk-test",
        "CLAUDECODE": "1",
        "CLAUDE_CODE_SESSION_ID": "abc",
        "CLAUDE_CODE_CHILD_SESSION": "1",
        "CLAUDE_CODE_MESSAGING_TOKEN": "secret",
        "CLAUDE_CODE_ENTRYPOINT": "sdk-ts",
        "CLAUDE_CONFIG_DIR": "C:/claude-config",
        "PATH": os.environ.get("PATH", ""),
    }
    with _patch.dict(os.environ, inherited, clear=True):
        env = subscription_env()

    assert env["CLAUDE_CONFIG_DIR"] == "C:/claude-config"
    assert "PATH" in env
    for key in (
        "ANTHROPIC_API_KEY",
        "CLAUDECODE",
        "CLAUDE_CODE_SESSION_ID",
        "CLAUDE_CODE_CHILD_SESSION",
        "CLAUDE_CODE_MESSAGING_TOKEN",
        "CLAUDE_CODE_ENTRYPOINT",
    ):
        assert key not in env
