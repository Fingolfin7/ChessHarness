import unittest
from unittest.mock import patch

from chessharness.config import Config, GameConfig
from chessharness.web import app as web_app


class WebUiConfigurationTests(unittest.TestCase):
    def test_config_exposes_timeout_and_starting_position(self) -> None:
        cfg = Config(
            game=GameConfig(move_timeout=600, starting_fen="custom-fen"),
            providers={},
            engines={},
        )

        with patch.object(web_app, "config", cfg):
            payload = web_app.get_config()

        self.assertEqual(payload["move_timeout"], 600)
        self.assertEqual(payload["starting_fen"], "custom-fen")
        self.assertEqual(payload["move_timeout_min"], 1)
        self.assertEqual(payload["move_timeout_max"], 3600)
        self.assertIn(120, payload["move_timeout_presets"])

    def test_ui_timeout_is_bounded(self) -> None:
        cfg = Config(game=GameConfig(move_timeout=120), providers={}, engines={})

        with patch.object(web_app, "config", cfg):
            # A stale client may still send max_output_tokens; it is ignored.
            bounded = web_app._apply_ui_game_settings(
                {"move_timeout": 99999, "max_output_tokens": 20480}
            )
            lower_bounded = web_app._apply_ui_game_settings({"move_timeout": 0})

        self.assertEqual(bounded.move_timeout, 3600)
        self.assertFalse(hasattr(bounded, "max_output_tokens"))
        self.assertEqual(lower_bounded.move_timeout, 1)

    def test_ui_accepts_extended_reasoning_efforts(self) -> None:
        cfg = Config(game=GameConfig(), providers={}, engines={})

        with patch.object(web_app, "config", cfg):
            xhigh = web_app._apply_ui_game_settings({"reasoning_effort": "xhigh"})
            top = web_app._apply_ui_game_settings({"reasoning_effort": "max"})
            default = web_app._apply_ui_game_settings({"reasoning_effort": "default"})

        self.assertEqual(xhigh.reasoning_effort, "xhigh")
        self.assertEqual(top.reasoning_effort, "max")
        self.assertIsNone(default.reasoning_effort)


class TournamentMatchFailureStateTests(unittest.TestCase):
    def test_match_failure_updates_match_and_game_snapshots(self) -> None:
        broadcaster = web_app._TournamentBroadcaster()
        broadcaster._apply_payload_to_state(
            {
                "type": "RoundStartEvent",
                "round_num": 1,
                "pairings": [["R1-M1", "Alpha", "Bravo"]],
            }
        )
        broadcaster._apply_payload_to_state(
            {
                "type": "MatchStartEvent",
                "match_id": "R1-M1",
                "white_name": "Alpha",
                "black_name": "Bravo",
                "round_num": 1,
                "game_num": 1,
            }
        )
        broadcaster._apply_payload_to_state(
            {
                "type": "MatchFailedEvent",
                "match_id": "R1-M1",
                "round_num": 1,
                "error": "Engine subprocess unavailable",
                "is_elimination": False,
            }
        )

        match = broadcaster._tournament_state["matches"]["R1-M1"]
        self.assertEqual(match["status"], "failed")
        self.assertFalse(match["thinking"])
        self.assertEqual(match["error"], "Engine subprocess unavailable")

        snapshot = broadcaster.game_snapshot_payload("R1-M1")
        self.assertIsNotNone(snapshot)
        assert snapshot is not None
        self.assertEqual(snapshot["phase"], "over")
        self.assertFalse(snapshot["thinking"])
        self.assertEqual(snapshot["error"], "Engine subprocess unavailable")


if __name__ == "__main__":
    unittest.main()

