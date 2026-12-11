import asyncio
import subprocess
import sys
import textwrap
import threading
import time
import unittest
from pathlib import Path

import chess
import chess.engine

from chessharness.players.base import GameState
from chessharness.players.engine import EnginePlayer
from chessharness.game import _cancel_and_drain_move_task


def _option(name: str, option_type: str, minimum=None, maximum=None):
    return chess.engine.Option(name, option_type, None, minimum, maximum, None)


def _options(*, elo_min: int = 1320, elo_max: int = 3190):
    return {
        "UCI_LimitStrength": _option("UCI_LimitStrength", "check"),
        "UCI_Elo": _option("UCI_Elo", "spin", elo_min, elo_max),
        "Threads": _option("Threads", "spin", 1, 128),
        "Hash": _option("Hash", "spin", 1, 131072),
    }


def _state(fen: str = chess.STARTING_FEN) -> GameState:
    return GameState(
        fen=fen,
        board_ascii="",
        legal_moves_uci=[],
        legal_moves_san=[],
        move_history_san=[],
        color="white",
        move_number=1,
    )


class _FakeEngine:
    """Synchronous stand-in for chess.engine.SimpleEngine."""

    def __init__(self, *, options=None) -> None:
        self.options = options if options is not None else _options()
        self.id = {"name": "Stockfish Test", "author": "Stockfish developers"}
        self.configure_calls: list[dict] = []
        self.play_calls: list[tuple[chess.Board, chess.engine.Limit, object]] = []
        self.close_calls = 0

    def configure(self, options):
        self.configure_calls.append(dict(options))

    def play(self, board, limit, *, info):
        self.play_calls.append((board, limit, info))
        return chess.engine.PlayResult(
            chess.Move.from_uci("e2e4"),
            None,
            {
                "nodes": 1234,
                "depth": 7,
                "score": chess.engine.PovScore(chess.engine.Cp(15), chess.WHITE),
            },
        )

    def close(self):
        self.close_calls += 1


class _StuckEngine(_FakeEngine):
    """A search that ignores everything until released (or closed)."""

    def __init__(self) -> None:
        super().__init__()
        self.play_started = threading.Event()
        self.release = threading.Event()

    def play(self, board, limit, *, info):
        self.play_started.set()
        self.release.wait(timeout=5)
        return super().play(board, limit, info=info)

    def close(self):
        super().close()
        self.release.set()


class _FakeFactory:
    def __init__(self, engine: _FakeEngine, *, started: threading.Event | None = None,
                 proceed: threading.Event | None = None) -> None:
        self.engine = engine
        self.calls: list[str] = []
        self.started = started
        self.proceed = proceed

    def __call__(self, command: str):
        self.calls.append(command)
        if self.started is not None:
            self.started.set()
        if self.proceed is not None:
            self.proceed.wait(timeout=5)
        return self.engine


class EnginePlayerTests(unittest.IsolatedAsyncioTestCase):
    async def test_lazy_start_configures_and_plays_fixed_node_search(self) -> None:
        engine = _FakeEngine()
        factory = _FakeFactory(engine)
        player = EnginePlayer(
            "Stockfish 1600",
            engine_path="stockfish-test",
            uci_elo=1600,
            node_limit=42_000,
            threads=2,
            hash_mb=128,
            competitor_id="engine:stockfish:test-profile",
            engine_factory=factory,
        )

        self.assertEqual(factory.calls, [])
        self.assertEqual(player.competitor_id, "engine:stockfish:test-profile")
        response = await player.get_move(_state())

        self.assertEqual(factory.calls, ["stockfish-test"])
        self.assertEqual(
            engine.configure_calls,
            [{"UCI_LimitStrength": True, "UCI_Elo": 1600, "Threads": 2, "Hash": 128}],
        )
        board, limit, info = engine.play_calls[0]
        self.assertEqual(board.fen(), chess.STARTING_FEN)
        self.assertEqual(limit.nodes, 42_000)
        self.assertEqual(info, chess.engine.INFO_BASIC)
        self.assertEqual(response.raw, "e2e4")
        self.assertEqual(response.move, "e2e4")
        self.assertEqual(response.provider_metadata["engine_name"], "Stockfish Test")
        self.assertEqual(response.provider_metadata["nodes"], 1234)
        self.assertNotIn("score", response.provider_metadata)

    async def test_reuses_one_process_across_moves(self) -> None:
        engine = _FakeEngine()
        factory = _FakeFactory(engine)
        player = EnginePlayer("SF", engine_factory=factory)

        await player.get_move(_state())
        await player.get_move(_state())

        self.assertEqual(len(factory.calls), 1)
        self.assertEqual(len(engine.configure_calls), 1)
        self.assertEqual(len(engine.play_calls), 2)

    async def test_full_strength_disables_elo_limit_and_is_not_an_anchor(self) -> None:
        engine = _FakeEngine(options=_options(elo_min=1400, elo_max=2000))
        player = EnginePlayer(
            "SF max", uci_elo=3190, limit_strength=False, engine_factory=_FakeFactory(engine)
        )

        response = await player.get_move(_state())

        self.assertEqual(
            engine.configure_calls,
            [{"UCI_LimitStrength": False, "Threads": 1, "Hash": 64}],
        )
        self.assertFalse(player.is_rating_anchor)
        self.assertIsNone(player.anchor_rating)
        self.assertIsNone(response.provider_metadata["uci_elo"])
        self.assertFalse(response.provider_metadata["limit_strength"])

    async def test_rejects_elo_outside_engine_advertised_range_and_cleans_up(self) -> None:
        engine = _FakeEngine(options=_options(elo_min=1400, elo_max=2000))
        player = EnginePlayer("SF", uci_elo=2100, engine_factory=_FakeFactory(engine))

        with self.assertRaisesRegex(ValueError, "above the engine maximum 2000"):
            await player.get_move(_state())

        self.assertEqual(engine.configure_calls, [])
        self.assertEqual(engine.close_calls, 1)

    async def test_missing_required_option_fails_and_cleans_up(self) -> None:
        options = _options()
        del options["UCI_LimitStrength"]
        engine = _FakeEngine(options=options)
        player = EnginePlayer("SF", engine_factory=_FakeFactory(engine))

        with self.assertRaisesRegex(chess.engine.EngineError, "UCI_LimitStrength"):
            await player.get_move(_state())

        self.assertEqual(engine.close_calls, 1)

    async def test_close_is_idempotent(self) -> None:
        engine = _FakeEngine()
        player = EnginePlayer("SF", engine_factory=_FakeFactory(engine))
        await player.get_move(_state())

        await player.close()
        await player.close()

        self.assertEqual(engine.close_calls, 1)

    async def test_close_during_startup_discards_the_late_engine(self) -> None:
        engine = _FakeEngine()
        started, proceed = threading.Event(), threading.Event()
        player = EnginePlayer(
            "SF", engine_factory=_FakeFactory(engine, started=started, proceed=proceed)
        )
        move_task = asyncio.create_task(player.get_move(_state()))
        await asyncio.to_thread(started.wait, 2)

        # The game is stopped while the engine is still launching.
        move_task.cancel()
        await asyncio.wait_for(asyncio.gather(move_task, return_exceptions=True), 1)
        await asyncio.wait_for(player.close(), 1)
        proceed.set()

        # The engine that finishes starting after close() is shut down, not kept.
        for _ in range(100):
            if engine.close_calls:
                break
            await asyncio.sleep(0.01)
        self.assertEqual(engine.close_calls, 1)
        self.assertIsNone(player._engine)

    async def test_bounded_cleanup_of_a_stuck_engine_play(self) -> None:
        engine = _StuckEngine()
        player = EnginePlayer("SF", engine_factory=_FakeFactory(engine))
        move_task = asyncio.create_task(player.get_move(_state()))
        await asyncio.to_thread(engine.play_started.wait, 2)

        started = time.monotonic()
        await asyncio.wait_for(_cancel_and_drain_move_task(move_task, player), timeout=2)
        self.assertLess(time.monotonic() - started, 1.0)

        await asyncio.wait_for(player.force_close(), timeout=1)
        self.assertEqual(engine.close_calls, 1)
        self.assertIsNone(player._engine)

    async def test_startup_is_safe_under_concurrent_first_moves(self) -> None:
        engine = _FakeEngine()
        factory = _FakeFactory(engine)
        player = EnginePlayer("SF", engine_factory=factory)

        await asyncio.gather(player.get_move(_state()), player.get_move(_state()))

        self.assertEqual(len(factory.calls), 1)

    def test_rejects_non_positive_resource_limits(self) -> None:
        for kwargs in ({"node_limit": 0}, {"threads": 0}, {"hash_mb": 0}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                EnginePlayer("SF", **kwargs)


_FAKE_ENGINE = str(Path(__file__).with_name("fake_uci_engine.py"))
_REPO_ROOT = str(Path(__file__).resolve().parents[1])


class RealSubprocessTests(unittest.TestCase):
    """Regression tests against a real engine process (a fake UCI script)."""

    def test_plays_through_a_real_uci_subprocess(self) -> None:
        async def play() -> str:
            player = EnginePlayer("Fake", engine_path=[sys.executable, _FAKE_ENGINE])
            try:
                return (await player.get_move(_state())).move
            finally:
                await player.close()

        self.assertEqual(asyncio.run(play()), "e2e4")

    def test_loop_shutdown_during_engine_startup_does_not_hang(self) -> None:
        # asyncio.run() exiting while an engine is launching (e.g. Ctrl+C on the
        # server) used to hang forever on Windows, and an engine that was never
        # closed kept the interpreter alive. The child must exit promptly.
        script = textwrap.dedent(
            f"""
            import asyncio, sys
            sys.path.insert(0, {_REPO_ROOT!r})
            import chess
            from chessharness.players.base import GameState
            from chessharness.players.engine import EnginePlayer

            async def main():
                player = EnginePlayer("Fake", engine_path=[sys.executable, {_FAKE_ENGINE!r}])
                state = GameState(fen=chess.STARTING_FEN, board_ascii="", legal_moves_uci=[],
                                  legal_moves_san=[], move_history_san=[], color="white",
                                  move_number=1)
                asyncio.create_task(player.get_move(state))
                await asyncio.sleep(0)  # return while the engine is still launching

            asyncio.run(main())
            print("clean exit")
            """
        )
        try:
            result = subprocess.run(
                [sys.executable, "-c", script], capture_output=True, text=True, timeout=20
            )
        except subprocess.TimeoutExpired:
            self.fail("event-loop shutdown hung while a UCI engine was starting")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("clean exit", result.stdout)


if __name__ == "__main__":
    unittest.main()
