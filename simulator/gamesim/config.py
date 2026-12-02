"""Scenario configuration: YAML file + environment-variable overrides."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .models import GameMode

# What each game can generate. The origin stores kills/deaths/assists/score/boost,
# so everything else (headshots, goals, shots, saves, demos) arrives as `score`
# events carrying that action's points.
FEATURES = {
    GameMode.ARENA: {"required": {"kills"}, "optional": {"assists", "headshots", "falls"}},
    GameMode.ROCKET: {"required": {"goals", "shots"}, "optional": {"assists", "saves", "demos", "boost"}},
}
FEATURE_ORDER = ["kills", "goals", "shots", "assists", "saves", "demos", "headshots", "falls", "boost"]


class _Cfg(BaseModel):
    model_config = ConfigDict(extra="forbid")


class MatchGroup(_Cfg):
    """A group of identical matches. ``count`` matches run concurrently."""

    mode: GameMode
    count: int = Field(default=1, ge=1, le=500)
    match_id_start: int | None = Field(
        default=None, description="First match id in this group; default continues after the previous group"
    )
    actions_per_second: float = Field(
        default=5.0,
        gt=0,
        le=1000,
        description="Gameplay moments per second per match. One moment can send several events (kill + assists).",
    )
    duration_s: int = Field(default=300, ge=1, le=86400, description="Match length (the origin requires 1-86400)")
    on_end: Literal["stop", "restart"] = Field(
        default="stop", description="restart = start a fresh match with a new id when one finishes"
    )
    start_offset_s: float = Field(default=0.0, ge=0, description="Delay before this group starts")
    features: list[str] | None = Field(default=None, description="Which actions to generate (default: all)")

    # arena-only
    players: int = Field(default=12, ge=2, le=200, description="Split evenly across the two teams")

    # rocket-only
    team_size: int = Field(default=3, ge=1, le=4)
    tick_hz: float = Field(default=10.0, gt=0, le=60, description="Internal boost simulation rate")
    boost_interval_s: float = Field(
        default=1.0, ge=0, description="Min game seconds between boost updates per player (0 = every change)"
    )

    @model_validator(mode="after")
    def _check(self) -> MatchGroup:
        spec = FEATURES[self.mode]
        allowed = spec["required"] | spec["optional"]
        feats = set(self.features) if self.features is not None else set(allowed)
        unknown = feats - allowed
        if unknown:
            raise ValueError(f"unknown features for {self.mode.value}: {sorted(unknown)}; allowed: {sorted(allowed)}")
        missing = spec["required"] - feats
        if missing:
            raise ValueError(f"{self.mode.value} always generates {sorted(missing)}; add them to features")
        self.features = [f for f in FEATURE_ORDER if f in feats]
        if self.mode == GameMode.ARENA and self.players > 200:
            raise ValueError("arena supports at most 200 players (100 per team)")
        return self

    @property
    def player_count(self) -> int:
        return self.team_size * 2 if self.mode == GameMode.ROCKET else self.players

    def has(self, feature: str) -> bool:
        return feature in (self.features or [])


class HttpConfig(_Cfg):
    origin_url: str = "http://game-origin:8000"
    health_path: str = Field(default="/ready", description="/ready also checks PostgreSQL")
    timeout_s: float = Field(default=2.0, gt=0)
    max_retries: int = Field(default=5, ge=0)
    backoff_base_s: float = Field(default=0.1, ge=0)
    backoff_max_s: float = Field(default=2.0, ge=0)
    concurrency_per_match: int = Field(default=4, ge=1, le=64)
    queue_size: int = Field(default=5000, ge=1)
    wait_for_origin_s: float = Field(default=120.0, ge=0, description="0 = don't wait for the health check")


class SimConfig(_Cfg):
    seed: int = 4207
    match_id_offset: int = Field(
        default=0, ge=0, description="Added to every match id: fresh ids per benchmark run without editing YAML"
    )
    sink: Literal["http", "stdout", "file", "null"] = "http"
    output_path: str | None = Field(default=None, description="Target for sink=file (JSON lines)")
    metrics_port: int = Field(default=9100, ge=0, description="0 = no metrics server")
    speed: float = Field(default=1.0, ge=1.0, description="Fast-forward factor (>= 1; the origin runs on wall time)")
    http: HttpConfig = Field(default_factory=HttpConfig)
    matches: list[MatchGroup] = Field(default_factory=lambda: [MatchGroup(mode=GameMode.ARENA)])

    @model_validator(mode="after")
    def _assign_ids(self) -> SimConfig:
        next_id = 101
        taken: set[int] = set()
        for g in self.matches:
            if g.match_id_start is None:
                g.match_id_start = next_id
            g.match_id_start += self.match_id_offset
            ids = set(range(g.match_id_start, g.match_id_start + g.count))
            clash = ids & taken
            if clash:
                raise ValueError(f"match ids overlap between groups: {sorted(clash)[:5]}")
            taken |= ids
            next_id = max(taken) + 1 - self.match_id_offset
        if max(taken) > 2_000_000:
            raise ValueError("match ids must be <= 2,000,000 (player ids are match_id * 1000 + n, a 32-bit int)")
        if self.sink == "file" and not self.output_path:
            raise ValueError("sink=file requires output_path")
        return self

    def match_ids(self) -> list[int]:
        return [g.match_id_start + i for g in self.matches for i in range(g.count)]


ENV_OVERRIDES = {
    "ORIGIN_URL": ("http", "origin_url", str),
    "GAMESIM_ORIGIN_URL": ("http", "origin_url", str),
    "GAMESIM_SEED": (None, "seed", int),
    "GAMESIM_MATCH_ID_OFFSET": (None, "match_id_offset", int),
    "GAMESIM_SINK": (None, "sink", str),
    "GAMESIM_OUTPUT_PATH": (None, "output_path", str),
    "GAMESIM_METRICS_PORT": (None, "metrics_port", int),
    "GAMESIM_SPEED": (None, "speed", float),
    "GAMESIM_WAIT_FOR_ORIGIN_S": ("http", "wait_for_origin_s", float),
}
# These apply to every match group (handy for benchmark sweeps without editing YAML).
GROUP_ENV_OVERRIDES = {
    "GAMESIM_ACTIONS_PER_SECOND": ("actions_per_second", float),
    "GAMESIM_DURATION_S": ("duration_s", int),
    "GAMESIM_ON_END": ("on_end", str),
}


def load_config(path: str | Path | None = None, env: dict[str, str] | None = None) -> SimConfig:
    env = dict(os.environ if env is None else env)
    path = path or env.get("GAMESIM_CONFIG")
    raw: dict = {}
    if path:
        raw = yaml.safe_load(Path(path).read_text()) or {}
    raw.setdefault("http", {})
    for var, (section, key, cast) in ENV_OVERRIDES.items():
        if var in env and env[var] != "":
            (raw[section] if section else raw)[key] = cast(env[var])
    groups = raw.get("matches") or [{"mode": "arena"}]
    for var, (key, cast) in GROUP_ENV_OVERRIDES.items():
        if var in env and env[var] != "":
            for g in groups:
                g[key] = cast(env[var])
    raw["matches"] = groups
    return SimConfig.model_validate(raw)
