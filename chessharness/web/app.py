"""
FastAPI application â€” the web UI backend.

Exposes:
  GET  /api/models         List all configured models
  GET  /api/config         Relevant game config for the UI
  WS   /ws/game            Run a game over a WebSocket

In development Vite proxies /api and /ws to this server.
In production FastAPI serves the built frontend from frontend/dist.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import logging.handlers
import os
import shutil
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from copy import deepcopy
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from chessharness.analysis import GameAnalysis, PositionAnalyzer
from chessharness.auth_store import load_auth_tokens, save_auth_tokens
from chessharness.config import REASONING_EFFORTS, ModelEntry, ProviderConfig, load_config
from chessharness.conv_logger import ConversationLogger
from chessharness.events import EvaluationEvent, GameOverEvent, GameStartEvent
from chessharness.game import run_game
from chessharness.logging_context import CorrelationFilter
from chessharness.players import QueuedHumanPlayer, create_player
from chessharness.players.base import (
    DEFAULT_PLAYER_CLOSE_TIMEOUT,
    close_players_bounded,
)
from chessharness.players.llm import LLMPlayer
from chessharness.providers import create_provider
from chessharness.providers.base import ProviderError, close_resource
from chessharness.providers.claude_code import cli_auth_status, find_claude_cli
from chessharness.ratings.manager import RatingManager
from chessharness.ratings.ruleset import STANDARD_RULESET_HASH
from chessharness.ratings.store import RatingStore

config = load_config()
auth_tokens = load_auth_tokens()

# --------------------------------------------------------------------------- #
# Logging                                                                      #
# --------------------------------------------------------------------------- #

_LOG_FILE = Path("./logs/chessharness.log")

def _configure_logging() -> None:
    """Set practical defaults: concise app logs, noisy deps at warning+."""
    app_level_name = os.getenv("CHESSHARNESS_LOG_LEVEL", "INFO").upper()
    app_level = getattr(logging, app_level_name, logging.INFO)
    explicit_file_setting = os.getenv("CHESSHARNESS_LOG_TO_FILE")
    write_file = (
        explicit_file_setting.lower() not in {"0", "false", "no", "off"}
        if explicit_file_setting is not None
        else "pytest" not in sys.modules
    )

    formatter = logging.Formatter(
        "%(asctime)s  %(levelname)-8s  %(name)s  "
        "[game=%(game_id)s tournament=%(tournament_id)s match=%(match_id)s] %(message)s"
    )
    correlation_filter = CorrelationFilter()
    stream_handler = logging.StreamHandler()
    managed_handlers: list[logging.Handler] = [stream_handler]
    if write_file:
        _LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        managed_handlers.append(
            logging.handlers.RotatingFileHandler(
                _LOG_FILE,
                maxBytes=2 * 1024 * 1024,  # 2 MB
                backupCount=3,
                encoding="utf-8",
            )
        )
    for handler in managed_handlers:
        handler.setFormatter(formatter)
        handler.addFilter(correlation_filter)
        setattr(handler, "_chessharness_managed", True)

    chess_logger = logging.getLogger("chessharness")
    chess_logger.setLevel(app_level)
    for old_handler in list(chess_logger.handlers):
        if getattr(old_handler, "_chessharness_managed", False):
            chess_logger.removeHandler(old_handler)
            old_handler.close()
    chess_logger.addHandler(stream_handler)
    if write_file:
        chess_logger.addHandler(managed_handlers[1])
    chess_logger.propagate = False

    for noisy_name in (
        "svglib",
        "reportlab",
        "urllib3",
        "httpx",
        "httpcore",
        "openai",
        "anthropic",
        "google",
        "uvicorn.access",
    ):
        logging.getLogger(noisy_name).setLevel(logging.WARNING)

logger = logging.getLogger("chessharness")


app = FastAPI(title="ChessHarness")


# Rating persistence is deliberately lazy: importing the ASGI app (including
# from tests and CLI tooling) must not create a database on disk.  The
# signature also lets tests or a reloaded config switch database cleanly.
_rating_singleton_lock = threading.Lock()
_rating_manager: RatingManager | None = None
_rating_store_signature: tuple[object, ...] | None = None


def _get_rating_manager() -> RatingManager:
    global _rating_manager, _rating_store_signature

    database_path = str(Path(config.ratings.database_path).resolve())
    signature = (
        database_path,
        config.ratings.pool_id,
        config.ratings.algorithm_version,
        config.ratings.tau,
        config.ratings.benchmark_rd,
    )
    with _rating_singleton_lock:
        if _rating_manager is not None and _rating_store_signature != signature:
            _rating_manager.store.close()
            _rating_manager = None
        if _rating_manager is None:
            store = RatingStore(database_path)
            _rating_manager = RatingManager(store, config)
            _rating_store_signature = signature
        return _rating_manager



_COPILOT_CHAT_PROVIDER = "copilot_chat"
_OPENAI_CHATGPT_PROVIDER = "openai_chatgpt"
# Claude via the local Claude Code CLI (`claude -p`), billed to the CLI's
# logged-in subscription. Auth lives in the CLI, never in auth_store.
_CLAUDE_CODE_PROVIDER = "claude_code"

# GitHub OAuth App client_id for Copilot device flow (same one used by copilot.vim / copilot.lua)
_COPILOT_CLIENT_ID = "Iv1.b507a08c87ecfe98"
_COPILOT_CHAT_API_BASE = "https://api.githubcopilot.com"
_OPENAI_CHATGPT_API_BASE = "https://chatgpt.com/backend-api/codex"
_MAX_TOURNAMENT_REPLAY_EVENTS = 5000
_MAX_GAME_REPLAY_EVENTS = 2000
_MAX_SINGLE_GAME_REPLAY_EVENTS = 2000
_MAX_SUBSCRIBER_QUEUE = 500
_PROVISIONAL_RD = 110.0
# UI guardrails keep an accidentally pasted value from creating an effectively
# unbounded request while still allowing long reasoning runs.
_UI_MOVE_TIMEOUT_MIN = 1
_UI_MOVE_TIMEOUT_MAX = 3600
_UI_MOVE_TIMEOUT_PRESETS = (60, 120, 180, 300, 600, 1200)
_CODEX_AUTH_PATH = Path.home() / ".codex" / "auth.json"


@app.on_event("startup")
async def _startup() -> None:
    """On server start, migrate any stale auth data from older installs."""
    # Keep import-time app/test usage side-effect free.  Tests therefore do
    # not create or rotate the production log file, while an actual ASGI
    # server still gets the same stream/file logging once its lifespan starts.
    _configure_logging()
    changed = False

    # Migrate old provider key names to copilot_chat.
    legacy_keys = [k for k in list(auth_tokens) if k == "copilot" or k.startswith("copilot__")]
    for old_key in legacy_keys:
        suffix = old_key[len("copilot"):]
        new_key = f"{_COPILOT_CHAT_PROVIDER}{suffix}"
        if new_key not in auth_tokens:
            auth_tokens[new_key] = auth_tokens[old_key]
            changed = True
        if old_key in auth_tokens:
            del auth_tokens[old_key]
            changed = True

    # Remove stale base_url metadata from previous experiments.
    legacy_base_url_keys = [
        f"{_COPILOT_CHAT_PROVIDER}__base_url",
        "copilot__base_url",
    ]
    for key in legacy_base_url_keys:
        if auth_tokens.get(key) in {
            "https://api.githubcopilot.com",
            "https://models.inference.ai.azure.com",
        }:
            del auth_tokens[key]
            changed = True

    if changed:
        save_auth_tokens(auth_tokens)


@app.on_event("shutdown")
def _shutdown_rating_store() -> None:
    """Close the lazy SQLite connection on a clean ASGI shutdown."""

    global _rating_manager, _rating_store_signature
    with _rating_singleton_lock:
        if _rating_manager is not None:
            _rating_manager.store.close()
        _rating_manager = None
        _rating_store_signature = None

# All providers the app knows about, independent of config.yaml
_KNOWN_PROVIDERS: dict[str, dict] = {
    "openai":    {"base_url": None},
    _OPENAI_CHATGPT_PROVIDER: {"base_url": _OPENAI_CHATGPT_API_BASE},
    "anthropic": {"base_url": None},
    _CLAUDE_CODE_PROVIDER: {"base_url": None},
    "google":    {"base_url": None},
    _COPILOT_CHAT_PROVIDER: {"base_url": _COPILOT_CHAT_API_BASE},
}


def _canonical_provider_name(name: str) -> str:
    """Map legacy provider ids to the current canonical name."""
    if name == "copilot":
        return _COPILOT_CHAT_PROVIDER
    if name in {"chatgpt", "codex"}:
        return _OPENAI_CHATGPT_PROVIDER
    return name


def _providers_from_config_with_migrations() -> dict[str, ProviderConfig]:
    """Return config providers with legacy copilot renamed to copilot_chat."""
    providers = dict(config.providers)
    if "copilot" in providers and _COPILOT_CHAT_PROVIDER not in providers:
        legacy = providers.pop("copilot")
        providers[_COPILOT_CHAT_PROVIDER] = replace(legacy, base_url=_COPILOT_CHAT_API_BASE)
    elif _COPILOT_CHAT_PROVIDER in providers:
        providers[_COPILOT_CHAT_PROVIDER] = replace(
            providers[_COPILOT_CHAT_PROVIDER],
            base_url=_COPILOT_CHAT_API_BASE,
        )
        providers.pop("copilot", None)
    if _OPENAI_CHATGPT_PROVIDER in providers:
        p = providers[_OPENAI_CHATGPT_PROVIDER]
        providers[_OPENAI_CHATGPT_PROVIDER] = replace(
            p,
            base_url=(p.base_url or _OPENAI_CHATGPT_API_BASE),
        )
    return providers


def _copilot_chat_openai_headers() -> dict[str, str]:
    return {
        "Editor-Version": "vscode/1.95.3",
        "Editor-Plugin-Version": "copilot-chat/0.22.1",
        "Copilot-Integration-Id": "vscode-chat",
    }


def _providers_with_auth_overrides() -> dict[str, ProviderConfig]:
    """Build the runtime provider map: models from config.yaml, tokens from auth_store."""
    providers = _providers_from_config_with_migrations()
    for provider_name, info in _KNOWN_PROVIDERS.items():
        token = auth_tokens.get(provider_name)
        if not token:
            continue
        base_url = auth_tokens.get(f"{provider_name}__base_url") or info.get("base_url")
        if provider_name in providers:
            # Provider defined in config.yaml: inject the stored token (and base_url if set).
            p = replace(providers[provider_name], bearer_token=token)
            if base_url:
                p = replace(p, base_url=base_url)
            providers[provider_name] = p
        # Providers authenticated via UI but absent from config.yaml have no model list,
        # so they won't appear in the dropdown â€” the user must add them to config.yaml.
    return providers


def _find_model_entry(
    providers_cfg: dict[str, ProviderConfig],
    provider_name: str,
    model_id: str,
) -> ModelEntry | None:
    prov = providers_cfg.get(provider_name)
    if prov is None:
        return None
    for model in prov.models:
        if model.id == model_id:
            return model
    return None


def _claude_code_status_sync() -> tuple[bool, str | None]:
    """Return (logged_in, detail) for the local Claude Code CLI."""
    if not find_claude_cli():
        return False, "Claude Code CLI not found. Install Claude Code first."
    status = cli_auth_status()
    if not status:
        return False, "Could not read `claude auth status`."
    if not status.get("loggedIn"):
        return False, "Claude Code is not logged in. Run `claude auth login`."
    return True, None


async def _claude_code_status() -> tuple[bool, str | None]:
    return await asyncio.to_thread(_claude_code_status_sync)


def _provider_connected(provider_name: str) -> bool:
    provider_name = _canonical_provider_name(provider_name)
    if provider_name == _CLAUDE_CODE_PROVIDER:
        return _claude_code_status_sync()[0]
    providers_cfg = _providers_from_config_with_migrations()
    prov = providers_cfg.get(provider_name)
    return bool((prov and prov.auth_token) or auth_tokens.get(provider_name))


def _engine_available(path: str) -> bool:
    candidate = Path(path)
    return candidate.is_file() if candidate.parent != Path(".") else shutil.which(path) is not None


def _analysis_available(cfg=None) -> bool:
    cfg = cfg or config
    return cfg.stockfish.analysis.enabled and _engine_available(cfg.stockfish_path)


def _new_game_analysis(cfg, on_evaluation) -> GameAnalysis | None:
    """Background evaluation-bar analysis for one game, if Stockfish is available."""
    if not _analysis_available(cfg):
        return None
    return GameAnalysis(PositionAnalyzer.from_config(cfg), on_evaluation, log=logger)


def _evaluation_payload(evaluation: EvaluationEvent) -> dict:
    return {"type": "EvaluationEvent", **dataclasses.asdict(evaluation)}


def _evaluation_state_entry(payload: dict) -> dict:
    return {
        key: payload.get(key)
        for key in (
            "ply", "cp", "mate", "win_chance", "depth",
            "best_move_uci", "best_move_san", "terminal",
        )
    }


def _with_evaluation(state: dict, payload: dict) -> dict:
    ply = payload.get("ply")
    if not isinstance(ply, int):
        return state
    evaluations = dict(state.get("evaluations") or {})
    evaluations[str(ply)] = _evaluation_state_entry(payload)
    return {**state, "evaluations": evaluations}


# Keep references to analysis drain tasks so they are not garbage collected.
_analysis_tasks: set[asyncio.Task] = set()


def _finish_analysis_in_background(analysis: GameAnalysis | None) -> None:
    if analysis is None:
        return
    task = asyncio.create_task(analysis.finish())
    _analysis_tasks.add(task)
    task.add_done_callback(_analysis_tasks.discard)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_timestamp_utc(value: object) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        # Handle both seconds and milliseconds epoch values.
        seconds = float(value)
        if seconds > 10_000_000_000:
            seconds /= 1000.0
        return datetime.fromtimestamp(seconds, tz=timezone.utc)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    return None


def _load_codex_auth_payload() -> dict | None:
    """Read ~/.codex/auth.json if present and valid."""
    if not _CODEX_AUTH_PATH.exists():
        return None
    try:
        raw = _CODEX_AUTH_PATH.read_text(encoding="utf-8")
        data = json.loads(raw)
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _extract_codex_openai_token(payload: dict) -> str:
    """Extract the best OpenAI credential from Codex auth payload."""
    api_key = payload.get("OPENAI_API_KEY")
    if isinstance(api_key, str) and api_key.strip():
        return api_key.strip()

    tokens = payload.get("tokens")
    if isinstance(tokens, dict):
        access_token = tokens.get("access_token")
        if isinstance(access_token, str) and access_token.strip():
            return access_token.strip()

    return ""


async def _copilot_chat_exchange_token(github_token: str) -> dict:
    """Exchange a GitHub token for a short-lived Copilot Chat access token."""
    result = await _github_http(
        "GET",
        "https://api.github.com/copilot_internal/v2/token",
        token=github_token,
    )
    if "token" not in result:
        raise RuntimeError(result.get("message", "No token in Copilot exchange response"))
    return result


async def _ensure_copilot_chat_access_token(*, force_refresh: bool = False) -> None:
    """Refresh cached Copilot Chat token from the stored GitHub token when needed."""
    provider = _COPILOT_CHAT_PROVIDER
    github_token = auth_tokens.get(f"{provider}__github_token")
    if not github_token:
        return

    expires_at = _parse_timestamp_utc(auth_tokens.get(f"{provider}__expires_at"))
    cached_token = auth_tokens.get(provider)
    if (
        not force_refresh
        and cached_token
        and expires_at is not None
        and expires_at > (_utc_now() + timedelta(minutes=2))
    ):
        return

    exchange = await _copilot_chat_exchange_token(github_token)
    access_token = str(exchange["token"]).strip()
    if not access_token:
        raise RuntimeError("Copilot exchange returned an empty token")

    parsed_expiry = (
        _parse_timestamp_utc(exchange.get("expires_at"))
        or (_utc_now() + timedelta(seconds=int(exchange.get("expires_in", 1800))))
    )
    auth_tokens[provider] = access_token
    auth_tokens[f"{provider}__github_token"] = github_token
    auth_tokens[f"{provider}__expires_at"] = parsed_expiry.isoformat()
    save_auth_tokens(auth_tokens)


async def _providers_with_auth_overrides_async() -> dict[str, ProviderConfig]:
    try:
        await _ensure_copilot_chat_access_token()
    except Exception as exc:
        logger.warning("Copilot Chat token refresh failed: %s", exc)
    return _providers_with_auth_overrides()


def _make_copilot_token_refresher():
    """Return an async callable that refreshes the Copilot token and returns it.

    Passed to OpenAIProvider so it can proactively refresh before each request
    and reactively force-refresh on 401 errors during a game.
    """
    async def _refresher(force: bool = False) -> str:
        try:
            await _ensure_copilot_chat_access_token(force_refresh=force)
        except Exception as exc:
            logger.warning("Copilot token refresh failed (force=%s): %s", force, exc)
        return auth_tokens.get(_COPILOT_CHAT_PROVIDER, "")
    return _refresher


def _make_openai_chatgpt_token_refresher():
    """Return an async callable that reloads token from ~/.codex/auth.json when available."""
    async def _refresher(force: bool = False) -> str:
        # Refresh from local Codex auth only if this provider was connected via Codex import.
        if auth_tokens.get(f"{_OPENAI_CHATGPT_PROVIDER}__source") == "codex_auth":
            payload = _load_codex_auth_payload()
            if isinstance(payload, dict):
                token = _extract_codex_openai_token(payload)
                if token:
                    auth_tokens[_OPENAI_CHATGPT_PROVIDER] = token
                    save_auth_tokens(auth_tokens)
                    return token
        return auth_tokens.get(_OPENAI_CHATGPT_PROVIDER, "")
    return _refresher


async def _verify_token(provider_name: str, providers_cfg: dict[str, ProviderConfig]) -> bool:
    """Verify a provider token is valid via a lightweight API call."""
    ok, _, _ = await _verify_token_detailed(provider_name, providers_cfg)
    return ok


def _looks_like_auth_error(exc: Exception | str) -> bool:
    text = str(exc).lower()
    auth_markers = (
        "401",
        "403",
        "unauthorized",
        "forbidden",
        "authentication",
        "auth error",
        "invalid api key",
        "api key not valid",
        "invalid token",
        "bad credentials",
        "permission denied",
    )
    return any(marker in text for marker in auth_markers)


def _google_error_kind(data: dict) -> str:
    err = data.get("error")
    if isinstance(err, dict):
        code = int(err.get("code", 0) or 0)
        status = str(err.get("status", "")).upper()
        message = str(err.get("message", "")).lower()
        if code in {401, 403} or status in {"UNAUTHENTICATED", "PERMISSION_DENIED"}:
            return "auth"
        if "api key not valid" in message or "invalid api key" in message:
            return "auth"
    return "upstream"


async def _verify_token_detailed(
    provider_name: str,
    providers_cfg: dict[str, ProviderConfig],
) -> tuple[bool, str | None, str | None]:
    """Return (ok, failure_kind, detail) where failure_kind is 'auth' or 'upstream'."""
    if provider_name == _CLAUDE_CODE_PROVIDER:
        ok, detail = await _claude_code_status()
        return ok, (None if ok else "auth"), detail
    prov = providers_cfg.get(provider_name)
    if not prov or not prov.auth_token:
        return False, "auth", "Missing token"
    token = prov.auth_token
    probe_client: object | None = None
    try:
        async with asyncio.timeout(8):
            if provider_name == "anthropic":
                import anthropic as _anthropic
                probe_client = _anthropic.AsyncAnthropic(api_key=token)
                await probe_client.models.list()  # type: ignore[union-attr]
            elif provider_name == _OPENAI_CHATGPT_PROVIDER:
                from openai import AsyncOpenAI
                probe_client = AsyncOpenAI(api_key=token, base_url=prov.base_url)
                probe_model = (
                    prov.models[0].id
                    if prov.models
                    else "gpt-5-codex"
                )
                await probe_client.responses.create(  # type: ignore[union-attr]
                    model=probe_model,
                    input=[{"role": "user", "content": [{"type": "input_text", "text": "ping"}]}],
                    max_output_tokens=8,
                    store=False,
                )
            elif provider_name == "google":
                url = (
                    "https://generativelanguage.googleapis.com/v1beta/models?"
                    + urllib.parse.urlencode({"key": token})
                )
                data = await _http_get(url)
                if isinstance(data, dict) and "error" in data:
                    return False, _google_error_kind(data), str(data.get("error", data))
                if not isinstance(data, dict) or "models" not in data:
                    return False, "upstream", f"Unexpected Google response: {type(data).__name__}"
            elif provider_name == _COPILOT_CHAT_PROVIDER:
                # Support either a GitHub token (exchange first) or a direct Copilot token.
                try:
                    exchange = await _copilot_chat_exchange_token(token)
                    if "token" in exchange:
                        return True, None, None
                except Exception:
                    from openai import AsyncOpenAI
                    probe_client = AsyncOpenAI(
                        api_key=token,
                        base_url=prov.base_url,
                        default_headers=_copilot_chat_openai_headers(),
                    )
                    await probe_client.models.list()  # type: ignore[union-attr]
            else:
                # openai, kimi, groq, openrouter, â€¦
                from openai import AsyncOpenAI
                probe_client = AsyncOpenAI(api_key=token, base_url=prov.base_url)
                await probe_client.models.list()  # type: ignore[union-attr]
        return True, None, None
    except Exception as exc:
        kind = "auth" if _looks_like_auth_error(exc) else "upstream"
        return False, kind, str(exc)
    finally:
        if probe_client is not None:
            try:
                await close_resource(probe_client)
            except Exception:
                logger.warning("Provider token probe cleanup failed", exc_info=True)


def _to_json(data: dict) -> str:
    """json.dumps with datetime â†’ ISO-string support."""
    def _default(obj: object) -> str:
        if isinstance(obj, (datetime, date)):
            return obj.isoformat()
        raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")
    return json.dumps(data, default=_default)

_DIST = Path(__file__).parent.parent.parent / "frontend" / "dist"


# --------------------------------------------------------------------------- #
# REST                                                                         #
# --------------------------------------------------------------------------- #

def _rating_projection_id() -> str:
    return f"{config.ratings.pool_id}:{config.ratings.algorithm_version}"


def _rating_records(
    store: RatingStore,
    algorithm_version: str,
) -> dict[str, dict[str, int]]:
    """Aggregate W-D-L from the immutable rated-game ledger."""

    records: dict[str, dict[str, int]] = {}

    def record_for(competitor_id: str) -> dict[str, int]:
        return records.setdefault(
            competitor_id, {"wins": 0, "draws": 0, "losses": 0}
        )

    for game in store.list_games(rated=True):
        if game.ruleset_id != config.ratings.pool_id:
            continue
        batch = store.get_batch(game.batch_id) if game.batch_id else None
        if (
            batch is None
            or batch.status != "finalized"
            or batch.algorithm_version != algorithm_version
            or batch.ruleset_hash != STANDARD_RULESET_HASH
            or game.ruleset_hash != STANDARD_RULESET_HASH
        ):
            continue
        white = record_for(game.white_competitor_id)
        black = record_for(game.black_competitor_id)
        if game.result == "1-0":
            white["wins"] += 1
            black["losses"] += 1
        elif game.result == "0-1":
            black["wins"] += 1
            white["losses"] += 1
        elif game.result == "1/2-1/2":
            white["draws"] += 1
            black["draws"] += 1
    return records


def _configured_engine_by_competitor_id(competitor_id: str):
    return next(
        (
            profile
            for profile in config.engines.values()
            if profile.competitor_id == competitor_id
        ),
        None,
    )


def _rating_row(store: RatingStore, current, records: dict[str, dict[str, int]]) -> dict:
    competitor = store.get_competitor(current.competitor_id)
    record = records.get(
        current.competitor_id, {"wins": 0, "draws": 0, "losses": 0}
    )
    last_change = None
    if current.last_batch_id:
        last_change = next(
            (
                change
                for change in store.get_rating_changes(
                    current.last_batch_id,
                    algorithm_version=current.algorithm_version,
                )
                if change.competitor_id == current.competitor_id
            ),
            None,
        )
    engine_profile = _configured_engine_by_competitor_id(current.competitor_id)
    is_anchor = bool(competitor and competitor.is_anchor)
    return {
        "competitor_id": current.competitor_id,
        "name": competitor.display_name if competitor else current.competitor_id,
        "kind": competitor.kind if competitor else "unknown",
        "rating": current.rating,
        "rd": current.rd,
        "volatility": current.volatility,
        "games": (
            record["wins"] + record["draws"] + record["losses"]
            if is_anchor
            else current.games_played
        ),
        **record,
        "is_anchor": is_anchor,
        "is_provisional": current.rd > _PROVISIONAL_RD,
        "rating_change": (
            current.rating - last_change.pre_rating if last_change else None
        ),
        "last_batch_id": current.last_batch_id,
        "updated_at": current.updated_at,
        "available": (
            _engine_available(engine_profile.path) if engine_profile else True
        ),
    }

@app.get("/api/models")
def get_models():
    providers_cfg = _providers_with_auth_overrides()
    models = [
        {
            "provider": provider,
            "id": m.id,
            "name": m.name,
            "supports_vision": m.supports_vision,
            "kind": "llm",
            "available": True,
        }
        for provider, prov in providers_cfg.items()
        for m in prov.models
    ]
    models.extend(
        {
            "provider": "engine",
            "id": profile.id,
            "name": profile.name,
            "supports_vision": False,
            "kind": "engine",
            "available": _engine_available(profile.path),
            "uci_elo": profile.uci_elo if profile.limit_strength else None,
            "limit_strength": profile.limit_strength,
            "builtin": profile.builtin,
            "nodes": profile.nodes,
        }
        for profile in config.engines.values()
    )
    return models


@app.get("/api/config")
def get_config():
    return {
        "max_retries": config.game.max_retries,
        "show_legal_moves": config.game.show_legal_moves,
        "board_input": config.game.board_input,
        "annotate_pgn": config.game.annotate_pgn,
        "reasoning_effort": config.game.reasoning_effort,
        "move_timeout": config.game.move_timeout,
        "move_timeout_min": _UI_MOVE_TIMEOUT_MIN,
        "move_timeout_max": _UI_MOVE_TIMEOUT_MAX,
        "move_timeout_presets": list(_UI_MOVE_TIMEOUT_PRESETS),
        "starting_fen": config.game.starting_fen,
        "ratings": {
            "enabled": config.ratings.enabled,
            "pool_id": config.ratings.pool_id,
            "algorithm_version": config.ratings.algorithm_version,
            "provisional_rd": _PROVISIONAL_RD,
        },
        "engines": [
            {
                "id": profile.id,
                "name": profile.name,
                "available": _engine_available(profile.path),
                "uci_elo": profile.uci_elo,
                "limit_strength": profile.limit_strength,
                "nodes": profile.nodes,
                "threads": profile.threads,
                "hash_mb": profile.hash_mb,
                "competitor_id": profile.competitor_id,
            }
            for profile in config.engines.values()
        ],
        "analysis": {
            "enabled": config.stockfish.analysis.enabled,
            "available": (
                config.stockfish.analysis.enabled
                and _engine_available(config.stockfish_path)
            ),
            "depth": config.stockfish.analysis.depth,
            "time": config.stockfish.analysis.time,
        },
    }


@app.get("/api/ratings")
def get_ratings():
    if not config.ratings.enabled:
        return {
            "enabled": False,
            "pool_id": config.ratings.pool_id,
            "algorithm_version": config.ratings.algorithm_version,
            "ratings": [],
        }

    store = _get_rating_manager().store
    projection_id = _rating_projection_id()
    records = _rating_records(store, projection_id)
    rows = [
        _rating_row(store, current, records)
        for current in store.list_current_ratings(algorithm_version=projection_id)
    ]

    # Make configured anchors visible before their first benchmark game.  This
    # is a presentation-only seed; the durable row is created by begin_batch.
    known_ids = {row["competitor_id"] for row in rows}
    for profile in config.engines.values():
        # Built-in ladder levels appear once they have played a rated game.
        if profile.competitor_id in known_ids or profile.builtin or not profile.is_anchor:
            continue
        rows.append(
            {
                "competitor_id": profile.competitor_id,
                "name": profile.name,
                "kind": "engine",
                "rating": float(profile.uci_elo),
                "rd": config.ratings.benchmark_rd,
                "volatility": 0.06,
                "games": 0,
                "wins": 0,
                "draws": 0,
                "losses": 0,
                "is_anchor": True,
                "is_provisional": False,
                "rating_change": None,
                "last_batch_id": None,
                "updated_at": None,
                "available": _engine_available(profile.path),
            }
        )
    rows.sort(key=lambda row: (-float(row["rating"]), str(row["competitor_id"])))
    return {
        "enabled": True,
        "pool_id": config.ratings.pool_id,
        "algorithm_version": config.ratings.algorithm_version,
        "ratings": rows,
    }


@app.get("/api/ratings/{competitor_id:path}/history")
def get_rating_history(competitor_id: str):
    if not config.ratings.enabled:
        raise HTTPException(status_code=404, detail="Ratings are disabled")

    store = _get_rating_manager().store
    projection_id = _rating_projection_id()
    competitor = store.get_competitor(competitor_id)
    current = store.get_current_rating(
        competitor_id, algorithm_version=projection_id
    )
    engine_profile = _configured_engine_by_competitor_id(competitor_id)
    if competitor is None and current is None and engine_profile is None:
        raise HTTPException(status_code=404, detail="Unknown competitor")

    history = []
    for batch in reversed(store.list_batches(status="finalized")):
        if batch.algorithm_version != projection_id:
            continue
        change = next(
            (
                item
                for item in store.get_rating_changes(
                    batch.batch_id, algorithm_version=projection_id
                )
                if item.competitor_id == competitor_id
            ),
            None,
        )
        if change is None:
            continue
        history.append(
            {
                "batch_id": batch.batch_id,
                "finalized_at": batch.finalized_at,
                "rating_before": change.pre_rating,
                "rating_after": change.post_rating,
                "rating_change": change.post_rating - change.pre_rating,
                "rd_before": change.pre_rd,
                "rd_after": change.post_rd,
                "volatility_before": change.pre_volatility,
                "volatility_after": change.post_volatility,
                "games_before": change.pre_games_played,
                "games_after": change.post_games_played,
            }
        )

    is_anchor = bool(
        (competitor and competitor.is_anchor)
        or (engine_profile is not None and engine_profile.is_anchor)
    )
    record = _rating_records(store, projection_id).get(
        competitor_id, {"wins": 0, "draws": 0, "losses": 0}
    )
    return {
        "competitor_id": competitor_id,
        "name": (
            competitor.display_name
            if competitor
            else engine_profile.name if engine_profile else competitor_id
        ),
        "kind": competitor.kind if competitor else "engine",
        "is_anchor": is_anchor,
        "current": (
            {
                "rating": current.rating,
                "rd": current.rd,
                "volatility": current.volatility,
                "games": (
                    record["wins"] + record["draws"] + record["losses"]
                    if is_anchor
                    else current.games_played
                ),
                "updated_at": current.updated_at,
            }
            if current
            else {
                "rating": float(engine_profile.uci_elo) if is_anchor else 1500.0,
                "rd": config.ratings.benchmark_rd if is_anchor else 350.0,
                "volatility": 0.06,
                "games": 0,
                "updated_at": None,
            }
        ),
        "history": history,
    }


# --------------------------------------------------------------------------- #
# GitHub helpers                                                               #
# --------------------------------------------------------------------------- #

async def _github_http(
    method: str,
    url: str,
    *,
    data: dict | None = None,
    token: str | None = None,
) -> dict:
    """Async GitHub API call using asyncio.to_thread + stdlib urllib (no extra deps)."""

    def _do() -> dict:
        headers: dict[str, str] = {
            "Accept": "application/json",
            "User-Agent": "ChessHarness/1.0",
        }
        if token:
            headers["Authorization"] = f"token {token}"
        encoded: bytes | None = None
        if data is not None:
            encoded = urllib.parse.urlencode(data).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        req = urllib.request.Request(url, data=encoded, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            body = exc.read()
            try:
                return json.loads(body)
            except Exception:
                raise RuntimeError(f"GitHub HTTP {exc.code}: {body[:200]}") from exc

    return await asyncio.to_thread(_do)


async def _http_get(
    url: str,
    *,
    bearer_token: str | None = None,
    api_key_header: str | None = None,
    api_key: str | None = None,
    extra_headers: dict[str, str] | None = None,
) -> dict | list:
    """Generic async HTTP GET via stdlib urllib (no extra deps)."""

    def _do() -> dict | list:
        headers: dict[str, str] = {
            "Accept": "application/json",
            "User-Agent": "ChessHarness/1.0",
        }
        if bearer_token:
            headers["Authorization"] = f"Bearer {bearer_token}"
        if api_key_header and api_key:
            headers[api_key_header] = api_key
        if extra_headers:
            headers.update(extra_headers)
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            body = exc.read()
            try:
                return json.loads(body)
            except Exception:
                raise RuntimeError(f"HTTP {exc.code}: {body[:200]}") from exc

    return await asyncio.to_thread(_do)


# --------------------------------------------------------------------------- #
# Auth                                                                         #
# --------------------------------------------------------------------------- #

@app.get("/api/auth/providers")
async def get_auth_providers():
    providers_cfg = await _providers_with_auth_overrides_async()
    # Always show all known providers plus any extras defined in config.yaml
    provider_names = sorted(
        {_canonical_provider_name(name) for name in (set(_KNOWN_PROVIDERS) | set(config.providers))}
    )

    async def check(name: str) -> dict:
        # Codex-imported ChatGPT tokens can fail strict verification despite being
        # usable for Codex responses. Treat stored Codex auth as connected.
        if (
            name == _OPENAI_CHATGPT_PROVIDER
            and auth_tokens.get(_OPENAI_CHATGPT_PROVIDER)
            and auth_tokens.get(f"{_OPENAI_CHATGPT_PROVIDER}__source") == "codex_auth"
        ):
            return {"provider": name, "connected": True}

        ok, kind, detail = await _verify_token_detailed(name, providers_cfg)
        if not ok and kind == "upstream":
            logger.warning(
                "Provider connectivity check failed due to upstream error [provider=%s]: %s",
                name,
                detail,
            )
        return {"provider": name, "connected": ok}

    rows = await asyncio.gather(*[check(name) for name in provider_names])
    rows.append(
        {
            "provider": "engine",
            "connected": any(_engine_available(profile.path) for profile in config.engines.values()),
        }
    )
    return rows


@app.post("/api/auth/connect")
async def connect_auth(payload: dict):
    provider = _canonical_provider_name(str(payload.get("provider", "")).strip())
    token = str(payload.get("token", "")).strip()
    if not provider:
        raise HTTPException(status_code=400, detail="provider is required")
    if provider not in _KNOWN_PROVIDERS and provider not in config.providers:
        raise HTTPException(status_code=404, detail=f"Unknown provider: {provider}")
    if provider == _CLAUDE_CODE_PROVIDER:
        # No token: "connecting" just re-checks the CLI's own login.
        ok, detail = await _claude_code_status()
        if not ok:
            raise HTTPException(status_code=401, detail=detail)
        return {"provider": provider, "connected": True}
    if not token:
        raise HTTPException(status_code=400, detail="token is required")

    # Build a temporary ProviderConfig with the candidate token and verify it
    providers_from_cfg = _providers_from_config_with_migrations()
    if provider in providers_from_cfg:
        test_cfg = {**providers_from_cfg, provider: replace(providers_from_cfg[provider], bearer_token=token)}
    else:
        test_cfg = {provider: ProviderConfig(
            bearer_token=token,
            base_url=_KNOWN_PROVIDERS[provider].get("base_url"),
        )}
    verified, failure_kind, failure_detail = await _verify_token_detailed(provider, test_cfg)
    if not verified:
        if provider == _OPENAI_CHATGPT_PROVIDER:
            logger.warning(
                "Proceeding with %s token despite failed verification [kind=%s detail=%s]",
                provider,
                failure_kind,
                failure_detail,
            )
            auth_tokens[f"{provider}__source"] = "manual"
            auth_tokens[provider] = token
            save_auth_tokens(auth_tokens)
            return {"provider": provider, "connected": True, "verified": False}
        if failure_kind == "auth":
            raise HTTPException(status_code=401, detail=f"Token verification failed for {provider}")
        logger.warning(
            "Token verification upstream failure [provider=%s]: %s",
            provider,
            failure_detail,
        )
        raise HTTPException(
            status_code=502,
            detail=f"Could not verify token for {provider} due to upstream/provider error. Please try again.",
        )

    if provider == _COPILOT_CHAT_PROVIDER:
        # Prefer GitHub token -> Copilot token exchange; accept direct Copilot token as fallback.
        exchanged = False
        try:
            me = await _github_http("GET", "https://api.github.com/user", token=token)
            if "login" in me:
                exchange = await _copilot_chat_exchange_token(token)
                access_token = str(exchange["token"]).strip()
                expires_at = (
                    _parse_timestamp_utc(exchange.get("expires_at"))
                    or (_utc_now() + timedelta(seconds=int(exchange.get("expires_in", 1800))))
                )
                auth_tokens[provider] = access_token
                auth_tokens[f"{provider}__github_token"] = token
                auth_tokens[f"{provider}__expires_at"] = expires_at.isoformat()
                exchanged = True
        except Exception:
            exchanged = False
        if not exchanged:
            auth_tokens[provider] = token
            auth_tokens.pop(f"{provider}__github_token", None)
            auth_tokens.pop(f"{provider}__expires_at", None)
    else:
        auth_tokens[provider] = token
    save_auth_tokens(auth_tokens)
    return {"provider": provider, "connected": True}


@app.post("/api/auth/disconnect")
def disconnect_auth(payload: dict):
    provider = _canonical_provider_name(str(payload.get("provider", "")).strip())
    if not provider:
        raise HTTPException(status_code=400, detail="provider is required")

    # Remove token + any device-flow metadata keys (e.g. copilot__base_url)
    keys_to_remove = [k for k in auth_tokens if k == provider or k.startswith(f"{provider}__")]
    for k in keys_to_remove:
        del auth_tokens[k]
    if keys_to_remove:
        save_auth_tokens(auth_tokens)
    return {"provider": provider, "connected": _provider_connected(provider)}


@app.post("/api/auth/openai/codex/connect")
async def connect_openai_from_codex():
    """Import OpenAI auth from local Codex login (~/.codex/auth.json)."""
    payload = _load_codex_auth_payload()
    if payload is None:
        raise HTTPException(
            status_code=404,
            detail="Codex auth file not found. Run `codex login` first.",
        )

    token = _extract_codex_openai_token(payload)
    if not token:
        raise HTTPException(
            status_code=400,
            detail="Codex auth file does not contain an OpenAI token.",
        )

    providers_from_cfg = _providers_from_config_with_migrations()
    if "openai" in providers_from_cfg:
        test_cfg = {
            **providers_from_cfg,
            "openai": replace(providers_from_cfg["openai"], bearer_token=token),
        }
    else:
        test_cfg = {"openai": ProviderConfig(bearer_token=token)}

    verified, failure_kind, failure_detail = await _verify_token_detailed("openai", test_cfg)
    if not verified:
        logger.warning(
            "Codex OpenAI token import proceeding without verification [kind=%s detail=%s]",
            failure_kind,
            failure_detail,
        )

    auth_tokens["openai"] = token
    auth_tokens["openai__source"] = "codex_auth"
    save_auth_tokens(auth_tokens)
    return {
        "provider": "openai",
        "connected": True,
        "source": "codex",
        "verified": bool(verified),
    }


@app.post("/api/auth/openai_chatgpt/codex/connect")
@app.post("/api/auth/chatgpt/codex/connect")
async def connect_openai_chatgpt_from_codex():
    """Import ChatGPT/Codex auth from local Codex login (~/.codex/auth.json)."""
    payload = _load_codex_auth_payload()
    if payload is None:
        raise HTTPException(
            status_code=404,
            detail="Codex auth file not found. Run `codex login` first.",
        )

    token = _extract_codex_openai_token(payload)
    if not token:
        raise HTTPException(
            status_code=400,
            detail="Codex auth file does not contain a usable token.",
        )

    providers_from_cfg = _providers_from_config_with_migrations()
    if _OPENAI_CHATGPT_PROVIDER in providers_from_cfg:
        test_cfg = {
            **providers_from_cfg,
            _OPENAI_CHATGPT_PROVIDER: replace(
                providers_from_cfg[_OPENAI_CHATGPT_PROVIDER],
                bearer_token=token,
            ),
        }
    else:
        test_cfg = {
            _OPENAI_CHATGPT_PROVIDER: ProviderConfig(
                bearer_token=token,
                base_url=_OPENAI_CHATGPT_API_BASE,
            )
        }

    verified, failure_kind, failure_detail = await _verify_token_detailed(
        _OPENAI_CHATGPT_PROVIDER,
        test_cfg,
    )
    if not verified:
        logger.warning(
            "Codex ChatGPT token import proceeding without verification [kind=%s detail=%s]",
            failure_kind,
            failure_detail,
        )

    auth_tokens[_OPENAI_CHATGPT_PROVIDER] = token
    auth_tokens[f"{_OPENAI_CHATGPT_PROVIDER}__source"] = "codex_auth"
    save_auth_tokens(auth_tokens)
    return {
        "provider": _OPENAI_CHATGPT_PROVIDER,
        "connected": True,
        "source": "codex",
        "verified": bool(verified),
    }


@app.post("/api/auth/copilot_chat/device/start")
@app.post("/api/auth/copilot/device/start")
async def copilot_device_start():
    """Begin GitHub device-authorization flow for Copilot."""

    try:
        result = await _github_http(
            "POST",
            "https://github.com/login/device/code",
            data={"client_id": _COPILOT_CLIENT_ID, "scope": "read:user"},
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"GitHub error: {exc}") from exc

    if "error" in result:
        raise HTTPException(
            status_code=400,
            detail=result.get("error_description", result["error"]),
        )

    return {
        "device_code": result["device_code"],
        "user_code": result["user_code"],
        "verification_uri": result.get("verification_uri", "https://github.com/login/device"),
        "expires_in": result["expires_in"],
        "interval": result.get("interval", 5),
    }


@app.post("/api/auth/copilot_chat/device/poll")
@app.post("/api/auth/copilot/device/poll")
async def copilot_device_poll(payload: dict):
    """Poll GitHub to check if the user has authorized the device code."""
    device_code = str(payload.get("device_code", "")).strip()
    if not device_code:
        raise HTTPException(status_code=400, detail="device_code is required")

    try:
        result = await _github_http(
            "POST",
            "https://github.com/login/oauth/access_token",
            data={
                "client_id": _COPILOT_CLIENT_ID,
                "device_code": device_code,
                "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            },
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"GitHub error: {exc}") from exc

    error = result.get("error")
    if error in ("authorization_pending", "slow_down"):
        return {"status": "pending"}
    if error == "expired_token":
        return {"status": "expired"}
    if error:
        return {"status": "error", "error": result.get("error_description", error)}

    github_token = result.get("access_token")
    if not github_token:
        return {"status": "error", "error": "No access_token in GitHub response"}

    try:
        exchange = await _copilot_chat_exchange_token(github_token)
        access_token = str(exchange["token"]).strip()
        expires_at = (
            _parse_timestamp_utc(exchange.get("expires_at"))
            or (_utc_now() + timedelta(seconds=int(exchange.get("expires_in", 1800))))
        )
    except Exception as exc:
        return {"status": "error", "error": f"Copilot token exchange failed: {exc}"}

    auth_tokens[_COPILOT_CHAT_PROVIDER] = access_token
    auth_tokens[f"{_COPILOT_CHAT_PROVIDER}__github_token"] = github_token
    auth_tokens[f"{_COPILOT_CHAT_PROVIDER}__expires_at"] = expires_at.isoformat()
    save_auth_tokens(auth_tokens)

    return {"status": "connected"}


# --------------------------------------------------------------------------- #
# Tournament broadcast                                                         #
# --------------------------------------------------------------------------- #

import dataclasses as _dc

from chessharness.tournaments import (
    KnockoutTournament,
    StandingEntry,
    TournamentParticipant,
    create_tournament,
)
from chessharness.tournaments.events import (
    MatchCompleteEvent,
    MatchGameEvent,
    TournamentCompleteEvent,
    TournamentEvent,
)


class _TournamentBroadcaster:
    """
    Singleton that manages the active tournament and its WebSocket subscribers.

    Two subscription types:
      - all_subscribers  : receive every TournamentEvent (for the overview page)
      - game_subscribers : receive per-match GameEvents only (for the detail view)

    A replay log is kept per match so late-connecting clients catch up instantly.
    """

    def __init__(self) -> None:
        self._all_subs: list[asyncio.Queue] = []
        self._game_subs: dict[str, list[asyncio.Queue]] = {}
        self._game_log: dict[str, deque[dict]] = {}   # match_id -> serialised events (bounded)
        self._tournament_log: deque[dict] = deque(maxlen=_MAX_TOURNAMENT_REPLAY_EVENTS)
        self._tournament_state: dict = self._initial_tournament_state()
        self._game_state: dict[str, dict] = {}
        self._pgns: list[str] = []                    # PGN for each completed game
        self.status: dict = {"state": "idle"}
        self._task: asyncio.Task | None = None

    @staticmethod
    def _initial_tournament_state() -> dict:
        return {
            "status": "idle",
            "tournamentType": None,
            "participantNames": [],
            "totalRounds": 0,
            "currentRound": 0,
            "pairings": [],
            "matches": {},
            "standings": [],
            "winner": None,
            "error": None,
        }

    @staticmethod
    def _initial_match_state(match_id: str | None = None) -> dict:
        return {
            "matchId": match_id,
            "whiteName": None,
            "blackName": None,
            "roundNum": None,
            "gameNum": 1,
            "status": "pending",
            "result": None,
            "gameOverReason": None,
            "error": None,
            "advancingName": None,
            "fen": "start",
            "lastMove": None,
            "turn": "white",
            "thinking": False,
            "plies": [],
            "moves": [],
        }

    @staticmethod
    def _initial_game_state() -> dict:
        return {
            "phase": "playing",
            "players": {"white": None, "black": None},
            "fen": "start",
            "lastMove": None,
            "turn": "white",
            "thinking": False,
            "reasoning": {"white": "", "black": ""},
            "moves": [],
            "plies": [],
            "evaluations": {},
            "invalidAttempt": None,
            "result": None,
            "error": None,
        }

    @staticmethod
    def _update_moves(moves: list[dict], event: dict) -> list[dict]:
        color = event.get("color")
        move_number = event.get("move_number")
        if color not in {"white", "black"} or not isinstance(move_number, int):
            return moves
        entry = {"san": event.get("move_san"), "reasoning": event.get("reasoning", "")}
        idx = next((i for i, m in enumerate(moves) if m.get("number") == move_number), -1)
        if idx >= 0:
            updated = list(moves)
            merged = dict(updated[idx])
            merged[color] = entry
            updated[idx] = merged
            return updated
        return [*moves, {"number": move_number, color: entry}]

    @staticmethod
    def _standings_rows(raw_rows: list[dict] | None) -> list[dict]:
        rows = []
        for entry in raw_rows or []:
            participant = entry.get("participant") or {}
            model = participant.get("model") or {}
            rows.append(
                {
                    "name": model.get("name") or participant.get("display_name") or "",
                    "wins": entry.get("wins"),
                    "draws": entry.get("draws"),
                    "losses": entry.get("losses"),
                    "points": entry.get("points"),
                }
            )
        return rows

    def _apply_match_game_event(self, match_id: str, game_event: dict) -> None:
        if game_event.get("type") == "EvaluationEvent":
            # Evaluations only feed the per-match detail view.
            game_state = self._game_state.get(match_id)
            if game_state is not None:
                self._game_state[match_id] = _with_evaluation(game_state, game_event)
            return
        matches = self._tournament_state["matches"]
        match_state = dict(matches.get(match_id) or self._initial_match_state(match_id))
        game_state = dict(self._game_state.get(match_id) or self._initial_game_state())
        event_type = game_event.get("type")

        if event_type == "GameStartEvent":
            white_name = game_event.get("white_name")
            black_name = game_event.get("black_name")
            start_fen = game_event.get("starting_fen") or "start"
            match_state.update(
                {
                    "status": "live",
                    "whiteName": white_name,
                    "blackName": black_name,
                    "fen": start_fen,
                    "lastMove": None,
                    "plies": [],
                    "moves": [],
                    "thinking": False,
                    "error": None,
                }
            )
            game_state = {
                **self._initial_game_state(),
                "phase": "playing",
                "fen": start_fen,
                "players": {
                    "white": {"name": white_name},
                    "black": {"name": black_name},
                },
            }
        elif event_type == "TurnStartEvent":
            color = game_event.get("color")
            if color in {"white", "black"}:
                match_state["turn"] = color
                game_state["turn"] = color
        elif event_type == "MoveRequestedEvent":
            color = game_event.get("color")
            match_state["thinking"] = True
            game_state["thinking"] = True
            game_state["invalidAttempt"] = None
            if color in {"white", "black"}:
                reasoning = dict(game_state.get("reasoning") or {"white": "", "black": ""})
                reasoning[color] = ""
                game_state["reasoning"] = reasoning
        elif event_type == "ReasoningChunkEvent":
            color = game_event.get("color")
            if color in {"white", "black"}:
                reasoning = dict(game_state.get("reasoning") or {"white": "", "black": ""})
                reasoning[color] = f"{reasoning.get(color, '')}{game_event.get('chunk', '')}"
                game_state["reasoning"] = reasoning
        elif event_type == "InvalidMoveEvent":
            match_state["thinking"] = False
            game_state["thinking"] = False
            game_state["invalidAttempt"] = {
                "color": game_event.get("color"),
                "move": game_event.get("attempted_move"),
                "error": game_event.get("error"),
                "attempt": game_event.get("attempt_num"),
                "providerMetadata": game_event.get("provider_metadata") or {},
            }
        elif event_type == "MoveAppliedEvent":
            fen_after = game_event.get("fen_after")
            move_uci = game_event.get("move_uci") or ""
            last_move = None
            if len(move_uci) >= 4:
                last_move = {"from": move_uci[:2], "to": move_uci[2:4]}

            match_state["fen"] = fen_after
            match_state["lastMove"] = last_move
            match_state["thinking"] = False
            match_state["moves"] = self._update_moves(match_state.get("moves", []), game_event)
            match_state["plies"] = [
                *match_state.get("plies", []),
                {
                    "color": game_event.get("color"),
                    "san": game_event.get("move_san"),
                    "reasoning": game_event.get("reasoning", ""),
                    "fen_after": fen_after,
                    "from": move_uci[:2] if len(move_uci) >= 2 else None,
                    "to": move_uci[2:4] if len(move_uci) >= 4 else None,
                    "moveNumber": game_event.get("move_number"),
                },
            ]

            reasoning = dict(game_state.get("reasoning") or {"white": "", "black": ""})
            color = game_event.get("color")
            if color in {"white", "black"}:
                reasoning[color] = game_event.get("reasoning", "")
            game_state["fen"] = fen_after
            game_state["lastMove"] = last_move
            game_state["thinking"] = False
            game_state["invalidAttempt"] = None
            game_state["reasoning"] = reasoning
            game_state["moves"] = self._update_moves(game_state.get("moves", []), game_event)
            game_state["plies"] = [
                *game_state.get("plies", []),
                {
                    "color": game_event.get("color"),
                    "san": game_event.get("move_san"),
                    "reasoning": game_event.get("reasoning", ""),
                    "fen_after": fen_after,
                    "from": move_uci[:2] if len(move_uci) >= 2 else None,
                    "to": move_uci[2:4] if len(move_uci) >= 4 else None,
                    "moveNumber": game_event.get("move_number"),
                },
            ]
        elif event_type == "GameOverEvent":
            match_state["thinking"] = False
            match_state["result"] = game_event.get("result")
            match_state["gameOverReason"] = game_event.get("reason")
            game_state["phase"] = "over"
            game_state["thinking"] = False
            game_state["result"] = {
                "result": game_event.get("result"),
                "reason": game_event.get("reason"),
                "winner": game_event.get("winner_name"),
                "pgn": game_event.get("pgn"),
            }

        matches[match_id] = match_state
        self._game_state[match_id] = game_state

    def _apply_payload_to_state(self, payload: dict) -> None:
        event_type = payload.get("type")
        if event_type == "TournamentStartEvent":
            self._tournament_state = {
                **self._initial_tournament_state(),
                "status": "running",
                "tournamentType": payload.get("tournament_type"),
                "participantNames": payload.get("participant_names") or [],
                "totalRounds": payload.get("total_rounds") or 0,
                "error": None,
            }
            return

        if event_type == "TournamentStoppedEvent":
            self._tournament_state["status"] = "idle"
            matches = dict(self._tournament_state.get("matches") or {})
            for match_id, match in matches.items():
                if match.get("status") == "live":
                    updated = dict(match)
                    updated["status"] = "stopped"
                    updated["thinking"] = False
                    matches[match_id] = updated
            self._tournament_state["matches"] = matches
            for game_state in self._game_state.values():
                if game_state.get("phase") == "playing":
                    game_state["phase"] = "over"
                    game_state["thinking"] = False
            return

        if event_type == "RoundStartEvent":
            pairings = [
                {"matchId": m, "whiteName": w, "blackName": b}
                for m, w, b in (payload.get("pairings") or [])
            ]
            self._tournament_state["currentRound"] = payload.get("round_num") or 0
            self._tournament_state["pairings"] = pairings
            matches = dict(self._tournament_state["matches"])
            for pairing in pairings:
                match_id = pairing["matchId"]
                matches[match_id] = {
                    **self._initial_match_state(match_id),
                    "whiteName": pairing["whiteName"],
                    "blackName": pairing["blackName"],
                    "roundNum": payload.get("round_num"),
                }
            self._tournament_state["matches"] = matches
            return

        if event_type == "MatchStartEvent":
            match_id = payload.get("match_id")
            if not match_id:
                return
            matches = dict(self._tournament_state["matches"])
            prev = dict(matches.get(match_id) or self._initial_match_state(match_id))
            prev.update(
                {
                    "matchId": match_id,
                    "whiteName": payload.get("white_name"),
                    "blackName": payload.get("black_name"),
                    "roundNum": payload.get("round_num"),
                    "gameNum": payload.get("game_num") or 1,
                    "status": "live",
                    "error": None,
                }
            )
            matches[match_id] = prev
            self._tournament_state["matches"] = matches
            return

        if event_type == "MatchGameEvent":
            match_id = payload.get("match_id")
            game_event = payload.get("game_event")
            if isinstance(match_id, str) and isinstance(game_event, dict):
                self._apply_match_game_event(match_id, game_event)
            return

        if event_type == "MatchCompleteEvent":
            match_id = payload.get("match_id")
            if not match_id:
                return
            matches = dict(self._tournament_state["matches"])
            prev = dict(matches.get(match_id) or self._initial_match_state(match_id))
            result = payload.get("result") or {}
            prev.update(
                {
                    "status": "complete",
                    "result": result.get("game_result"),
                    "advancingName": payload.get("advancing_name"),
                }
            )
            matches[match_id] = prev
            self._tournament_state["matches"] = matches
            return

        if event_type == "MatchFailedEvent":
            match_id = payload.get("match_id")
            if not match_id:
                return
            message = payload.get("error") or payload.get("message") or "Match failed."
            matches = dict(self._tournament_state["matches"])
            prev = dict(matches.get(match_id) or self._initial_match_state(match_id))
            prev.update(
                {
                    "status": "failed",
                    "thinking": False,
                    "error": message,
                }
            )
            matches[match_id] = prev
            self._tournament_state["matches"] = matches

            # A failure may happen before the first GameStartEvent.  Preserve
            # the diagnostic in the per-match snapshot so a detail view that
            # opens after the failure still explains why no board is live.
            game_state = dict(
                self._game_state.get(match_id) or self._initial_game_state()
            )
            game_state["phase"] = "over"
            game_state["thinking"] = False
            game_state["error"] = message
            self._game_state[match_id] = game_state
            return

        if event_type == "RoundCompleteEvent":
            self._tournament_state["standings"] = self._standings_rows(payload.get("standings"))
            return

        if event_type == "TournamentCompleteEvent":
            self._tournament_state["status"] = "complete"
            self._tournament_state["winner"] = payload.get("winner_name")
            self._tournament_state["standings"] = self._standings_rows(payload.get("final_standings"))
            return

        if event_type == "error":
            self._tournament_state["status"] = "error"
            self._tournament_state["error"] = payload.get("message")
            return

    def replay_has_tournament_root(self) -> bool:
        return bool(self._tournament_log) and self._tournament_log[0].get("type") == "TournamentStartEvent"

    def replay_has_game_root(self, match_id: str) -> bool:
        log = self._game_log.get(match_id)
        return bool(log) and log[0].get("type") == "GameStartEvent"

    def tournament_snapshot_payload(self) -> dict:
        return {"type": "TournamentSnapshotEvent", **deepcopy(self._tournament_state)}

    def game_snapshot_payload(self, match_id: str) -> dict | None:
        state = self._game_state.get(match_id)
        if state is None:
            return None
        return {"type": "GameSnapshotEvent", **deepcopy(state)}

    # ── Subscriptions ────────────────────────────────────────────────── #

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=_MAX_SUBSCRIBER_QUEUE)
        self._all_subs.append(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        try:
            self._all_subs.remove(q)
        except ValueError:
            pass

    def subscribe_game(self, match_id: str) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=_MAX_SUBSCRIBER_QUEUE)
        self._game_subs.setdefault(match_id, []).append(q)
        return q

    def unsubscribe_game(self, match_id: str, q: asyncio.Queue) -> None:
        subs = self._game_subs.get(match_id, [])
        try:
            subs.remove(q)
        except ValueError:
            pass
        if not subs:
            self._game_subs.pop(match_id, None)

    def replay_log(self) -> list[dict]:
        return list(self._tournament_log)

    def game_replay_log(self, match_id: str) -> list[dict]:
        return list(self._game_log.get(match_id, []))

    # ── Broadcasting ─────────────────────────────────────────────────── #

    @staticmethod
    def _enqueue_latest(q: asyncio.Queue, payload: dict) -> None:
        """Bounded fan-out: if a subscriber is slow, drop its oldest queued item."""
        try:
            q.put_nowait(payload)
            return
        except asyncio.QueueFull:
            pass

        try:
            q.get_nowait()
        except asyncio.QueueEmpty:
            pass

        try:
            q.put_nowait(payload)
        except asyncio.QueueFull:
            # If still full, skip this payload for that subscriber.
            return

    async def _broadcast_all(self, payload: dict) -> None:
        self._apply_payload_to_state(payload)
        self._tournament_log.append(payload)
        for q in list(self._all_subs):
            self._enqueue_latest(q, payload)

    async def _broadcast_game(self, match_id: str, payload: dict) -> None:
        self._game_log.setdefault(
            match_id,
            deque(maxlen=_MAX_GAME_REPLAY_EVENTS),
        ).append(payload)
        for q in list(self._game_subs.get(match_id, [])):
            self._enqueue_latest(q, payload)

    # ── Tournament runner ─────────────────────────────────────────────── #

    def start(
        self,
        participants: list[TournamentParticipant],
        config,
        player_factory,
        tournament,
    ) -> None:
        if self._task and not self._task.done():
            raise RuntimeError("A tournament is already running.")
        self._tournament_log.clear()
        self._game_log.clear()
        self._tournament_state = self._initial_tournament_state()
        self._game_state.clear()
        self._pgns.clear()
        self.status = {"state": "running", "participants": [p.display_name for p in participants]}
        self._task = asyncio.create_task(
            self._run(participants, config, player_factory, tournament)
        )

    def collected_pgns(self) -> list[str]:
        return list(self._pgns)

    async def stop(self) -> bool:
        """Cancel and fully drain the tournament before reporting it stopped."""
        if self._task and not self._task.done():
            task = self._task
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            self.status = {"state": "idle"}
            await self._broadcast_all({"type": "TournamentStoppedEvent"})
            return True
        return False

    def _observe_for_analysis(
        self, analyses: dict[str, GameAnalysis], config, match_id: str, game_event
    ) -> None:
        """Start/feed/finish per-match evaluation-bar analysis."""
        if isinstance(game_event, GameStartEvent):
            # A rematch reuses the match id: retire the previous game's analysis.
            _finish_analysis_in_background(analyses.pop(match_id, None))
            analysis: GameAnalysis | None = None

            async def _on_evaluation(evaluation: EvaluationEvent) -> None:
                # Drop late results from a game that has been superseded.
                if analyses.get(match_id) is not analysis:
                    return
                payload = _evaluation_payload(evaluation)
                self._apply_match_game_event(match_id, payload)
                await self._broadcast_game(match_id, payload)

            analysis = _new_game_analysis(config, _on_evaluation)
            if analysis is None:
                return
            analyses[match_id] = analysis

        analysis = analyses.get(match_id)
        if analysis is None:
            return
        analysis.observe(game_event)
        if isinstance(game_event, GameOverEvent):
            # Keep it registered so the final evaluations still publish.
            _finish_analysis_in_background(analysis)

    async def _run(self, participants, config, player_factory, tournament) -> None:
        analyses: dict[str, GameAnalysis] = {}
        try:
            rating_manager = _get_rating_manager() if config.ratings.enabled else None
            async for event in tournament.run(
                participants,
                config,
                player_factory,
                rating_manager=rating_manager,
                tournament_id=str(uuid4()),
            ):
                t_payload = _to_json_dict(event)
                await self._broadcast_all(t_payload)

                if isinstance(event, MatchGameEvent):
                    g_payload = _to_json_dict(event.game_event)
                    await self._broadcast_game(event.match_id, g_payload)
                    self._observe_for_analysis(
                        analyses, config, event.match_id, event.game_event
                    )

                if isinstance(event, MatchCompleteEvent) and event.result.pgn:
                    self._pgns.append(event.result.pgn)

                if isinstance(event, TournamentCompleteEvent):
                    self.status = {
                        "state": "complete",
                        "winner": event.winner_name,
                    }
        except Exception as exc:
            logger.error("Tournament error: %s", exc, exc_info=True)
            self.status = {"state": "error", "detail": str(exc)}
            err = {"type": "error", "message": str(exc)}
            await self._broadcast_all(err)
        finally:
            for analysis in analyses.values():
                _finish_analysis_in_background(analysis)


_tournament_broadcaster = _TournamentBroadcaster()
_last_tournament_payload: dict | None = None


def _to_json_dict(obj):
    """Recursively convert a dataclass to a JSON-safe structure.

    Unlike dataclasses.asdict(), this injects a "type" key (the class name) at
    *every* level of nesting, not just the top.  That lets the frontend reducer
    dispatch on the type of nested events (e.g. the game_event inside a
    MatchGameEvent) without extra bookkeeping.
    """
    if _dc.is_dataclass(obj) and not isinstance(obj, type):
        d: dict = {"type": type(obj).__name__}
        for f in _dc.fields(obj):
            d[f.name] = _to_json_dict(getattr(obj, f.name))
        # Dataclass serialisation does not include computed properties. These
        # values are part of the standings API consumed by the web UI.
        if isinstance(obj, StandingEntry):
            d["points"] = obj.points
            d["games_played"] = obj.games_played
        return d
    if isinstance(obj, (list, tuple)):
        return [_to_json_dict(item) for item in obj]
    return obj


@app.get("/api/tournament/status")
def tournament_status():
    return _tournament_broadcaster.status


@app.get("/api/tournament/pgn")
def tournament_pgn():
    from fastapi.responses import PlainTextResponse
    pgns = _tournament_broadcaster.collected_pgns()
    if not pgns:
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail="No completed games yet.")
    content = "\n\n".join(pgns)
    return PlainTextResponse(
        content,
        headers={"Content-Disposition": 'attachment; filename="tournament.pgn"'},
    )


@app.post("/api/tournament/stop")
async def tournament_stop():
    """Stop the running tournament immediately."""
    stopped = await _tournament_broadcaster.stop()
    return {"ok": True, "was_running": stopped}


@app.post("/api/tournament/start")
async def tournament_start(payload: dict):
    """
    Start a new tournament.

    Expected body:
    {
      "tournament_type": "knockout",
      "draw_handling": "rematch",
      "participants": [
        {"provider": "anthropic", "model_id": "claude-sonnet-5-5", "name": "Claude Sonnet 5.5"}
      ]
    }
    """
    if _tournament_broadcaster.status.get("state") == "running":
        raise HTTPException(status_code=409, detail="A tournament is already running.")

    benchmark_mode = bool(payload.get("benchmark"))
    tournament_type = "round_robin" if benchmark_mode else payload.get("tournament_type", "knockout")
    draw_handling = payload.get("draw_handling", "rematch")
    raw_participants = payload.get("participants", [])

    if len(raw_participants) < 2:
        raise HTTPException(status_code=400, detail="Need at least 2 participants.")
    if benchmark_mode and (
        len(raw_participants) != 2
        or sum(item.get("provider") == "engine" for item in raw_participants) != 1
    ):
        raise HTTPException(
            status_code=400,
            detail="A benchmark requires exactly one model and one engine anchor.",
        )

    providers_cfg = await _providers_with_auth_overrides_async()

    participants = []
    for i, rp in enumerate(raw_participants, 1):
        provider_name = rp["provider"]
        model_id = rp["model_id"]
        display_name = rp.get("name", model_id)
        if provider_name == "engine":
            profile = config.engines.get(model_id)
            if profile is None:
                raise HTTPException(status_code=400, detail=f"Unknown engine profile: {model_id}")
            if not _engine_available(profile.path):
                raise HTTPException(
                    status_code=400,
                    detail=f"Engine binary is unavailable for {profile.name!r}: {profile.path}",
                )
            if benchmark_mode and not profile.is_anchor:
                raise HTTPException(
                    status_code=400,
                    detail="A benchmark needs a fixed-Elo engine anchor, not full strength.",
                )
            model_entry = ModelEntry(id=profile.id, name=profile.name, supports_vision=False)
        else:
            model_entry = _find_model_entry(providers_cfg, provider_name, model_id)
            if model_entry is None:
                model_entry = ModelEntry(id=model_id, name=display_name)
        participants.append(
            TournamentParticipant(
                provider_name=provider_name,
                model=model_entry,
                seed=i,
                rating_id=(
                    config.engines[model_id].competitor_id
                    if provider_name == "engine" and model_id in config.engines
                    else None
                ),
            )
        )

    game_cfg = config.game
    ui_settings = payload.get("settings") or {}
    if ui_settings:
        overrides: dict = {}
        if "max_retries" in ui_settings:
            overrides["max_retries"] = max(1, int(ui_settings["max_retries"]))
        if "show_legal_moves" in ui_settings:
            overrides["show_legal_moves"] = bool(ui_settings["show_legal_moves"])
        if ui_settings.get("board_input") in ("text", "image"):
            overrides["board_input"] = ui_settings["board_input"]
        if "annotate_pgn" in ui_settings:
            overrides["annotate_pgn"] = bool(ui_settings["annotate_pgn"])
        if "move_timeout" in ui_settings:
            overrides["move_timeout"] = min(
                _UI_MOVE_TIMEOUT_MAX,
                max(_UI_MOVE_TIMEOUT_MIN, int(ui_settings["move_timeout"])),
            )
        if "reasoning_effort" in ui_settings:
            effort = ui_settings["reasoning_effort"]
            if effort in REASONING_EFFORTS:
                overrides["reasoning_effort"] = effort
            elif effort in (None, "", "default", "auto", "none"):
                overrides["reasoning_effort"] = None
        if "starting_fen" in ui_settings:
            fen = (ui_settings["starting_fen"] or "").strip()
            overrides["starting_fen"] = fen if fen else None
        if overrides:
            game_cfg = replace(game_cfg, **overrides)
    if benchmark_mode:
        game_cfg = replace(
            game_cfg,
            max_retries=3,
            board_input="text",
            show_legal_moves=True,
            annotate_pgn=False,
            reasoning_effort=None,
            move_timeout=120,
            starting_fen=None,
        )
    tournament_config = replace(config, game=game_cfg)

    copilot_refresher = _make_copilot_token_refresher()
    openai_chatgpt_refresher = _make_openai_chatgpt_token_refresher()

    def _token_refresher_for(provider_name: str):
        if provider_name == _COPILOT_CHAT_PROVIDER:
            return copilot_refresher
        if provider_name == _OPENAI_CHATGPT_PROVIDER:
            return openai_chatgpt_refresher
        return None

    # Tournament matches create fresh player instances through this factory,
    # so attach a conversation logger here as well as for single games.  The
    # tournament core intentionally keeps the factory surface small and does
    # not pass match colour; a unique per-instance id still makes concurrent
    # request/response traces available without risking files being shared by
    # two matches.
    tournament_log_group = uuid4().hex

    def player_factory(participant: TournamentParticipant):
        provider = None
        if participant.provider_name != "engine":
            provider = create_provider(
                participant.provider_name,
                participant.model.id,
                providers_cfg,
                supports_vision_override=participant.model.supports_vision,
                token_refresher=_token_refresher_for(participant.provider_name),
            )
        player = create_player(
            participant.provider_name,
            participant.display_name,
            provider,
            game_cfg.show_legal_moves,
            game_cfg.move_timeout,
            game_cfg.reasoning_effort,
            participant.model.id,
            config.engines.get(participant.model.id),
        )
        if isinstance(player, LLMPlayer):
            player._logger = ConversationLogger(
                log_dir=Path("./logs"),
                game_id=f"tournament_{tournament_log_group}_{uuid4().hex[:12]}",
                player_name=player.name,
                color=f"participant_{participant.seed}",
            )
        return player

    tournament = create_tournament(tournament_type, draw_handling=draw_handling)
    _tournament_broadcaster.start(participants, tournament_config, player_factory, tournament)

    global _last_tournament_payload
    _last_tournament_payload = payload

    return {"started": True, "participants": [p.display_name for p in participants]}


@app.post("/api/tournament/restart")
async def tournament_restart():
    """Restart the last tournament with identical participants, settings, and starting position."""
    if _last_tournament_payload is None:
        raise HTTPException(status_code=404, detail="No previous tournament to restart.")
    if _tournament_broadcaster.status.get("state") == "running":
        raise HTTPException(status_code=409, detail="A tournament is already running.")
    return await tournament_start(_last_tournament_payload)


@app.websocket("/ws/tournament")
async def tournament_ws(ws: WebSocket) -> None:
    """
    Subscribe to all tournament events (bracket updates + per-game board updates).
    Replays the full event log on connect so late joiners are caught up.
    """
    await ws.accept()
    q = _tournament_broadcaster.subscribe()
    try:
        # If replay was truncated past TournamentStartEvent, bootstrap from snapshot.
        if _tournament_broadcaster.replay_has_tournament_root():
            for past_event in _tournament_broadcaster.replay_log():
                await ws.send_text(json.dumps(past_event, default=str))
        else:
            await ws.send_text(
                json.dumps(_tournament_broadcaster.tournament_snapshot_payload(), default=str)
            )

        # Then stream live events
        while True:
            payload = await q.get()
            await ws.send_text(json.dumps(payload, default=str))
    except (WebSocketDisconnect, asyncio.CancelledError):
        pass
    finally:
        _tournament_broadcaster.unsubscribe(q)


@app.websocket("/ws/tournament/game/{match_id}")
async def tournament_game_ws(ws: WebSocket, match_id: str) -> None:
    """
    Subscribe to GameEvents for a specific tournament match.
    Replays past events on connect (for games already in progress or finished).
    """
    await ws.accept()
    q = _tournament_broadcaster.subscribe_game(match_id)
    try:
        if _tournament_broadcaster.replay_has_game_root(match_id):
            for past_event in _tournament_broadcaster.game_replay_log(match_id):
                await ws.send_text(json.dumps(past_event, default=str))
        else:
            snapshot = _tournament_broadcaster.game_snapshot_payload(match_id)
            if snapshot is not None:
                await ws.send_text(json.dumps(snapshot, default=str))

        while True:
            payload = await q.get()
            await ws.send_text(json.dumps(payload, default=str))
    except (WebSocketDisconnect, asyncio.CancelledError):
        pass
    finally:
        _tournament_broadcaster.unsubscribe_game(match_id, q)


# --------------------------------------------------------------------------- #
# WebSocket game                                                                #
# --------------------------------------------------------------------------- #

def _apply_ui_game_settings(ui_settings: dict) -> object:
    game_cfg = config.game
    if ui_settings:
        overrides: dict = {}
        if "max_retries" in ui_settings:
            overrides["max_retries"] = max(1, int(ui_settings["max_retries"]))
        if "show_legal_moves" in ui_settings:
            overrides["show_legal_moves"] = bool(ui_settings["show_legal_moves"])
        if ui_settings.get("board_input") in ("text", "image"):
            overrides["board_input"] = ui_settings["board_input"]
        if "annotate_pgn" in ui_settings:
            overrides["annotate_pgn"] = bool(ui_settings["annotate_pgn"])
        if "move_timeout" in ui_settings:
            overrides["move_timeout"] = min(
                _UI_MOVE_TIMEOUT_MAX,
                max(_UI_MOVE_TIMEOUT_MIN, int(ui_settings["move_timeout"])),
            )
        if "reasoning_effort" in ui_settings:
            effort = ui_settings["reasoning_effort"]
            if effort in REASONING_EFFORTS:
                overrides["reasoning_effort"] = effort
            elif effort in (None, "", "default", "auto", "none"):
                overrides["reasoning_effort"] = None
        if "starting_fen" in ui_settings:
            fen = (ui_settings["starting_fen"] or "").strip()
            overrides["starting_fen"] = fen if fen else None
        if overrides:
            game_cfg = replace(game_cfg, **overrides)
    return game_cfg



def _player_kind_from_spec(spec: dict) -> str:
    kind = str(spec.get("kind") or "").strip().lower()
    if kind in {"llm", "human", "engine"}:
        return kind
    provider = str(spec.get("provider") or "").strip().lower()
    if provider in {"human", "engine"}:
        return provider
    return "llm"


def _normalize_player_spec(spec: dict, color: str) -> dict:
    player_type = _player_kind_from_spec(spec)
    default_name = f"Human ({color.title()})" if player_type == "human" else color.title()
    normalized = {
        "kind": player_type,
        "name": (spec.get("name") or default_name).strip(),
    }
    if player_type == "llm":
        normalized["provider"] = spec["provider"]
        normalized["model_id"] = spec["model_id"]
    elif player_type == "engine":
        normalized["profile_id"] = (
            spec.get("profile_id") or spec.get("model_id") or "stockfish-1600"
        )
    return normalized


class _SingleGameSession:
    def __init__(
        self,
        session_config: object,
        white_player,
        black_player,
        player_specs: dict[str, dict],
    ) -> None:
        self.config = session_config
        self.white_player = white_player
        self.black_player = black_player
        self.player_specs = deepcopy(player_specs)
        self._human_players = {
            color: player
            for color, player in (("white", white_player), ("black", black_player))
            if isinstance(player, QueuedHumanPlayer)
        }

    def submit_human_move(self, move: str, color: str | None = None) -> tuple[bool, str | None]:
        move_text = (move or "").strip()
        if not move_text:
            return False, "Move cannot be empty."
        if color:
            target = self._human_players.get(color)
            if target is None:
                return False, f"{color.title()} is not controlled by a human player."
            target.submit_move(move_text)
            return True, None
        if len(self._human_players) == 1:
            next(iter(self._human_players.values())).submit_move(move_text)
            return True, None
        return False, "Multiple human players are active; specify a color."


async def _build_single_game_players(start_payload: dict):
    ui_settings = start_payload.get("settings") or {}
    game_cfg = _apply_ui_game_settings(ui_settings)
    session_config = replace(config, game=game_cfg)

    player_specs = {
        "white": _normalize_player_spec(start_payload["white"], "white"),
        "black": _normalize_player_spec(start_payload["black"], "black"),
    }

    providers_cfg = await _providers_with_auth_overrides_async()
    copilot_refresher = _make_copilot_token_refresher()
    openai_chatgpt_refresher = _make_openai_chatgpt_token_refresher()

    def _token_refresher_for(provider_name: str):
        if provider_name == _COPILOT_CHAT_PROVIDER:
            return copilot_refresher
        if provider_name == _OPENAI_CHATGPT_PROVIDER:
            return openai_chatgpt_refresher
        return None

    def _build_player(spec: dict):
        if spec["kind"] == "human":
            return QueuedHumanPlayer(name=spec["name"])
        if spec["kind"] == "engine":
            profile_id = spec["profile_id"]
            profile = config.engines.get(profile_id)
            if profile is None:
                raise ValueError(f"Unknown engine profile: {profile_id}")
            if not _engine_available(profile.path):
                raise ValueError(
                    f"Engine binary is unavailable for {profile.name!r}: {profile.path}"
                )
            return create_player(
                "engine",
                spec["name"] or profile.name,
                model_id=profile.id,
                engine_profile=profile,
            )

        provider_name = spec["provider"]
        model_id = spec["model_id"]
        model_entry = _find_model_entry(providers_cfg, provider_name, model_id)
        provider = create_provider(
            provider_name,
            model_id,
            providers_cfg,
            supports_vision_override=(model_entry.supports_vision if model_entry else None),
            token_refresher=_token_refresher_for(provider_name),
        )
        return create_player(
            provider_name,
            spec["name"],
            provider,
            session_config.game.show_legal_moves,
            session_config.game.move_timeout,
            session_config.game.reasoning_effort,
            model_id,
        )

    white_player = _build_player(player_specs["white"])
    black_player = _build_player(player_specs["black"])

    game_id = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_dir = Path("./logs")
    for player, color in ((white_player, "white"), (black_player, "black")):
        if isinstance(player, LLMPlayer):
            player._logger = ConversationLogger(
                log_dir=log_dir,
                game_id=game_id,
                player_name=player.name,
                color=color,
            )

    return _SingleGameSession(session_config, white_player, black_player, player_specs)

class _SingleGameBroadcaster:
    def __init__(self) -> None:
        self._subs: list[asyncio.Queue] = []
        self._log: deque[dict] = deque(maxlen=_MAX_SINGLE_GAME_REPLAY_EVENTS)
        self._state: dict = self._initial_state()
        self._task: asyncio.Task | None = None
        self._stop_event: asyncio.Event | None = None
        self._session: _SingleGameSession | None = None
        self._generation = 0

    @staticmethod
    def _initial_state() -> dict:
        return {
            "phase": "setup",
            "players": {"white": None, "black": None},
            "fen": "start",
            "lastMove": None,
            "turn": "white",
            "thinking": False,
            "reasoning": {"white": "", "black": ""},
            "moves": [],
            "plies": [],
            "evaluations": {},
            "legalMoves": [],
            "awaitingHumanInput": None,
            "invalidAttempt": None,
            "result": None,
            "error": None,
        }

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=_MAX_SUBSCRIBER_QUEUE)
        self._subs.append(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        try:
            self._subs.remove(q)
        except ValueError:
            pass

    def replay_log(self) -> list[dict]:
        return list(self._log)

    def replay_has_root(self) -> bool:
        return bool(self._log) and self._log[0].get("type") == "GameStartEvent"

    def snapshot_payload(self) -> dict:
        return {"type": "GameSnapshotEvent", **deepcopy(self._state)}

    def submit_human_move(self, move: str, color: str | None = None) -> tuple[bool, str | None]:
        if self._session is None:
            return False, "No active game."
        awaiting = self._state.get("awaitingHumanInput")
        if color is None and isinstance(awaiting, dict):
            awaiting_color = awaiting.get("color")
            if awaiting_color in {"white", "black"}:
                color = awaiting_color
        if color is not None and awaiting and color != awaiting.get("color"):
            return False, f"It is not {color}'s turn to move."
        return self._session.submit_human_move(move, color)

    def _update_moves(self, moves: list[dict], event: dict) -> list[dict]:
        color = event.get("color")
        move_number = event.get("move_number")
        if color not in {"white", "black"} or not isinstance(move_number, int):
            return moves
        entry = {"san": event.get("move_san"), "reasoning": event.get("reasoning", "")}
        idx = next((i for i, m in enumerate(moves) if m.get("number") == move_number), -1)
        if idx >= 0:
            updated = list(moves)
            merged = dict(updated[idx])
            merged[color] = entry
            updated[idx] = merged
            return updated
        return [*moves, {"number": move_number, color: entry}]

    def _apply_event(self, payload: dict) -> None:
        event_type = payload.get("type")
        if event_type == "EvaluationEvent":
            self._state = _with_evaluation(self._state, payload)
            return
        if event_type == "GameStartEvent":
            self._state = {
                **self._initial_state(),
                "phase": "playing",
                "fen": payload.get("starting_fen") or "start",
                "players": {
                    "white": {
                        "name": payload.get("white_name"),
                        "type": payload.get("white_player_type") or "unknown",
                    },
                    "black": {
                        "name": payload.get("black_name"),
                        "type": payload.get("black_player_type") or "unknown",
                    },
                },
            }
            return
        if event_type == "TurnStartEvent":
            if payload.get("color") in {"white", "black"}:
                self._state["turn"] = payload["color"]
            self._state["legalMoves"] = payload.get("legal_moves_san") or []
            return
        if event_type == "MoveRequestedEvent":
            color = payload.get("color")
            player_type = payload.get("player_type") or "unknown"
            self._state["invalidAttempt"] = None
            self._state["awaitingHumanInput"] = None
            if color in {"white", "black"}:
                reasoning = dict(self._state.get("reasoning") or {"white": "", "black": ""})
                reasoning[color] = ""
                self._state["reasoning"] = reasoning
            if player_type == "human":
                self._state["thinking"] = False
                self._state["awaitingHumanInput"] = {
                    "color": color,
                    "attempt": payload.get("attempt_num"),
                    "legalMoves": list(self._state.get("legalMoves") or []),
                }
            else:
                self._state["thinking"] = True
            return
        if event_type == "ReasoningChunkEvent":
            color = payload.get("color")
            if color in {"white", "black"}:
                reasoning = dict(self._state.get("reasoning") or {"white": "", "black": ""})
                reasoning[color] = f"{reasoning.get(color, '')}{payload.get('chunk', '')}"
                self._state["reasoning"] = reasoning
            return
        if event_type == "InvalidMoveEvent":
            self._state["thinking"] = False
            self._state["awaitingHumanInput"] = None
            self._state["invalidAttempt"] = {
                "color": payload.get("color"),
                "move": payload.get("attempted_move"),
                "error": payload.get("error"),
                "attempt": payload.get("attempt_num"),
                "providerMetadata": payload.get("provider_metadata") or {},
            }
            return
        if event_type == "MoveAppliedEvent":
            move_uci = payload.get("move_uci") or ""
            last_move = {"from": move_uci[:2], "to": move_uci[2:4]} if len(move_uci) >= 4 else None
            self._state["fen"] = payload.get("fen_after")
            self._state["lastMove"] = last_move
            self._state["thinking"] = False
            self._state["awaitingHumanInput"] = None
            self._state["invalidAttempt"] = None
            self._state["moves"] = self._update_moves(self._state.get("moves", []), payload)
            self._state["plies"] = [
                *self._state.get("plies", []),
                {
                    "color": payload.get("color"),
                    "san": payload.get("move_san"),
                    "reasoning": payload.get("reasoning", ""),
                    "fen_after": payload.get("fen_after"),
                    "from": move_uci[:2] if len(move_uci) >= 2 else None,
                    "to": move_uci[2:4] if len(move_uci) >= 4 else None,
                    "moveNumber": payload.get("move_number"),
                },
            ]
            reasoning = dict(self._state.get("reasoning") or {"white": "", "black": ""})
            color = payload.get("color")
            if color in {"white", "black"}:
                reasoning[color] = payload.get("reasoning", "")
            self._state["reasoning"] = reasoning
            return
        if event_type == "GameOverEvent":
            self._state["phase"] = "over"
            self._state["thinking"] = False
            self._state["awaitingHumanInput"] = None
            self._state["result"] = {
                "result": payload.get("result"),
                "reason": payload.get("reason"),
                "winner": payload.get("winner_name"),
                "pgn": payload.get("pgn"),
            }
            return
        if event_type == "GameFailureEvent":
            self._state["phase"] = "over"
            self._state["thinking"] = False
            self._state["awaitingHumanInput"] = None
            self._state["error"] = (
                payload.get("error")
                or payload.get("message")
                or "Game failed."
            )
            return
        if event_type == "error":
            self._state["phase"] = "over"
            self._state["error"] = payload.get("message")
            self._state["thinking"] = False
            self._state["awaitingHumanInput"] = None
            return

    @staticmethod
    def _enqueue_latest(q: asyncio.Queue, payload: dict) -> None:
        try:
            q.put_nowait(payload)
            return
        except asyncio.QueueFull:
            pass
        try:
            q.get_nowait()
        except asyncio.QueueEmpty:
            pass
        try:
            q.put_nowait(payload)
        except asyncio.QueueFull:
            return

    async def _broadcast(self, payload: dict) -> None:
        self._apply_event(payload)
        self._log.append(payload)
        for q in list(self._subs):
            self._enqueue_latest(q, payload)

    def start(self, start_payload: dict) -> None:
        if self._task and not self._task.done():
            raise RuntimeError("A game is already running.")
        self._log.clear()
        self._state = {**self._initial_state(), "phase": "playing", "error": None}
        self._session = None
        self._generation += 1
        self._stop_event = asyncio.Event()
        self._task = asyncio.create_task(self._run(start_payload, self._stop_event))

    def stop(self) -> bool:
        if self._stop_event is not None and self._task and not self._task.done():
            self._stop_event.set()
            return True
        return False

    async def _run(self, start_payload: dict, stop_event: asyncio.Event) -> None:
        session = None
        manager = None
        batch_id = None
        game_id = None
        rating_update_published = False
        last_failure_kind: str | None = None
        analysis: GameAnalysis | None = None
        generation = self._generation

        async def _on_evaluation(evaluation: EvaluationEvent) -> None:
            # A newer game owns the board; drop late results from this one.
            if generation == self._generation:
                await self._broadcast(_evaluation_payload(evaluation))

        async def _publish_rating_update(*, suppress_errors: bool = False) -> None:
            """Publish the ledger result even when the game stream failed."""

            nonlocal rating_update_published
            if (
                rating_update_published
                or not config.ratings.enabled
                or manager is None
                or batch_id is None
                or game_id is None
            ):
                return

            try:
                game = manager.store.get_game(game_id)
                changes = manager.store.get_rating_changes(
                    batch_id, algorithm_version=manager.projection_id
                )
                await self._broadcast(
                    {
                        "type": "RatingUpdateEvent",
                        "game_id": game_id,
                        "batch_id": batch_id,
                        "rated": bool(game and game.rated),
                        "unrated_reason": game.unrated_reason if game else None,
                        "changes": [
                            {
                                "competitor_id": change.competitor_id,
                                "rating_before": change.pre_rating,
                                "rating_after": change.post_rating,
                                "rating_change": (
                                    change.post_rating - change.pre_rating
                                ),
                                "rd_before": change.pre_rd,
                                "rd_after": change.post_rd,
                                "volatility_after": change.post_volatility,
                                "games": change.post_games_played,
                            }
                            for change in changes
                        ],
                    }
                )
                rating_update_published = True
            except Exception:
                # The game failure remains the primary UI diagnostic.  Keep a
                # store/readback problem from replacing it with a second error.
                logger.exception(
                    "Unable to publish single-game rating update [game_id=%s batch_id=%s]",
                    game_id,
                    batch_id,
                )
                if not suppress_errors:
                    raise

        try:
            session = await _build_single_game_players(start_payload)
            self._session = session
            analysis = _new_game_analysis(session.config, _on_evaluation)
            batch_id = f"single:{uuid4()}"
            game_id = str(uuid4())
            if config.ratings.enabled:
                manager = _get_rating_manager()
                event_stream = manager.recorded_game(
                    session.config,
                    session.white_player,
                    session.black_player,
                    batch_id=batch_id,
                    game_id=game_id,
                    stop_event=stop_event,
                    auto_finalize=True,
                    metadata={"source": "web-single-game"},
                )
            else:
                event_stream = run_game(
                    session.config,
                    session.white_player,
                    session.black_player,
                    stop_event,
                )

            async for event in event_stream:
                payload = {"type": type(event).__name__, **dataclasses.asdict(event)}
                if payload["type"] == "InvalidMoveEvent":
                    last_failure_kind = str(payload.get("failure_kind") or "unknown")
                elif payload["type"] == "MoveAppliedEvent":
                    # Do not let a recovered failure on an earlier turn taint
                    # the source classification of a later infrastructure error.
                    last_failure_kind = None
                await self._broadcast(payload)
                if analysis is not None:
                    analysis.observe(event)

            await _publish_rating_update()
        except Exception as exc:
            logger.error("Single game error: %s", exc, exc_info=True)
            message = str(exc) or type(exc).__name__
            if batch_id is not None and game_id is not None:
                if last_failure_kind == "engine_error":
                    # Engine timeouts are represented by ProviderError for
                    # compatibility with the shared retry pipeline. The
                    # emitted attempt event identifies the actual source.
                    failure_kind = "engine_error"
                    failure_reason = "engine_error"
                elif (
                    last_failure_kind is not None
                    and last_failure_kind.startswith("provider_")
                ):
                    failure_kind = (
                        str(exc.kind)
                        if isinstance(exc, ProviderError)
                        else last_failure_kind
                    )
                    failure_reason = "provider_error"
                elif isinstance(exc, ProviderError):
                    failure_kind = str(exc.kind)
                    failure_reason = "provider_error"
                elif session is not None and any(
                    getattr(player, "player_type", None) == "engine"
                    for player in (session.white_player, session.black_player)
                ):
                    failure_kind = "engine_error"
                    failure_reason = "engine_error"
                else:
                    failure_kind = "infrastructure_error"
                    failure_reason = "infrastructure_error"
                await self._broadcast(
                    {
                        "type": "GameFailureEvent",
                        "game_id": game_id,
                        "batch_id": batch_id,
                        "error": message,
                        "message": message,
                        "failure_kind": failure_kind,
                        "reason": failure_reason,
                        "result": "*",
                        "winner_name": None,
                        "pgn": "",
                        "total_moves": len(self._state.get("plies") or []),
                    }
                )
                await _publish_rating_update(suppress_errors=True)
            else:
                # Player construction may fail before a game/batch exists. It
                # still needs to leave the single-game UI in a terminal state.
                await self._broadcast(
                    {
                        "type": "error",
                        "message": message,
                    }
                )
        finally:
            _finish_analysis_in_background(analysis)
            if session is not None:
                await close_players_bounded(
                    (session.white_player, session.black_player),
                    timeout=DEFAULT_PLAYER_CLOSE_TIMEOUT,
                    log=logger,
                )
            self._session = None


_single_game_broadcaster = _SingleGameBroadcaster()


@app.websocket("/ws/game")
async def game_ws(ws: WebSocket) -> None:
    await ws.accept()
    q = _single_game_broadcaster.subscribe()

    try:
        first = await ws.receive_json()
        first_type = first.get("type")

        if first_type == "start":
            try:
                _single_game_broadcaster.start(first)
            except RuntimeError as exc:
                await ws.send_text(_to_json({"type": "error", "message": str(exc)}))
        elif first_type == "stop":
            _single_game_broadcaster.stop()
        elif first_type != "resume":
            await ws.send_text(_to_json({"type": "error", "message": "Unsupported websocket command."}))

        # Reconnect bootstrap: replay if intact, else send snapshot.
        if first_type != "start" or _single_game_broadcaster.replay_log():
            if _single_game_broadcaster.replay_has_root():
                for past_event in _single_game_broadcaster.replay_log():
                    await ws.send_text(json.dumps(past_event, default=str))
            else:
                snap = _single_game_broadcaster.snapshot_payload()
                if snap.get("phase") != "setup":
                    await ws.send_text(json.dumps(snap, default=str))

        async def _send_loop() -> None:
            while True:
                payload = await q.get()
                await ws.send_text(json.dumps(payload, default=str))

        async def _receive_loop() -> None:
            while True:
                msg = await ws.receive_json()
                msg_type = msg.get("type")
                if msg_type == "stop":
                    _single_game_broadcaster.stop()
                elif msg_type == "start":
                    try:
                        _single_game_broadcaster.start(msg)
                    except RuntimeError as exc:
                        await ws.send_text(_to_json({"type": "error", "message": str(exc)}))
                elif msg_type == "submit_move":
                    ok, error = _single_game_broadcaster.submit_human_move(
                        str(msg.get("move") or ""),
                        msg.get("color"),
                    )
                    if not ok and error:
                        await ws.send_text(_to_json({"type": "error", "message": error}))

        send_task = asyncio.create_task(_send_loop())
        recv_task = asyncio.create_task(_receive_loop())

        done, pending = await asyncio.wait(
            {send_task, recv_task}, return_when=asyncio.FIRST_COMPLETED
        )
        for task in pending:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, WebSocketDisconnect):
                pass

        for task in done:
            if task.exception():
                raise task.exception()  # type: ignore[misc]

    except WebSocketDisconnect:
        pass
    except Exception as exc:
        try:
            await ws.send_text(_to_json({"type": "error", "message": str(exc)}))
        except Exception:
            pass
    finally:
        _single_game_broadcaster.unsubscribe(q)


# --------------------------------------------------------------------------- #
# Serve built React app in production                                          #
# --------------------------------------------------------------------------- #

if _DIST.exists():
    app.mount(
        "/assets", StaticFiles(directory=_DIST / "assets"), name="assets"
    )

    @app.get("/{full_path:path}")
    async def spa(full_path: str) -> FileResponse:
        return FileResponse(_DIST / "index.html")





