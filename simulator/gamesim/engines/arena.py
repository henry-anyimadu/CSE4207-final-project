"""Arena shooter: two teams, kills / deaths / assists / headshots / falls.

The small, heavily-read leaderboard from the design doc. Players get a hidden
skill rating so the leaderboard has a realistic spread.

    kill       -> POST event type=kill (points 100; the origin adds the target's death)
    assist     -> type=assist (50) for teammates who helped
    headshot   -> type=score (25 bonus on top of the kill)
    fall       -> type=death with no killer (environmental death)
"""

from __future__ import annotations

from ..models import Op
from .base import GameEngine

POINTS = {"kill": 100, "assist": 50, "headshot": 25}
FALL_PROB = 0.05


class ArenaEngine(GameEngine):
    def _setup(self) -> None:
        n = self.spec.players
        self.add_teams(["Team 1", "Team 2"], [(n + 1) // 2, n // 2])
        self.skill = {pid: self.rng.lognormvariate(0.0, 0.35) for pid in self.player_ids}

    def _weighted(self, pool: list[int], inverse: bool = False) -> int:
        w = [1.0 / self.skill[p] if inverse else self.skill[p] for p in pool]
        return self.rng.choices(pool, weights=w)[0]

    def on_action(self) -> list[Op]:
        ids = self.player_ids
        if self.spec.has("falls") and self.rng.random() < FALL_PROB:
            return [self.event("death", self._weighted(ids, inverse=True))]

        attacker = self._weighted(ids)
        team = self.team_of[attacker]
        victim = self._weighted([p for p in ids if self.team_of[p] != team], inverse=True)
        ops = [self.event("kill", attacker, target=victim, points=POINTS["kill"])]

        if self.spec.has("assists"):
            mates = [p for p in self.roster(team) if p != attacker]
            k = self.rng.choices([0, 1, 2], weights=[0.45, 0.40, 0.15])[0]
            for a in self.rng.sample(mates, k=min(k, len(mates))):
                ops.append(self.event("assist", a, points=POINTS["assist"]))
        if self.spec.has("headshots") and self.rng.random() < min(0.6, 0.2 * self.skill[attacker]):
            ops.append(self.event("score", attacker, points=POINTS["headshot"]))
        return ops

    def result(self) -> dict:
        scores = self.team_scores()
        top = max(self.player_ids, key=lambda p: (self.expected[p]["score"], self.expected[p]["kills"], -p))
        winner = None if scores[1] == scores[2] else max(scores, key=scores.get)
        return {"team_scores": scores, "winner_team": winner, "top_player": self.usernames[top]}
