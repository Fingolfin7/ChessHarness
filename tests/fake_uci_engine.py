"""Minimal UCI engine used by subprocess tests (no Stockfish needed).

Usage: python fake_uci_engine.py [startup_delay_seconds]
"""

import sys
import time

if len(sys.argv) > 1:
    time.sleep(float(sys.argv[1]))


def send(line: str) -> None:
    sys.stdout.write(line + "\n")
    sys.stdout.flush()


for raw in sys.stdin:
    command = raw.strip()
    if command == "uci":
        send("id name Fake UCI")
        send("id author ChessHarness tests")
        send("option name Threads type spin default 1 min 1 max 8")
        send("option name Hash type spin default 16 min 1 max 1024")
        send("option name UCI_LimitStrength type check default false")
        send("option name UCI_Elo type spin default 1320 min 1320 max 3190")
        send("uciok")
    elif command == "isready":
        send("readyok")
    elif command.startswith("go"):
        send("info depth 1 score cp 12 nodes 20 pv e2e4")
        send("bestmove e2e4")
    elif command == "quit":
        break
