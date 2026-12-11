import asyncio
import unittest

from chessharness.players.base import GameState
from chessharness.players.llm import LLMPlayer
from chessharness.providers.base import LLMProvider, Message, ProviderError


class _FakeProvider(LLMProvider):
    def __init__(self, *, supports_vision: bool, chunks: list[str]) -> None:
        self._supports_vision = supports_vision
        self._chunks = chunks
        self.last_messages: list[Message] | None = None
        self.last_stream_kwargs: dict | None = None
        self._last_response_metadata: dict[str, object] | None = None
        self.closed = False

    @property
    def supports_vision(self) -> bool:
        return self._supports_vision

    @property
    def last_response_metadata(self) -> dict[str, object] | None:
        return self._last_response_metadata

    async def complete(
        self,
        messages: list[Message],
        *,
        reasoning_effort: str | None = None,
    ) -> str:
        self.last_messages = messages
        return "".join(self._chunks)

    async def stream(
        self,
        messages: list[Message],
        *,
        reasoning_effort: str | None = None,
    ):
        self.last_messages = messages
        self.last_stream_kwargs = {"reasoning_effort": reasoning_effort}
        for chunk in self._chunks:
            yield chunk

    async def close(self) -> None:
        self.closed = True


class _ImageRejectingProvider(_FakeProvider):
    def __init__(self) -> None:
        super().__init__(supports_vision=True, chunks=[])
        self.calls: list[list[Message]] = []

    async def stream(
        self,
        messages: list[Message],
        *,
        reasoning_effort: str | None = None,
    ):
        self.calls.append(messages)
        if len(self.calls) == 1:
            raise ProviderError(
                "test",
                "image input is not supported",
                kind="image_unsupported",
                retryable=False,
            )
        yield "## Reasoning\nok\n\n## Move\ne4\n"


def _state(**overrides) -> GameState:
    base = dict(
        fen="startpos-fen",
        board_ascii="ASCII-BOARD",
        legal_moves_uci=["e2e4", "d2d4"],
        legal_moves_san=["e4", "d4"],
        move_history_san=[],
        color="white",
        move_number=1,
        board_image_bytes=None,
        attempt_num=1,
        previous_invalid_move=None,
        previous_error=None,
    )
    base.update(overrides)
    return GameState(**base)


class LLMPlayerTests(unittest.IsolatedAsyncioTestCase):
    async def test_streaming_yields_chunks_and_parses_move(self) -> None:
        provider = _FakeProvider(
            supports_vision=True,
            chunks=["## Reasoning\nGood line\n\n", "## Move\ne2e4\n"],
        )
        player = LLMPlayer(name="P", provider=provider)
        queue: asyncio.Queue = asyncio.Queue()

        response = await player.get_move(_state(), chunk_queue=queue)

        chunks: list[str] = []
        while not queue.empty():
            chunks.append(queue.get_nowait())
        self.assertEqual("".join(chunks), response.raw)
        self.assertEqual(response.move, "e2e4")
        self.assertIn("Good line", response.reasoning)
        self.assertEqual(provider.last_stream_kwargs, {"reasoning_effort": None})

    async def test_streaming_applies_reasoning_effort(self) -> None:
        provider = _FakeProvider(
            supports_vision=True,
            chunks=["## Reasoning\nx\n\n## Move\ne2e4\n"],
        )
        player = LLMPlayer(name="P", provider=provider, reasoning_effort="max")

        await player.get_move(_state())
        self.assertEqual(provider.last_stream_kwargs, {"reasoning_effort": "max"})

    async def test_resign_in_move_section_sets_flag(self) -> None:
        provider = _FakeProvider(
            supports_vision=True,
            chunks=["## Reasoning\nMate in 2 is unstoppable.\n\n## Move\n**Resign**\n"],
        )
        player = LLMPlayer(name="P", provider=provider)

        response = await player.get_move(_state())

        self.assertTrue(response.resign)
        self.assertEqual(response.move, "resign")
        self.assertIn("unstoppable", response.reasoning)

    async def test_prose_mentioning_resign_is_not_resignation(self) -> None:
        provider = _FakeProvider(
            supports_vision=True,
            chunks=["## Reasoning\nI will not resign yet.\n\n## Move\ne4 - no reason to resign\n"],
        )
        player = LLMPlayer(name="P", provider=provider)

        response = await player.get_move(_state())

        self.assertFalse(response.resign)
        self.assertEqual(response.move, "e4")

    async def test_close_delegates_to_provider(self) -> None:
        provider = _FakeProvider(supports_vision=True, chunks=[])
        player = LLMPlayer(name="P", provider=provider)

        await player.close()

        self.assertTrue(provider.closed)

    async def test_empty_stream_records_zero_chunks_for_failure_classification(self) -> None:
        provider = _FakeProvider(supports_vision=False, chunks=[])
        player = LLMPlayer(name="P", provider=provider)

        response = await player.get_move(_state())

        self.assertEqual(response.raw, "")
        self.assertEqual(response.provider_metadata["stream_chunk_count"], 0)

    async def test_long_reasoning_without_move_section_does_not_parse_prose_move(self) -> None:
        provider = _FakeProvider(
            supports_vision=True,
            chunks=[
                "## Reasoning\n"
                "White just played c3 to challenge the pawn chain, but the right move is to keep the bind.\n"
                "Pushing to b3 would trap the knight.\n"
            ],
        )
        player = LLMPlayer(name="P", provider=provider)

        response = await player.get_move(_state())

        self.assertEqual(response.move, "")
        self.assertIn("White just played c3", response.reasoning)

    async def test_bare_move_reply_still_parses_without_headers(self) -> None:
        provider = _FakeProvider(supports_vision=True, chunks=["b3"])
        player = LLMPlayer(name="P", provider=provider)

        response = await player.get_move(_state())

        self.assertEqual(response.move, "b3")

    async def test_history_is_carried_between_turns(self) -> None:
        provider = _FakeProvider(
            supports_vision=False,
            chunks=["## Reasoning\nr\n\n## Move\ne2e4\n"],
        )
        player = LLMPlayer(name="P", provider=provider)

        await player.get_move(_state(move_number=1))
        messages = player._build_messages(_state(move_number=2, move_history_san=["e4"]))

        self.assertGreaterEqual(len(messages), 4)
        self.assertEqual(messages[1].role, "user")
        self.assertIn("[Move 1", messages[1].content)
        self.assertEqual(messages[2].role, "assistant")
        self.assertIn("## Move", messages[2].content)

    def test_image_prompt_omits_fen_ascii_when_image_attached(self) -> None:
        provider = _FakeProvider(supports_vision=True, chunks=["ok"])
        player = LLMPlayer(name="P", provider=provider)
        messages = player._build_messages(_state(board_image_bytes=b"png-bytes"))
        user = messages[-1]

        self.assertIsNotNone(user.image_bytes)
        self.assertNotIn("Position (FEN)", user.content)
        self.assertNotIn("ASCII-BOARD", user.content)
        self.assertIn("Board image is attached", user.content)

    def test_text_prompt_used_when_provider_not_vision(self) -> None:
        provider = _FakeProvider(supports_vision=False, chunks=["ok"])
        player = LLMPlayer(name="P", provider=provider)
        messages = player._build_messages(_state(board_image_bytes=b"png-bytes"))
        user = messages[-1]

        self.assertIsNone(user.image_bytes)
        self.assertIn("Position (FEN)", user.content)
        self.assertIn("ASCII-BOARD", user.content)

    async def test_image_rejection_switches_player_to_text_for_rest_of_game(self) -> None:
        provider = _ImageRejectingProvider()
        player = LLMPlayer(name="P", provider=provider)

        await player.get_move(_state(board_image_bytes=b"first-image"))
        await player.get_move(
            _state(
                board_image_bytes=b"second-image",
                move_number=2,
                move_history_san=["e4", "e5"],
            )
        )

        self.assertEqual(len(provider.calls), 3)
        self.assertIsNotNone(provider.calls[0][-1].image_bytes)
        self.assertIsNone(provider.calls[1][-1].image_bytes)
        self.assertIsNone(provider.calls[2][-1].image_bytes)
        self.assertIn("Position (FEN)", provider.calls[2][-1].content)


if __name__ == "__main__":
    unittest.main()
