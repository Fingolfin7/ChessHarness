"""
Configuration loading from config.yaml.

Uses typed dataclasses throughout so the rest of the app gets IDE
completion and type-checker support without touching raw dicts.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import yaml

BoardInputMode = Literal["text", "image"]
ReasoningEffort = Literal["low", "medium", "high", "xhigh", "max"]
REASONING_EFFORTS: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")


@dataclass
class GameConfig:
    max_retries: int = 3
    board_input: BoardInputMode = "text"
    show_legal_moves: bool = True
    annotate_pgn: bool = False
    reasoning_effort: ReasoningEffort | None = None
    move_timeout: int = 120   # seconds before a model response is abandoned
    save_pgn: bool = True
    pgn_dir: str = "./games"
    starting_fen: str | None = None  # None = standard starting position


@dataclass
class ModelEntry:
    id: str    # model ID sent to the API
    name: str  # display name shown in the UI
    supports_vision: bool | None = None  # explicit override; None = auto-detect


@dataclass
class ProviderConfig:
    api_key: str = ""
    bearer_token: str = ""
    models: list[ModelEntry] = field(default_factory=list)
    base_url: str | None = None

    @property
    def auth_token(self) -> str:
        """Prefer bearer_token when present, else fall back to api_key."""
        return self.bearer_token or self.api_key


@dataclass(frozen=True)
class EngineProfile:
    """A reproducible UCI engine profile (player and/or rating anchor).

    ``limit_strength=False`` plays at full strength: ``uci_elo`` is then
    ignored and the profile is not a fixed rating anchor.
    """

    id: str = "stockfish-1600"
    name: str = "Stockfish 1600"
    path: str = "stockfish"
    uci_elo: int = 1600
    nodes: int = 100_000
    threads: int = 1
    hash_mb: int = 64
    limit_strength: bool = True
    builtin: bool = field(default=False, compare=False)

    @property
    def competitor_id(self) -> str:
        strength = f"uci-{self.uci_elo}" if self.limit_strength else "full"
        return (
            f"engine:stockfish:{self.id}:{strength}:"
            f"nodes-{self.nodes}:threads-{self.threads}:hash-{self.hash_mb}"
        )

    @property
    def is_anchor(self) -> bool:
        """Only strength-limited profiles have a known nominal rating."""
        return self.limit_strength


# Built-in Stockfish ladder, similar to lichess's computer levels.  Stockfish's
# UCI_Elo floor is 1320, so the ladder starts there; "max" is full strength.
DEFAULT_STOCKFISH_LEVELS: tuple[int | str, ...] = (1320, 1600, 2000, 2400, 2800, "max")
_FULL_STRENGTH_NODES = 2_000_000


@dataclass(frozen=True)
class AnalysisConfig:
    """Background Stockfish analysis that drives the evaluation bar."""

    enabled: bool = True
    depth: int = 18
    time: float = 1.0   # seconds per position (whichever of depth/time is hit first)
    threads: int = 1
    hash_mb: int = 64


@dataclass(frozen=True)
class StockfishConfig:
    # None = reuse the first configured engine profile's path, else "stockfish".
    path: str | None = None
    levels: tuple[int | str, ...] = DEFAULT_STOCKFISH_LEVELS
    nodes: int = 100_000
    analysis: AnalysisConfig = field(default_factory=AnalysisConfig)


def stockfish_level_profile(level: int | str, path: str, nodes: int = 100_000) -> EngineProfile:
    """Build a built-in ladder profile for ``level`` (an Elo or "max")."""
    if isinstance(level, str) and level.strip().lower() in {"max", "full"}:
        return EngineProfile(
            id="stockfish-max",
            name="Stockfish (max)",
            path=path,
            uci_elo=3190,
            nodes=_FULL_STRENGTH_NODES,
            limit_strength=False,
            builtin=True,
        )
    elo = int(level)
    return EngineProfile(
        id=f"stockfish-{elo}",
        name=f"Stockfish ({elo})",
        path=path,
        uci_elo=elo,
        nodes=nodes,
        builtin=True,
    )


def _merge_stockfish_levels(
    engines: dict[str, EngineProfile], stockfish: StockfishConfig
) -> dict[str, EngineProfile]:
    """Append the built-in ladder, skipping levels a configured profile covers."""
    merged = dict(engines)
    path = resolve_stockfish_path(engines, stockfish)
    for level in stockfish.levels:
        profile = stockfish_level_profile(level, path, stockfish.nodes)
        covered = any(
            existing.limit_strength == profile.limit_strength
            and (not profile.limit_strength or existing.uci_elo == profile.uci_elo)
            for existing in merged.values()
        )
        if profile.id in merged or covered:
            continue
        merged[profile.id] = profile
    return merged


def resolve_stockfish_path(
    engines: dict[str, EngineProfile], stockfish: StockfishConfig
) -> str:
    if stockfish.path:
        return stockfish.path
    configured = next((p for p in engines.values() if not p.builtin), None)
    return configured.path if configured else "stockfish"


def _default_engines() -> dict[str, EngineProfile]:
    return _merge_stockfish_levels({}, StockfishConfig())


@dataclass(frozen=True)
class RatingConfig:
    enabled: bool = True
    database_path: str = "./data/ratings.sqlite3"
    pool_id: str = "standard-v1"
    algorithm_version: str = "glicko2-v1"
    tau: float = 0.5
    benchmark_rd: float = 60.0


@dataclass
class Config:
    game: GameConfig
    providers: dict[str, ProviderConfig]
    engines: dict[str, EngineProfile] = field(default_factory=_default_engines)
    ratings: RatingConfig = field(default_factory=RatingConfig)
    stockfish: StockfishConfig = field(default_factory=StockfishConfig)

    @property
    def stockfish_path(self) -> str:
        """Engine binary used for analysis (evaluation bar)."""
        return resolve_stockfish_path(self.engines, self.stockfish)

    @property
    def pgn_dir_path(self) -> Path:
        return Path(self.game.pgn_dir)

    def all_models(self) -> list[tuple[str, ModelEntry]]:
        """Return selectable LLM and engine profiles using one picker shape."""
        models = [
            (provider_name, model)
            for provider_name, prov_cfg in self.providers.items()
            for model in prov_cfg.models
        ]
        models.extend(
            (
                "engine",
                ModelEntry(id=profile.id, name=profile.name, supports_vision=False),
            )
            for profile in self.engines.values()
        )
        return models


def load_config(path: str | Path = "config.yaml") -> Config:
    """
    Load and validate config.yaml.

    Raises:
        FileNotFoundError: config.yaml is missing.
        ValueError: required fields are absent or invalid.
    """
    cfg_path = Path(path)
    if not cfg_path.exists():
        raise FileNotFoundError(
            f"Config file not found: {cfg_path.resolve()}\n"
            "Copy config.example.yaml to config.yaml and fill in your API keys."
        )

    with cfg_path.open("r", encoding="utf-8") as f:
        raw = yaml.safe_load(f)

    try:
        game_raw = raw.get("game") or {}
        game_cfg = GameConfig(
            max_retries=int(game_raw.get("max_retries", 3)),
            board_input=game_raw.get("board_input", "text"),
            show_legal_moves=bool(game_raw.get("show_legal_moves", True)),
            annotate_pgn=bool(game_raw.get("annotate_pgn", False)),
            reasoning_effort=_parse_reasoning_effort(game_raw.get("reasoning_effort")),
            move_timeout=int(game_raw.get("move_timeout", 120)),
            save_pgn=bool(game_raw.get("save_pgn", True)),
            pgn_dir=game_raw.get("pgn_dir", "./games"),
            starting_fen=(str(game_raw["starting_fen"]).strip() or None)
            if game_raw.get("starting_fen") is not None
            else None,
        )

        providers_raw = raw.get("providers") or {}
        providers: dict[str, ProviderConfig] = {}
        for provider_name, prov_raw in providers_raw.items():
            prov_raw = prov_raw or {}
            models = [
                ModelEntry(
                    id=str(m["id"]),
                    name=str(m["name"]),
                    supports_vision=_parse_supports_vision(m.get("supports_vision")),
                )
                for m in prov_raw.get("models", [])
            ]
            providers[provider_name] = ProviderConfig(
                api_key=str(prov_raw.get("api_key", "")),
                bearer_token=str(prov_raw.get("bearer_token", "")),
                models=models,
                base_url=prov_raw.get("base_url"),
            )

        stockfish_raw = raw.get("stockfish") or {}
        analysis_raw = stockfish_raw.get("analysis") or {}
        levels_raw = stockfish_raw.get("levels", DEFAULT_STOCKFISH_LEVELS)
        stockfish = StockfishConfig(
            path=(str(stockfish_raw["path"]).strip() or None)
            if stockfish_raw.get("path")
            else None,
            levels=tuple(_parse_stockfish_level(level) for level in (levels_raw or ())),
            nodes=int(stockfish_raw.get("nodes", 100_000)),
            analysis=AnalysisConfig(
                enabled=bool(analysis_raw.get("enabled", True)),
                depth=int(analysis_raw.get("depth", 18)),
                time=float(analysis_raw.get("time", 1.0)),
                threads=int(analysis_raw.get("threads", 1)),
                hash_mb=int(analysis_raw.get("hash_mb", 64)),
            ),
        )

        engines_raw = raw.get("engines")
        engines: dict[str, EngineProfile] = {}
        for profile_id, engine_raw in (engines_raw or {}).items():
            engine_raw = engine_raw or {}
            limit_strength = bool(engine_raw.get("limit_strength", True))
            profile = EngineProfile(
                id=str(profile_id),
                name=str(engine_raw.get("name", profile_id)),
                path=str(engine_raw.get("path", "stockfish")),
                uci_elo=int(engine_raw.get("uci_elo", 1600)),
                nodes=int(
                    engine_raw.get(
                        "nodes", 100_000 if limit_strength else _FULL_STRENGTH_NODES
                    )
                ),
                threads=int(engine_raw.get("threads", 1)),
                hash_mb=int(engine_raw.get("hash_mb", 64)),
                limit_strength=limit_strength,
            )
            engines[profile.id] = profile
        engines = _merge_stockfish_levels(engines, stockfish)

        ratings_raw = raw.get("ratings") or {}
        ratings = RatingConfig(
            enabled=bool(ratings_raw.get("enabled", True)),
            database_path=str(ratings_raw.get("database_path", "./data/ratings.sqlite3")),
            pool_id=str(ratings_raw.get("pool_id", "standard-v1")),
            algorithm_version=str(ratings_raw.get("algorithm_version", "glicko2-v1")),
            tau=float(ratings_raw.get("tau", 0.5)),
            benchmark_rd=float(ratings_raw.get("benchmark_rd", 60.0)),
        )

        config = Config(
            game=game_cfg,
            providers=providers,
            engines=engines,
            ratings=ratings,
            stockfish=stockfish,
        )
        _validate(config)
        return config

    except (KeyError, TypeError) as exc:
        raise ValueError(f"Invalid config.yaml structure: {exc}") from exc


def _validate(config: Config) -> None:
    valid_modes = ("text", "image")
    if config.game.board_input not in valid_modes:
        raise ValueError(
            f"game.board_input must be one of {valid_modes}, got '{config.game.board_input}'"
        )
    if config.game.max_retries < 1:
        raise ValueError("game.max_retries must be >= 1")
    if config.game.move_timeout < 1:
        raise ValueError("game.move_timeout must be >= 1")
    for profile in config.engines.values():
        if profile.uci_elo < 1:
            raise ValueError("engine uci_elo must be >= 1")
        if profile.nodes < 1 or profile.threads < 1 or profile.hash_mb < 1:
            raise ValueError("engine nodes, threads, and hash_mb must be >= 1")
    analysis = config.stockfish.analysis
    if analysis.depth < 1 or analysis.time <= 0:
        raise ValueError("stockfish.analysis depth must be >= 1 and time > 0")
    if analysis.threads < 1 or analysis.hash_mb < 1:
        raise ValueError("stockfish.analysis threads and hash_mb must be >= 1")
    if config.ratings.tau <= 0:
        raise ValueError("ratings.tau must be > 0")
    if config.ratings.benchmark_rd <= 0:
        raise ValueError("ratings.benchmark_rd must be > 0")
    # Providers and their model lists are now optional in config.yaml.
    # Connections and model discovery are handled at runtime via the web UI.


def _parse_stockfish_level(value: object) -> int | str:
    if isinstance(value, str) and value.strip().lower() in {"max", "full"}:
        return "max"
    try:
        level = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        raise ValueError(
            f"stockfish.levels entries must be an Elo number or 'max', got {value!r}"
        ) from None
    if level < 1:
        raise ValueError("stockfish.levels Elo values must be >= 1")
    return level


def _parse_supports_vision(value: object) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    raise ValueError(
        f"model.supports_vision must be true/false when provided, got {value!r}"
    )


def _parse_reasoning_effort(value: object) -> ReasoningEffort | None:
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip().lower()
        if not text or text in {"none", "default", "auto"}:
            return None
        if text in REASONING_EFFORTS:
            return text  # type: ignore[return-value]
    raise ValueError(
        "game.reasoning_effort must be one of "
        f"{'/'.join(REASONING_EFFORTS)}/null, got {value!r}"
    )
