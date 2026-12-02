"""Rocket-League-style car soccer: Blue (team 1) vs Orange (team 2).

The "large, intensive game" from the design meeting. Besides scoring actions
it streams each car's boost level (0-100), the meeting's ``playerBoost``.

    shot   -> type=score (20)
    goal   -> type=score (100), right after that player's shot
    assist -> type=assist (50) for a teammate on a goal
    save   -> type=score (50) for a defender
    demo   -> type=score (25)
    boost  -> type=boost, when a player's level changed, at most every
              ``boost_interval_s`` per player (cars burn and pick up boost
              at ``tick_hz``)

The origin has no goals column, so goals are tracked here for the result and
the leaderboard ranks by score (as Rocket League's scoreboard does).
"""

from __future__ import annotations

from ..models import Op
from .base import GameEngine

POINTS = {"goal": 100, "assist": 50, "save": 50, "shot": 20, "demo": 25}
BLUE, ORANGE = 1, 2


class RocketEngine(GameEngine):
    uses_ticks = True

    def _setup(self) -> None:
        size = self.spec.team_size
        self.add_teams(["Blue", "Orange"], [size, size])
        self.skill = {pid: self.rng.lognormvariate(0.0, 0.3) for pid in self.player_ids}
        self.goals = {BLUE: 0, ORANGE: 0}
        self.boost = {pid: 33 for pid in self.player_ids}
        self.sent_boost: dict[int, tuple[int, float]] = {}
        self.momentum = BLUE if self.rng.random() < 0.5 else ORANGE

    def _strength(self, team: int) -> float:
        r = self.roster(team)
        return sum(self.skill[p] for p in r) / len(r)

    def _pick(self, team: int) -> int:
        r = self.roster(team)
        return self.rng.choices(r, weights=[self.skill[p] for p in r])[0]

    def on_action(self) -> list[Op]:
        wb = self._strength(BLUE) * (1.3 if self.momentum == BLUE else 1.0)
        wo = self._strength(ORANGE) * (1.3 if self.momentum == ORANGE else 1.0)
        attack = self.rng.choices([BLUE, ORANGE], weights=[wb, wo])[0]
        defend = ORANGE if attack == BLUE else BLUE

        if self.spec.has("demos") and self.rng.random() < 0.2:
            attacker, victim = self._pick(attack), self.rng.choice(self.roster(defend))
            self.boost[victim] = 33  # respawn
            self.boost[attacker] = max(0, self.boost[attacker] - 20)
            return [self.event("score", attacker, points=POINTS["demo"])]

        shooter = self._pick(attack)
        ops = [self.event("score", shooter, points=POINTS["shot"])]
        p_goal = min(0.6, max(0.08, 0.22 * self.skill[shooter] / self._strength(defend)))
        if self.rng.random() < p_goal:
            self.goals[attack] += 1
            ops.append(self.event("score", shooter, points=POINTS["goal"]))
            mates = [p for p in self.roster(attack) if p != shooter]
            if self.spec.has("assists") and mates and self.rng.random() < 0.6:
                ops.append(self.event("assist", self.rng.choice(mates), points=POINTS["assist"]))
            self.momentum = defend  # conceding team kicks off
            for p in self.player_ids:
                self.boost[p] = 33  # kickoff reset
        elif self.spec.has("saves") and self.rng.random() < 0.6:
            ops.append(self.event("score", self._pick(defend), points=POINTS["save"]))
            self.momentum = defend
        return ops

    def on_tick(self) -> list[Op]:
        if not self.spec.has("boost"):
            return []
        ops = []
        for pid in self.player_ids:
            r = self.rng.random()
            if self.boost[pid] > 0 and r < 0.3:
                self.boost[pid] = max(0, self.boost[pid] - 3)  # boosting
            elif r < 0.31:
                self.boost[pid] = 100  # big pad
            elif r < 0.36:
                self.boost[pid] = min(100, self.boost[pid] + 12)  # small pad
            last = self.sent_boost.get(pid)
            value = self.boost[pid]
            if last is not None and (last[0] == value or self.game_time - last[1] < self.spec.boost_interval_s):
                continue
            self.sent_boost[pid] = (value, self.game_time)
            ops.append(self.event("boost", pid, boost=value))
        return ops

    def result(self) -> dict:
        b, o = self.goals[BLUE], self.goals[ORANGE]
        winner = None if b == o else ("Blue" if b > o else "Orange")
        return {"goals": {"Blue": b, "Orange": o}, "winner": winner}
