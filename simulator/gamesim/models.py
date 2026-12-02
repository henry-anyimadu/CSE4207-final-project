"""Request bodies for the origin API (``origin/app/schemas.py``) and the
simulator's unit of work, the ``Op``.

The schemas below mirror the origin's validation rules, so everything the
simulator generates is checked against the same rules before it is sent (and
the tests catch drift if either side changes).

A match is three kinds of requests:

    POST  /matches                     MatchCreate   (once, first)
    POST  /matches/{match_id}/events   EventCreate   (kill / death / assist / score / boost)
    PATCH /matches/{match_id}/finish   (no body)     (once, last)
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Literal

from pydantic import BaseModel, Field, model_validator

# --------------------------------------------------------------------------- origin schemas


class PlayerCreate(BaseModel):
    player_id: int = Field(gt=0)
    username: str = Field(min_length=1, max_length=80)


class TeamCreate(BaseModel):
    team_id: int = Field(gt=0)
    name: str = Field(min_length=1, max_length=80)
    players: list[PlayerCreate] = Field(min_length=1, max_length=100)


class MatchCreate(BaseModel):
    match_id: int = Field(gt=0)
    duration_seconds: int = Field(default=600, gt=0, le=86400)
    teams: list[TeamCreate] = Field(min_length=2, max_length=2)

    @model_validator(mode="after")
    def unique_ids(self):
        if len({t.team_id for t in self.teams}) != len(self.teams):
            raise ValueError("Team IDs must be unique within a match")
        player_ids = [p.player_id for t in self.teams for p in t.players]
        if len(set(player_ids)) != len(player_ids):
            raise ValueError("Each player can belong to only one team in a match")
        return self


EventType = Literal["kill", "death", "assist", "score", "boost"]


class EventCreate(BaseModel):
    event_id: str = Field(min_length=1, max_length=120)
    type: EventType
    timestamp: datetime
    player_id: int = Field(gt=0)
    target_player_id: int | None = Field(default=None, gt=0)
    points: int = Field(default=0, ge=0, le=10000)
    boost: int | None = Field(default=None, ge=0, le=100)

    @model_validator(mode="after")
    def validate_by_type(self):
        if self.timestamp.tzinfo is None or self.timestamp.utcoffset() is None:
            raise ValueError("timestamp must include a timezone, e.g. Z")
        if self.type == "kill":
            if self.target_player_id is None or self.target_player_id == self.player_id:
                raise ValueError("kill requires a different target_player_id")
        elif self.target_player_id is not None:
            raise ValueError("target_player_id is only allowed for kill events")
        if self.type == "boost" and self.boost is None:
            raise ValueError("boost events require boost between 0 and 100")
        if self.type != "boost" and self.boost is not None:
            raise ValueError("boost is only allowed for boost events")
        return self


# --------------------------------------------------------------------------- simulator ops


class GameMode(str, Enum):
    ARENA = "arena"
    ROCKET = "rocket"


OpKind = Literal["create_match", "event", "finish_match"]


@dataclass(frozen=True)
class Op:
    """One request to the origin, in game-time order for its match."""

    kind: OpKind
    match_id: int
    seq: int  # 0 = create_match, strictly increasing per match
    game_time_s: float
    body: MatchCreate | EventCreate | None = None
    reason: str | None = None  # finish_match only: why the match ended

    @property
    def method(self) -> str:
        return {"create_match": "POST", "event": "POST", "finish_match": "PATCH"}[self.kind]

    @property
    def path(self) -> str:
        if self.kind == "create_match":
            return "/matches"
        if self.kind == "event":
            return f"/matches/{self.match_id}/events"
        return f"/matches/{self.match_id}/finish"

    @property
    def type(self) -> str:
        """Metric label: create_match / kill / death / assist / score / boost / finish_match."""
        return self.body.type if self.kind == "event" else self.kind

    @property
    def label(self) -> str:
        return self.body.event_id if self.kind == "event" else f"{self.kind} {self.match_id}"

    def json_body(self) -> dict | None:
        if self.body is None:
            return None
        return self.body.model_dump(mode="json", exclude_none=True)

    def to_json_dict(self) -> dict:
        """Line format for the stdout/file sinks and `gamesim generate`."""
        d = {"method": self.method, "path": self.path, "game_time_s": self.game_time_s}
        if self.body is not None:
            d["body"] = self.json_body()
        return d


def player_id_for(match_id: int, n: int) -> int:
    """Origin player ids are global integers: match 101, player 7 -> 101007."""
    return match_id * 1000 + n


def event_id_for(match_id: int, seq: int) -> str:
    return f"match{match_id}-event{seq}"
