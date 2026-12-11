"""
Launching UCI engines (Stockfish) safely from asyncio code.

ChessHarness never starts engines with asyncio subprocesses on the caller's
event loop:

* Cancelling an asyncio subprocess launch -- or shutting the loop down while
  one is starting (Ctrl+C, ``asyncio.run`` exiting) -- can hang forever on
  Windows' Proactor loop inside ``_make_subprocess_transport``.
* Selector event loops (Uvicorn's Windows reload worker) cannot launch
  subprocesses at all.

Instead, engines run as python-chess ``SimpleEngine`` instances, each owning
its own event loop on a background thread, and callers use blocking engine
calls through :func:`asyncio.to_thread`.

:func:`popen_uci_engine` is ``SimpleEngine.popen_uci`` with one change: the
background thread is a daemon. python-chess uses a non-daemon thread, so an
engine that is never closed (a crash path, a server killed mid-game) would
keep the interpreter from exiting. With a daemon thread the process exits, the
engine's stdin pipe closes, and the engine quits on EOF.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import threading

import chess.engine

DEFAULT_STARTUP_TIMEOUT = 10.0


def popen_uci_engine(
    command: str | list[str],
    *,
    timeout: float | None = DEFAULT_STARTUP_TIMEOUT,
) -> chess.engine.SimpleEngine:
    """Start and initialize a UCI engine on a daemon background thread."""
    simple_engine_cls = chess.engine.SimpleEngine
    future: concurrent.futures.Future[chess.engine.SimpleEngine] = concurrent.futures.Future()

    async def background() -> None:
        # Mirrors chess.engine.SimpleEngine.popen (python-chess 1.11).
        transport, protocol = await chess.engine.UciProtocol.popen(command)
        engine = simple_engine_cls(transport, protocol, timeout=timeout)
        try:
            await asyncio.wait_for(protocol.initialize(), timeout)
            future.set_result(engine)
            returncode = await protocol.returncode
            engine.returncode.set_result(returncode)
        finally:
            engine.close()
        await engine.shutdown_event.wait()

    def run() -> None:
        try:
            asyncio.run(background())
        except BaseException as exc:  # noqa: BLE001 - reported to the caller
            if not future.done():
                future.set_exception(exc)
        finally:
            future.cancel()  # no-op once a result or exception is set

    threading.Thread(
        target=run,
        name=f"UCI engine ({command!r})",
        daemon=True,
    ).start()
    return future.result()
