import asyncio
import unittest

import chess
import chess.engine

from chessharness.analysis import (
    GameAnalysis,
    PositionAnalyzer,
    terminal_evaluation,
    win_chance_from_cp,
)
from chessharness.events import GameStartEvent, MoveAppliedEvent


class _FakeEngine:
    """Synchronous stand-in for chess.engine.SimpleEngine."""

    def __init__(self, score: chess.engine.Score, *, error: Exception | None = None) -> None:
        self.options = {"Threads": None, "Hash": None, "UCI_LimitStrength": None}
        self.score = score
        self.error = error
        self.configure_calls: list[dict] = []
        self.analyse_calls: list[tuple[str, chess.engine.Limit]] = []
        self.close_calls = 0

    def configure(self, options):
        self.configure_calls.append(dict(options))

    def analyse(self, board, limit, *, info):
        self.analyse_calls.append((board.fen(), limit))
        if self.error is not None:
            raise self.error
        # Report from the side to move, like a real engine.
        return {
            "score": chess.engine.PovScore(self.score, board.turn),
            "depth": limit.depth,
            "pv": [next(iter(board.legal_moves))],
        }

    def close(self):
        self.close_calls += 1


def _analyzer(engine, **kwargs) -> PositionAnalyzer:
    return PositionAnalyzer("stockfish-test", engine_factory=lambda path: engine, **kwargs)


AFTER_E4 = "rnbqkbnr/pppppppp/8/8/4P3/8/PPPP1PPP/RNBQKBNR b KQkq - 0 1"


class PositionAnalyzerTests(unittest.IsolatedAsyncioTestCase):
    async def test_scores_are_reported_from_whites_point_of_view(self) -> None:
        # +120 for the side to move (Black) is -120 for White.
        protocol = _FakeEngine(chess.engine.Cp(120))
        analyzer = _analyzer(protocol, depth=12, time_limit=0.5)

        evaluation = await analyzer.evaluate(AFTER_E4, ply=1)

        self.assertEqual(evaluation.cp, -120)
        self.assertIsNone(evaluation.mate)
        self.assertLess(evaluation.win_chance, 0.5)
        self.assertEqual(evaluation.ply, 1)
        self.assertEqual(evaluation.depth, 12)
        self.assertIsNotNone(evaluation.best_move_san)
        self.assertEqual(protocol.configure_calls[0]["UCI_LimitStrength"], False)
        await analyzer.close()
        self.assertEqual(protocol.close_calls, 1)

    async def test_mate_scores_saturate_win_chance(self) -> None:
        protocol = _FakeEngine(chess.engine.Mate(2))
        analyzer = _analyzer(protocol)

        evaluation = await analyzer.evaluate(chess.STARTING_FEN)

        self.assertEqual(evaluation.mate, 2)
        self.assertIsNone(evaluation.cp)
        self.assertEqual(evaluation.win_chance, 1.0)

    async def test_terminal_positions_skip_the_engine(self) -> None:
        protocol = _FakeEngine(chess.engine.Cp(0))
        analyzer = _analyzer(protocol)
        fools_mate = "rnb1kbnr/pppp1ppp/8/4p3/6Pq/5P2/PPPPP2P/RNBQKBNR w KQkq - 1 3"

        evaluation = await analyzer.evaluate(fools_mate, ply=4)

        self.assertTrue(evaluation.terminal)
        self.assertEqual(evaluation.mate, 0)
        self.assertEqual(evaluation.win_chance, 0.0)
        self.assertEqual(protocol.analyse_calls, [])

    def test_win_chance_matches_lichess_curve(self) -> None:
        self.assertAlmostEqual(win_chance_from_cp(0), 0.5)
        self.assertAlmostEqual(win_chance_from_cp(300), 0.75, delta=0.01)
        self.assertAlmostEqual(win_chance_from_cp(-300), 0.25, delta=0.01)
        stalemate = chess.Board("7k/5Q2/6K1/8/8/8/8/8 b - - 0 1")
        self.assertEqual(terminal_evaluation(stalemate, 9).win_chance, 0.5)


class GameAnalysisTests(unittest.IsolatedAsyncioTestCase):
    async def test_follows_game_events_in_ply_order(self) -> None:
        protocol = _FakeEngine(chess.engine.Cp(30))
        seen = []

        async def on_evaluation(evaluation):
            seen.append(evaluation.ply)

        analysis = GameAnalysis(_analyzer(protocol, depth=18), on_evaluation)
        analysis.observe(GameStartEvent("W", "B", starting_fen=chess.STARTING_FEN))
        analysis.observe(
            MoveAppliedEvent(
                color="white", move_uci="e2e4", move_san="e4", raw_response="",
                reasoning="", fen_after=AFTER_E4, board_ascii_after="",
                is_check=False, move_number=1,
            )
        )
        await analysis.finish()

        self.assertEqual(seen, [0, 1])
        # The first position was stale when searched, the latest got full depth.
        self.assertEqual([limit.depth for _, limit in protocol.analyse_calls], [10, 18])
        self.assertEqual(protocol.close_calls, 1)

    async def test_engine_failure_disables_analysis_without_raising(self) -> None:
        protocol = _FakeEngine(chess.engine.Cp(0), error=chess.engine.EngineError("boom"))
        seen = []

        async def on_evaluation(evaluation):
            seen.append(evaluation)

        analysis = GameAnalysis(_analyzer(protocol), on_evaluation)
        analysis.submit(0, chess.STARTING_FEN)
        await asyncio.sleep(0)
        analysis.submit(1, AFTER_E4)
        await analysis.finish(timeout=1)

        self.assertEqual(seen, [])
        self.assertLessEqual(len(protocol.analyse_calls), 1)


if __name__ == "__main__":
    unittest.main()
