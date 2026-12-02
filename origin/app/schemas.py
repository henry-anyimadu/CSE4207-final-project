"""Validation contract matching simulator/gamesim/models.py."""
from datetime import datetime
from enum import Enum
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class GameMode(str, Enum):
    ARENA = "arena"
    ROCKET = "rocket"


class EventType(str, Enum):
    MATCH_START = "match_start"
    MATCH_END = "match_end"
    TICK = "tick"
    KILL = "kill"
    DEATH = "death"
    ASSIST = "assist"
    DAMAGE = "damage"
    HEADSHOT = "headshot"
    GOAL = "goal"
    SHOT = "shot"
    SAVE = "save"
    DEMO = "demo"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", use_enum_values=True)


class Vec3(_Strict):
    x: float
    y: float
    z: float = 0.0


class TeamInfo(_Strict):
    team_id: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=80)


class PlayerInfo(_Strict):
    player_id: str = Field(min_length=1, max_length=64)
    display_name: str = Field(min_length=1, max_length=80)
    team_id: str | None = Field(default=None, min_length=1, max_length=64)


class MatchStartPayload(_Strict):
    kind: Literal["match_start"] = "match_start"
    run_id: str = Field(min_length=1, max_length=64)
    mode: GameMode
    duration_s: int = Field(ge=0)
    stats: list[str]
    teams: list[TeamInfo] = Field(default_factory=list)
    players: list[PlayerInfo]


class PlayerState(_Strict):
    player_id: str
    pos: Vec3
    boost: int | None = Field(default=None, ge=0, le=100)
    health: int | None = Field(default=None, ge=0, le=100)


class TickPayload(_Strict):
    kind: Literal["tick"] = "tick"
    time_remaining_s: float | None = None
    overtime: bool = False
    team_scores: dict[str, int] = Field(default_factory=dict)
    ball: Vec3 | None = None
    players: list[PlayerState]


class MatchEndPayload(_Strict):
    kind: Literal["match_end"] = "match_end"
    reason: Literal["time_expired", "overtime_goal", "score_limit", "shutdown"]
    elapsed_s: float
    team_scores: dict[str, int] = Field(default_factory=dict)
    winner_team_id: str | None = None
    winner_player_id: str | None = None


Payload = Annotated[
    MatchStartPayload | TickPayload | MatchEndPayload,
    Field(discriminator="kind"),
]


class GameplayEvent(_Strict):
    event_id: str = Field(min_length=1, max_length=120)
    match_id: int
    run_id: str = Field(min_length=1, max_length=64)
    seq: int = Field(ge=0)
    type: EventType
    timestamp: datetime
    game_time_s: float = Field(ge=0.0)
    player_id: str | None = None
    target_player_id: str | None = None
    team_id: str | None = None
    points: int = 0
    stat: str | None = None
    value: int = 1
    team_score_delta: int = 0
    payload: Payload | None = None

    @model_validator(mode="after")
    def validate_event(self):
        if self.timestamp.tzinfo is None or self.timestamp.utcoffset() is None:
            raise ValueError("timestamp must include a timezone, e.g. Z")
        if self.type == EventType.MATCH_START.value and not isinstance(self.payload, MatchStartPayload):
            raise ValueError("match_start requires a match_start payload")
        if self.type == EventType.TICK.value and not isinstance(self.payload, TickPayload):
            raise ValueError("tick requires a tick payload")
        if self.type == EventType.MATCH_END.value and not isinstance(self.payload, MatchEndPayload):
            raise ValueError("match_end requires a match_end payload")
        return self