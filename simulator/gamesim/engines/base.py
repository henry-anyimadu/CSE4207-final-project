"""Deterministic match engine base class and timeline.

An engine is pure game logic: given a seed it always produces the same
requests in the same order. Wall-clock pacing lives in ``gamesim.runner``.
That split is what makes benchmark runs repeatable.

Each engine also keeps the per-player numbers the origin should end up with
(``expected``), using the origin's own rules (a kill adds a death to the
target, ``score`` adds points, ``boost`` overwrites). Tests and the k6
correctness checks compare against it.
"""

from __future__ import annotations

import math
import random
from abc import ABC, abstractmethod
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

from ..config import MatchGroup
from ..models import (
    EventCreate,
    MatchCreate,
    Op,
    PlayerCreate,
    TeamCreate,
    event_id_for,
    player_id_for,
)
from .names import gamer_tags


class GameEngine(ABC):
    #: True if the engine wants ``on_tick`` calls (rocket boost simulation)
    uses_ticks = False

    def __init__(self, match_id: int, spec: MatchGroup, seed: int, epoch: datetime | None = None):
        self.match_id = match_id
        self.spec = spec
        # String seeds are hashed with SHA-512 -> stable across Python processes.
        self.rng = random.Random(f"gamesim:{seed}:{match_id}")
        self.epoch = epoch or datetime.now(UTC)
        self.seq = 0
        self.game_time = 0.0
        self.finished = False
        self.teams: list[TeamCreate] = []
        self.team_of: dict[int, int] = {}
        self.usernames: dict[int, str] = {}
        self.expected: dict[int, dict[str, int]] = {}
        self._setup()

    # ---- hooks -----------------------------------------------------------------
    @abstractmethod
    def _setup(self) -> None:
        """Create teams/players and initial state (call ``add_teams``)."""

    @abstractmethod
    def on_action(self) -> list[Op]:
        """One gameplay moment (kill, shot, ...)."""

    def on_tick(self) -> list[Op]:
        return []

    @abstractmethod
    def result(self) -> dict:
        """Final summary for logs (winner etc.)."""

    # ---- helpers ---------------------------------------------------------------
    @property
    def player_ids(self) -> list[int]:
        return list(self.team_of)

    def roster(self, team_id: int) -> list[int]:
        return [p for p, t in self.team_of.items() if t == team_id]

    def add_teams(self, team_names: list[str], players_per_team: list[int]) -> None:
        names = gamer_tags(self.rng, sum(players_per_team))
        n = 0
        for i, (tname, size) in enumerate(zip(team_names, players_per_team, strict=True)):
            members = []
            for _ in range(size):
                n += 1
                pid = player_id_for(self.match_id, n)
                members.append(PlayerCreate(player_id=pid, username=names[n - 1]))
                self.team_of[pid] = i + 1
                self.usernames[pid] = names[n - 1]
                self.expected[pid] = {"kills": 0, "deaths": 0, "assists": 0, "score": 0, "boost": 0}
            self.teams.append(TeamCreate(team_id=i + 1, name=tname, players=members))

    def _op(self, kind, body=None, reason=None) -> Op:
        op = Op(
            kind=kind,
            match_id=self.match_id,
            seq=self.seq,
            game_time_s=round(self.game_time, 3),
            body=body,
            reason=reason,
        )
        self.seq += 1
        return op

    def event(
        self,
        type: str,
        player: int,
        *,
        target: int | None = None,
        points: int = 0,
        boost: int | None = None,
        event_id: str | None = None,
    ) -> Op:
        body = EventCreate(
            event_id=event_id or event_id_for(self.match_id, self.seq),
            type=type,
            timestamp=self.epoch + timedelta(seconds=self.game_time),
            player_id=player,
            target_player_id=target,
            points=points,
            boost=boost,
        )
        # the origin's rules (origin/app/main.py ingest_event)
        e = self.expected[player]
        if type == "kill":
            e["kills"] += 1
            e["score"] += points
            self.expected[target]["deaths"] += 1
        elif type == "death":
            e["deaths"] += 1
        elif type == "assist":
            e["assists"] += 1
            e["score"] += points
        elif type == "score":
            e["score"] += points
        elif type == "boost":
            e["boost"] = boost
        return self._op("event", body)

    def create(self) -> Op:
        body = MatchCreate(match_id=self.match_id, duration_seconds=self.spec.duration_s, teams=self.teams)
        return self._op("create_match", body)

    def finish(self, reason: str) -> Op:
        self.finished = True
        return self._op("finish_match", reason=reason)

    def team_scores(self) -> dict[int, int]:
        """What the origin reports as teamScore: the sum of its players' scores."""
        out = {t.team_id: 0 for t in self.teams}
        for pid, team in self.team_of.items():
            out[team] += self.expected[pid]["score"]
        return out


def timeline(engine: GameEngine) -> Iterator[tuple[float, list[Op]]]:
    """Yield ``(game_time_s, ops)`` in order until the match ends.

    Actions (and rocket boost ticks) sit on fixed grids (k / rate), computed
    from integer counters so there is no drift. Nothing is sent at or after
    ``duration_s``: the origin rejects events once its clock runs out, so the
    match is finished exactly at full time.
    """
    spec = engine.spec
    aps = spec.actions_per_second
    hz = spec.tick_hz if engine.uses_ticks else 0.0
    dur = float(spec.duration_s)
    yield 0.0, [engine.create()]

    a_i = t_i = 1
    while True:
        ta = a_i / aps
        tt = t_i / hz if hz > 0 else math.inf
        t = min(ta, tt)
        if t >= dur or engine.finished:
            break
        engine.game_time = t
        ops: list[Op] = []
        if t == ta:
            ops.extend(engine.on_action())
            a_i += 1
        if t == tt:
            ops.extend(engine.on_tick())
            t_i += 1
        yield t, ops
    if not engine.finished:
        engine.game_time = dur
        yield dur, [engine.finish("time_expired")]
