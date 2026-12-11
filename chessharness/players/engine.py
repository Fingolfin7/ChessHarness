"""UCI chess-engine player (for example, a fixed-strength Stockfish)."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable, Mapping
from typing import Any

import chess
import chess.engine

from chessharness.players.base import GameState, MoveResponse, Player
from chessharness.uci import popen_uci_engine


# Returns a started, synchronous engine with the chess.engine.SimpleEngine API.
EngineFactory = Callable[[str], Any]


class EnginePlayer(Player):
    """A lazily started, reusable UCI engine player.

    ``uci_elo`` is the engine's advertised UCI strength target rather than a
    claim about a human/FIDE rating. With ``limit_strength=False`` the engine
    plays at full strength and ``uci_elo`` is ignored. Search work is fixed by node count so a
    benchmark does not change merely because the host is temporarily busy.

    The engine runs through python-chess's thread-backed ``SimpleEngine``
    rather than an asyncio subprocess. Cancelling or shutting down the event
    loop while an asyncio subprocess is being launched hangs forever on
    Windows' Proactor loop (and selector loops, such as Uvicorn's reload
    worker, cannot launch one at all). With ``SimpleEngine`` the engine owns its
    own loop on a background thread, blocking calls run via
    :func:`asyncio.to_thread`, and :meth:`close` never blocks.

    ``engine_factory`` is injectable to allow tests and alternative UCI
    launchers. It must have the same return shape as
    :meth:`chess.engine.SimpleEngine.popen_uci` (see :mod:`chessharness.uci`).
    """

    _REQUIRED_OPTIONS = (
        "UCI_LimitStrength",
        "UCI_Elo",
        "Threads",
        "Hash",
    )
    _FULL_STRENGTH_OPTIONS = ("Threads", "Hash")

    def __init__(
        self,
        name: str,
        engine_path: str = "stockfish",
        uci_elo: int = 1600,
        node_limit: int = 100_000,
        threads: int = 1,
        hash_mb: int = 64,
        *,
        limit_strength: bool = True,
        competitor_id: str | None = None,
        engine_factory: EngineFactory | None = None,
    ) -> None:
        super().__init__(name, player_type="engine", competitor_id=competitor_id)
        if not engine_path:
            raise ValueError("engine_path must not be empty")
        if node_limit <= 0:
            raise ValueError("node_limit must be greater than zero")
        if threads <= 0:
            raise ValueError("threads must be greater than zero")
        if hash_mb <= 0:
            raise ValueError("hash_mb must be greater than zero")

        self._engine_path = engine_path
        self._uci_elo = uci_elo
        self._node_limit = node_limit
        self._threads = threads
        self._hash_mb = hash_mb
        self._limit_strength = limit_strength
        self._engine_factory = engine_factory or popen_uci_engine
        # Only a strength-limited engine has a known nominal rating to anchor on.
        self.is_rating_anchor = limit_strength
        self.anchor_rating = float(uci_elo) if limit_strength else None

        self._engine: Any | None = None
        # Bumped by close(): an engine that finishes starting after a close
        # belongs to a dead generation and is shut down instead of kept.
        self._generation = 0
        self._state_lock = threading.Lock()   # guards _engine/_generation across threads
        # UCI engines are stateful: one search (and lazy startup) at a time.
        self._move_lock = asyncio.Lock()

    async def get_move(
        self,
        state: GameState,
        chunk_queue: asyncio.Queue | None = None,
    ) -> MoveResponse:
        del chunk_queue  # Engines produce a completed move, not text chunks.
        board = chess.Board(state.fen)

        async with self._move_lock:
            # If this coroutine is cancelled, the worker thread finishes (or is
            # cut short by close()) on its own; nothing here can hang.
            engine = await asyncio.to_thread(self._ensure_engine_sync)
            result = await asyncio.to_thread(
                engine.play,
                board,
                chess.engine.Limit(nodes=self._node_limit),
                info=chess.engine.INFO_BASIC,
            )

        if result.move is None:
            raise chess.engine.EngineError(
                f"UCI engine {self.name!r} did not return a move"
            )

        move = result.move.uci()
        return MoveResponse(
            raw=move,
            move=move,
            reasoning="",
            provider_metadata=self._metadata(engine, result.info),
        )

    def _ensure_engine_sync(self) -> Any:
        """Start and configure the engine (runs in a worker thread)."""
        with self._state_lock:
            if self._engine is not None:
                return self._engine
            generation = self._generation

        engine = self._engine_factory(self._engine_path)
        try:
            self._configure_sync(engine)
        except BaseException:
            engine.close()
            raise

        with self._state_lock:
            if generation != self._generation:
                # close() ran while the engine was starting up.
                engine.close()
                raise chess.engine.EngineTerminatedError(
                    f"UCI engine {self.name!r} was closed during startup"
                )
            if self._engine is not None:
                # A concurrent startup (after a cancelled move) won the race.
                engine.close()
                return self._engine
            self._engine = engine
        return engine

    def _configure_sync(self, engine: Any) -> None:
        options = self._canonical_options(engine.options)
        required = (
            self._REQUIRED_OPTIONS
            if self._limit_strength
            else self._FULL_STRENGTH_OPTIONS
        )
        missing = [name for name in required if name not in options]
        if missing:
            raise chess.engine.EngineError(
                "UCI engine is missing required option(s): " + ", ".join(missing)
            )

        settings: dict[str, object] = {}
        if self._limit_strength:
            elo_option = options["UCI_Elo"]
            elo_min = elo_option.min
            elo_max = elo_option.max
            if elo_min is not None and self._uci_elo < elo_min:
                raise ValueError(
                    f"uci_elo {self._uci_elo} is below the engine minimum {elo_min}"
                )
            if elo_max is not None and self._uci_elo > elo_max:
                raise ValueError(
                    f"uci_elo {self._uci_elo} is above the engine maximum {elo_max}"
                )
            settings.update({"UCI_LimitStrength": True, "UCI_Elo": self._uci_elo})
        elif "UCI_LimitStrength" in options:
            settings["UCI_LimitStrength"] = False

        # Let python-chess validate the remaining spin-option ranges using
        # the exact option definitions advertised by this engine.
        options["Threads"].parse(self._threads)
        options["Hash"].parse(self._hash_mb)
        settings.update({"Threads": self._threads, "Hash": self._hash_mb})
        engine.configure(settings)

    @staticmethod
    def _canonical_options(options: Mapping[str, Any]) -> dict[str, Any]:
        """Resolve required option names case-insensitively."""
        by_casefold = {name.casefold(): option for name, option in options.items()}
        return {
            name: by_casefold[name.casefold()]
            for name in EnginePlayer._REQUIRED_OPTIONS
            if name.casefold() in by_casefold
        }

    def _metadata(self, engine: Any, info: Mapping[str, Any] | None) -> dict[str, object]:
        engine_id = getattr(engine, "id", None)
        if engine_id is None:
            protocol = getattr(engine, "protocol", None)
            engine_id = getattr(protocol, "id", None)
        engine_id = engine_id or {}
        metadata: dict[str, object] = {
            "engine_name": engine_id.get("name", self.name),
            "engine_author": engine_id.get("author", ""),
            "engine_path": self._engine_path,
            "uci_elo": self._uci_elo if self._limit_strength else None,
            "limit_strength": self._limit_strength,
            "node_limit": self._node_limit,
            "threads": self._threads,
            "hash_mb": self._hash_mb,
        }
        # Keep metadata JSON-friendly. python-chess's other info values can be
        # rich score/PV objects and belong in a future analysis-specific API.
        for key in ("depth", "seldepth", "nodes", "time", "nps", "hashfull", "tbhits"):
            value = (info or {}).get(key)
            if isinstance(value, (int, float, str, bool)):
                metadata[key] = value
        return metadata

    async def close(self) -> None:
        """Shut the engine down; safe to call repeatedly and never blocks.

        ``SimpleEngine.close()`` only asks the engine's own background loop to
        close the transport (killing the process), so this is bounded even
        when a search is stuck. A later ``get_move`` starts a fresh engine.
        """
        with self._state_lock:
            self._generation += 1
            engine, self._engine = self._engine, None
        if engine is not None:
            engine.close()

    async def force_close(self) -> None:
        """Bounded emergency cleanup; identical to :meth:`close`, which never waits."""
        await self.close()
