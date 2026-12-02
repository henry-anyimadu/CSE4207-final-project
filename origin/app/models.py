"""Relational storage aligned with the gamesim event contract."""
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import (
    DateTime,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    JSON,
    String,
)
from sqlalchemy.orm import Mapped, mapped_column

from .database import Base

STAT_COLUMNS: frozenset[str] = frozenset({
    "kills",
    "deaths",
    "assists",
    "damage",
    "headshots",
    "goals",
    "shots",
    "saves",
    "demos",
})


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Player(Base):
    __tablename__ = "players"

    player_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    display_name: Mapped[str] = mapped_column(String(80), nullable=False)


class GameMatch(Base):
    __tablename__ = "matches"

    match_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    mode: Mapped[str | None] = mapped_column(String(16), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="live")
    duration_seconds: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    stat_names: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=-1)
    live_seq: Mapped[int] = mapped_column(Integer, nullable=False, default=-1)
    live_state: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    summary: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    as_of: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Team(Base):
    __tablename__ = "teams"

    match_id: Mapped[int] = mapped_column(ForeignKey("matches.match_id"), primary_key=True)
    team_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    score: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class MatchPlayerStats(Base):
    __tablename__ = "match_player_stats"

    match_id: Mapped[int] = mapped_column(ForeignKey("matches.match_id"), primary_key=True)
    player_id: Mapped[str] = mapped_column(ForeignKey("players.player_id"), primary_key=True)
    team_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    score: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    # Arena stats
    kills: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    deaths: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    assists: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    damage: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    headshots: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    # Rocket stats
    goals: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    shots: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    saves: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    demos: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    __table_args__ = (
        ForeignKeyConstraint(["match_id", "team_id"], ["teams.match_id", "teams.team_id"]),
        Index("ix_match_player_stats_rank", "match_id", "score"),
    )


class GameEvent(Base):
    __tablename__ = "game_events"

    event_id: Mapped[str] = mapped_column(String(120), primary_key=True)
    match_id: Mapped[int] = mapped_column(ForeignKey("matches.match_id"), nullable=False, index=True)
    run_id: Mapped[str] = mapped_column(String(64), nullable=False)
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    event_type: Mapped[str] = mapped_column(String(24), nullable=False)
    player_id: Mapped[str | None] = mapped_column(ForeignKey("players.player_id"), nullable=True)
    target_player_id: Mapped[str | None] = mapped_column(ForeignKey("players.player_id"), nullable=True)
    team_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    points: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    stat: Mapped[str | None] = mapped_column(String(32), nullable=True)
    value: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    team_score_delta: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    game_time_s: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    __table_args__ = (Index("ix_game_events_match_seq", "match_id", "seq"),)