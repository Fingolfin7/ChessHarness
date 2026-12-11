"""
Background Stockfish analysis for the evaluation bar.

``PositionAnalyzer`` wraps one full-strength UCI engine process and evaluates
single positions. ``GameAnalysis`` follows a game's event stream, evaluates
every position on a worker task and hands each ``EvaluationEvent`` to a
callback, so the game itself never waits on analysis.

Scores are reported from White's point of view. ``win_chance`` uses the same
logistic mapping as lichess (``win% = 50 + 50 * (2 / (1 + e^(-0.00368208 * cp)) - 1)``)
so the bar moves the way lichess players expect.
"""

from __future__ import annotations

import asyncio
import logging
import math
import threading
from collections.abc import Awaitable, Callable
from typing import Any

import chess
import chess.engine

from chessharness.config import Config
from chessharness.events import EvaluationEvent, GameEvent, GameStartEvent, MoveAppliedEvent

logger = logging.getLogger(__name__)

# Returns a started, synchronous engine with the chess.engine.SimpleEngine API.
EngineFactory = Callable[[str], Any]
EvaluationCallback = Callable[[EvaluationEvent], Awaitable[None]]

# Depth used for positions that are already stale (a newer one is queued), so
# analysis catches up quickly when moves arrive faster than full searches.
_CATCH_UP_DEPTH = 10


def win_chance_from_cp(cp: int) -> float:
    """White's expected score for a centipawn evaluation (lichess model)."""
    return 1.0 / (1.0 + math.exp(-0.00368208 * cp))


def terminal_evaluation(board: chess.Board, ply: int) -> EvaluationEvent | None:
    """Evaluate positions that are decided by the rules alone."""
    fen = board.fen()
    if board.is_checkmate():
        white_won = board.turn == chess.BLACK
        return EvaluationEvent(
            ply=ply,
            fen=fen,
            cp=None,
            mate=0,
            win_chance=1.0 if white_won else 0.0,
            terminal=True,
        )
    if board.is_stalemate() or board.is_insufficient_material():
        return EvaluationEvent(ply=ply, fen=fen, cp=0, mate=None, win_chance=0.5, terminal=True)
    return None


class PositionAnalyzer:
    """A lazily started, full-strength UCI engine used purely for evaluation.

    The engine runs through python-chess's thread-backed ``SimpleEngine``
    rather than an asyncio subprocess: cancelling an asyncio subprocess launch
    can hang forever on Windows' Proactor loop, and analysis is cancelled
    whenever a game is stopped. Blocking calls run in worker threads, so a
    cancelled ``evaluate`` simply abandons the search.
    """

    def __init__(
        self,
        engine_path: str = "stockfish",
        *,
        depth: int = 18,
        time_limit: float = 1.0,
        threads: int = 1,
        hash_mb: int = 64,
        engine_factory: EngineFactory | None = None,
    ) -> None:
        self._engine_path = engine_path
        self._depth = depth
        self._time_limit = time_limit
        self._threads = threads
        self._hash_mb = hash_mb
        self._engine_factory = engine_factory or chess.engine.SimpleEngine.popen_uci
        self._engine: Any | None = None
        self._closed = False
        self._state_lock = threading.Lock()   # guards _engine/_closed across threads
        self._search_lock = asyncio.Lock()    # one search at a time

    @classmethod
    def from_config(cls, config: Config) -> PositionAnalyzer:
        analysis = config.stockfish.analysis
        return cls(
            config.stockfish_path,
            depth=analysis.depth,
            time_limit=analysis.time,
            threads=analysis.threads,
            hash_mb=analysis.hash_mb,
        )

    async def evaluate(self, fen: str, ply: int = 0, *, quick: bool = False) -> EvaluationEvent:
        board = chess.Board(fen)
        decided = terminal_evaluation(board, ply)
        if decided is not None:
            return decided

        limit = chess.engine.Limit(
            depth=min(self._depth, _CATCH_UP_DEPTH) if quick else self._depth,
            time=self._time_limit,
        )
        async with self._search_lock:
            info = await asyncio.to_thread(self._analyse_sync, board.copy(), limit)
        return self._to_event(board, ply, info)

    def _analyse_sync(self, board: chess.Board, limit: chess.engine.Limit) -> dict[str, Any]:
        engine = self._engine_sync()
        return engine.analyse(board, limit, info=chess.engine.INFO_SCORE | chess.engine.INFO_PV)

    def _engine_sync(self) -> Any:
        with self._state_lock:
            if self._closed:
                raise chess.engine.EngineError("analyzer is closed")
            if self._engine is not None:
                return self._engine

        engine = self._engine_factory(self._engine_path)
        try:
            settings: dict[str, object] = {}
            names = {name.casefold(): name for name in engine.options}
            if "uci_limitstrength" in names:
                settings[names["uci_limitstrength"]] = False
            if "threads" in names:
                settings[names["threads"]] = self._threads
            if "hash" in names:
                settings[names["hash"]] = self._hash_mb
            if settings:
                engine.configure(settings)
        except BaseException:
            engine.close()
            raise

        with self._state_lock:
            if self._closed:
                # close() ran while the engine was starting up.
                engine.close()
                raise chess.engine.EngineError("analyzer is closed")
            self._engine = engine
        return engine

    @staticmethod
    def _to_event(board: chess.Board, ply: int, info: dict[str, Any]) -> EvaluationEvent:
        pov_score = info.get("score")
        if pov_score is None:
            raise chess.engine.EngineError("engine returned no score")
        score = pov_score.white()

        mate = score.mate()
        if mate is not None:
            cp = None
            # Mate(0) only occurs for a checkmated side, handled as terminal.
            win_chance = 1.0 if mate > 0 else 0.0
        else:
            cp = score.score()
            win_chance = win_chance_from_cp(cp)

        best_uci = best_san = None
        pv = info.get("pv") or []
        if pv:
            best_move = pv[0]
            best_uci = best_move.uci()
            try:
                best_san = board.san(best_move)
            except (ValueError, AssertionError):
                best_san = None

        return EvaluationEvent(
            ply=ply,
            fen=board.fen(),
            cp=cp,
            mate=mate,
            win_chance=round(win_chance, 4),
            depth=int(info.get("depth") or 0),
            best_move_uci=best_uci,
            best_move_san=best_san,
        )

    async def close(self) -> None:
        """Shut the engine down; safe to call repeatedly and never blocks."""
        with self._state_lock:
            self._closed = True
            engine, self._engine = self._engine, None
        if engine is not None:
            # SimpleEngine.close() only signals its background loop to quit
            # the engine and kill it if needed, so this cannot hang.
            engine.close()


class GameAnalysis:
    """Evaluates every position of one game on a background worker.

    Feed it the game's events with :meth:`observe`; each evaluation is passed
    to ``on_evaluation`` in ply order. Analysis failures are logged and turn
    analysis off for the rest of the game; they never affect the game.
    """

    def __init__(
        self,
        analyzer: PositionAnalyzer,
        on_evaluation: EvaluationCallback,
        *,
        log: logging.Logger | None = None,
    ) -> None:
        self._analyzer = analyzer
        self._on_evaluation = on_evaluation
        self._log = log or logger
        self._queue: asyncio.Queue[tuple[int, str] | None] = asyncio.Queue()
        self._ply = 0
        self._pending = 0   # queued positions (excludes the stop sentinel)
        self._failed = False
        self._finishing = False
        self._worker: asyncio.Task | None = None

    def observe(self, event: GameEvent) -> None:
        if isinstance(event, GameStartEvent):
            self._ply = 0
            self.submit(0, event.starting_fen)
        elif isinstance(event, MoveAppliedEvent):
            self._ply += 1
            self.submit(self._ply, event.fen_after)

    def submit(self, ply: int, fen: str) -> None:
        if self._failed or self._finishing:
            return
        if fen == "start":
            fen = chess.STARTING_FEN
        if self._worker is None:
            self._worker = asyncio.create_task(self._run())
        self._pending += 1
        self._queue.put_nowait((ply, fen))

    async def _run(self) -> None:
        while True:
            item = await self._queue.get()
            if item is None:
                return
            ply, fen = item
            self._pending -= 1
            try:
                # A newer position is already waiting: this one is stale, so
                # search it shallowly and keep the bar close to live.
                evaluation = await self._analyzer.evaluate(
                    fen, ply, quick=self._pending > 0
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._failed = True
                self._log.warning("Position analysis disabled for this game: %s", exc)
                return
            try:
                await self._on_evaluation(evaluation)
            except asyncio.CancelledError:
                raise
            except Exception:
                self._log.exception("Evaluation callback failed")

    async def finish(self, timeout: float = 10.0) -> None:
        """Drain queued positions (bounded by ``timeout``), then stop the engine.

        Idempotent: later calls return immediately.
        """
        if self._finishing:
            return
        self._finishing = True
        worker = self._worker
        try:
            if worker is not None and not worker.done():
                self._queue.put_nowait(None)
                try:
                    await asyncio.wait_for(asyncio.shield(worker), timeout=timeout)
                except asyncio.TimeoutError:
                    pass
        finally:
            await self.aclose()

    async def aclose(self) -> None:
        """Stop immediately, dropping any queued positions."""
        worker, self._worker = self._worker, None
        self._failed = True
        if worker is not None and not worker.done():
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
        await self._analyzer.close()
