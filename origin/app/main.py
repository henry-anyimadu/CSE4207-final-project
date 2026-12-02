"""Origin FastAPI service aligned with the gamesim wire contract."""
import logging
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Query, Response, status
from prometheus_fastapi_instrumentator import Instrumentator
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from .database import Base, engine, get_db
from .models import (
    GameEvent,
    GameMatch,
    MatchPlayerStats,
    Player,
    STAT_COLUMNS,
    Team,
    utcnow,
)
from .schemas import EventType, GameplayEvent, MatchEndPayload, MatchStartPayload, TickPayload

logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    for attempt in range(1, 31):
        try:
            Base.metadata.create_all(bind=engine)
            logger.info("Database schema ready")
            break
        except SQLAlchemyError:
            if attempt == 30:
                raise
            logger.warning("Database unavailable, retry %s/30", attempt)
            time.sleep(2)
    yield


app = FastAPI(
    title="Live Game Origin API",
    description="Persistent gameplay event ingestion and live match analytics.",
    version="0.2.0",
    lifespan=lifespan,
)
Instrumentator(excluded_handlers=["/health", "/ready", "/metrics"]).instrument(app).expose(
    app, endpoint="/metrics", include_in_schema=False
)


def ensure_utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def get_match_or_404(db: Session, match_id: int, *, lock: bool = False) -> GameMatch:
    stmt = select(GameMatch).where(GameMatch.match_id == match_id)
    if lock:
        stmt = stmt.with_for_update()
    match = db.scalar(stmt)
    if not match:
        raise HTTPException(status_code=404, detail="Match not found")
    return match


def match_as_of(match: GameMatch) -> datetime:
    return ensure_utc(match.as_of or match.updated_at)


def time_remaining_s(match: GameMatch) -> float | None:
    if match.status == "finished":
        return 0.0
    if match.live_state and "time_remaining_s" in match.live_state:
        return match.live_state["time_remaining_s"]
    if match.duration_seconds == 0:
        return None
    elapsed = (datetime.now(timezone.utc) - ensure_utc(match.started_at)).total_seconds()
    return round(max(0.0, match.duration_seconds - elapsed), 2)


def live_players_by_id(match: GameMatch) -> dict[str, dict[str, Any]]:
    if not match.live_state:
        return {}
    return {p["player_id"]: p for p in match.live_state.get("players", [])}


def fetch_team_scores(db: Session, match_id: int) -> dict[str, int]:
    teams = db.scalars(
        select(Team).where(Team.match_id == match_id).order_by(Team.team_id)
    ).all()
    return {t.team_id: t.score for t in teams}


def sorted_stats_rows(db: Session, match: GameMatch):
    rows = db.execute(
        select(MatchPlayerStats, Player)
        .join(Player, Player.player_id == MatchPlayerStats.player_id)
        .where(MatchPlayerStats.match_id == match.match_id)
    ).all()
    stat_names = match.stat_names or []
    primary = "kills" if "kills" in stat_names else ("goals" if "goals" in stat_names else None)
    rows.sort(
        key=lambda row: (
            -row[0].score,
            -(getattr(row[0], primary) if primary else 0),
            row[0].player_id,
        )
    )
    return rows


def format_player_row(
    stats: MatchPlayerStats,
    player: Player,
    stat_names: list[str],
    rank: int | None = None,
    live_player: dict[str, Any] | None = None,
) -> dict[str, Any]:
    entry: dict[str, Any] = {}
    if rank is not None:
        entry["rank"] = rank
    entry.update({
        "player_id": player.player_id,
        "name": player.display_name,
        "score": stats.score,
    })
    if stats.team_id is not None:
        entry["team_id"] = stats.team_id
    for stat in stat_names:
        if stat in STAT_COLUMNS:
            entry[stat] = getattr(stats, stat)
    if live_player:
        if "pos" in live_player:
            entry["pos"] = live_player["pos"]
        if live_player.get("boost") is not None:
            entry["boost"] = live_player["boost"]
        if live_player.get("health") is not None:
            entry["health"] = live_player["health"]
    return entry


def _handle_match_start(db: Session, match_id: int, event: GameplayEvent) -> dict[str, Any]:
    start = event.payload
    assert isinstance(start, MatchStartPayload)

    if db.get(GameEvent, event.event_id) is not None:
        raise HTTPException(status_code=409, detail="duplicate event")

    match = db.scalar(select(GameMatch).where(GameMatch.match_id == match_id).with_for_update())
    now = utcnow()

    if match is not None:
        if match.run_id == start.run_id:
            raise HTTPException(status_code=409, detail="duplicate match_start for run")
        # New simulator run reusing this match_id: wipe previous run state cleanly.
        db.execute(delete(GameEvent).where(GameEvent.match_id == match_id))
        db.execute(delete(MatchPlayerStats).where(MatchPlayerStats.match_id == match_id))
        db.execute(delete(Team).where(Team.match_id == match_id))
        db.flush()

        match.run_id = start.run_id
        match.mode = str(start.mode)
        match.status = "live"
        match.duration_seconds = start.duration_s
        match.stat_names = list(start.stats)
        match.version = event.seq
        match.live_seq = -1
        match.live_state = None
        match.summary = None
        match.started_at = event.timestamp
        match.ended_at = None
        match.as_of = event.timestamp
        match.updated_at = now
    else:
        match = GameMatch(
            match_id=match_id,
            run_id=start.run_id,
            mode=str(start.mode),
            status="live",
            duration_seconds=start.duration_s,
            stat_names=list(start.stats),
            version=event.seq,
            live_seq=-1,
            started_at=event.timestamp,
            as_of=event.timestamp,
            updated_at=now,
        )
        db.add(match)
        db.flush()

    for team in start.teams:
        db.add(Team(match_id=match_id, team_id=team.team_id, name=team.name, score=0))
    db.flush()

    for pl in start.players:
        existing_player = db.get(Player, pl.player_id)
        if existing_player is None:
            db.add(Player(player_id=pl.player_id, display_name=pl.display_name))
        else:
            existing_player.display_name = pl.display_name
    db.flush()

    for pl in start.players:
        db.add(
            MatchPlayerStats(
                match_id=match_id,
                player_id=pl.player_id,
                team_id=pl.team_id,
            )
        )

    db.add(
        GameEvent(
            event_id=event.event_id,
            match_id=match_id,
            run_id=event.run_id,
            seq=event.seq,
            event_type=str(event.type),
            points=event.points,
            value=event.value,
            team_score_delta=event.team_score_delta,
            game_time_s=event.game_time_s,
            occurred_at=event.timestamp,
            received_at=now,
        )
    )

    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="duplicate event")

    return {"accepted": event.event_id, "match_id": match_id, "version": match.version}


@app.get("/health", tags=["Operations"])
def health():
    return {"status": "ok"}


@app.get("/ready", tags=["Operations"])
def ready(db: Session = Depends(get_db)):
    try:
        db.execute(text("SELECT 1"))
    except SQLAlchemyError:
        raise HTTPException(status_code=503, detail="PostgreSQL unavailable")
    return {"status": "ready"}


@app.get("/matches", tags=["Matches"])
def list_matches(db: Session = Depends(get_db)):
    matches = db.scalars(select(GameMatch).order_by(GameMatch.match_id)).all()
    return {
        "matches": [
            {
                "match_id": m.match_id,
                "mode": m.mode,
                "status": m.status,
                "run_id": m.run_id,
                "version": m.version,
                "as_of": match_as_of(m),
            }
            for m in matches
        ]
    }


@app.post("/matches/{match_id}/events", status_code=201, tags=["Events"])
def ingest_event(
    match_id: int,
    event: GameplayEvent,
    response: Response,
    db: Session = Depends(get_db),
):
    if event.match_id != match_id:
        raise HTTPException(status_code=422, detail="match_id in body does not match URL")

    if event.type == EventType.MATCH_START.value:
        return _handle_match_start(db, match_id, event)

    match = get_match_or_404(db, match_id, lock=True)

    # Ignore stragglers from an older simulator run.
    if event.run_id != match.run_id:
        raise HTTPException(status_code=409, detail="event run_id does not match active run")

    # High-frequency live telemetry: overwrite live_state in place without bloating game_events.
    if event.type == EventType.TICK.value:
        if match.status == "finished":
            raise HTTPException(status_code=409, detail="match is finished")
        if event.seq == match.live_seq:
            raise HTTPException(status_code=409, detail="duplicate tick")
        tick = event.payload
        assert isinstance(tick, TickPayload)
        if event.seq > match.live_seq:
            match.live_state = tick.model_dump(mode="json")
            match.live_seq = event.seq
            match.as_of = event.timestamp
        else:
            # Older out-of-order tick under concurrency_per_match > 1: keep newer snapshot.
            response.status_code = status.HTTP_200_OK
        match.version = max(match.version, event.seq)
        match.updated_at = utcnow()
        db.commit()
        return {"accepted": event.event_id, "match_id": match_id, "version": match.version}

    if db.get(GameEvent, event.event_id) is not None:
        raise HTTPException(status_code=409, detail="duplicate event")

    if match.status == "finished" and event.type != EventType.MATCH_END.value:
        raise HTTPException(status_code=409, detail="match is finished")

    now = utcnow()
    db.add(
        GameEvent(
            event_id=event.event_id,
            match_id=match_id,
            run_id=event.run_id,
            seq=event.seq,
            event_type=str(event.type),
            player_id=event.player_id,
            target_player_id=event.target_player_id,
            team_id=event.team_id,
            points=event.points,
            stat=event.stat,
            value=event.value,
            team_score_delta=event.team_score_delta,
            game_time_s=event.game_time_s,
            occurred_at=event.timestamp,
            received_at=now,
        )
    )

    if event.type == EventType.MATCH_END.value:
        end = event.payload
        assert isinstance(end, MatchEndPayload)
        match.status = "finished"
        match.summary = end.model_dump(mode="json")
        match.ended_at = event.timestamp

    # Generic stat + score rule from gamesim/reference.py (no game-specific branching).
    if event.player_id is not None:
        updates: dict[str, Any] = {}
        if event.stat is not None:
            if event.stat not in STAT_COLUMNS:
                raise HTTPException(status_code=422, detail=f"unsupported stat '{event.stat}'")
            updates[event.stat] = getattr(MatchPlayerStats, event.stat) + event.value
        if event.points:
            updates["score"] = MatchPlayerStats.score + event.points
        if updates:
            db.execute(
                update(MatchPlayerStats)
                .where(
                    MatchPlayerStats.match_id == match_id,
                    MatchPlayerStats.player_id == event.player_id,
                )
                .values(**updates)
            )

    if event.team_id is not None and event.team_score_delta:
        db.execute(
            update(Team)
            .where(Team.match_id == match_id, Team.team_id == event.team_id)
            .values(score=Team.score + event.team_score_delta)
        )

    match.version = max(match.version, event.seq)
    match.as_of = event.timestamp
    match.updated_at = now

    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="duplicate event")

    return {"accepted": event.event_id, "match_id": match_id, "version": match.version}


@app.get("/matches/{match_id}/leaderboard", tags=["Analytics"])
def leaderboard(match_id: int, db: Session = Depends(get_db)):
    match = get_match_or_404(db, match_id)
    rows = sorted_stats_rows(db, match)
    return {
        "match_id": match_id,
        "mode": match.mode,
        "status": match.status,
        "as_of": match_as_of(match),
        "version": match.version,
        "team_scores": fetch_team_scores(db, match_id),
        "players": [
            format_player_row(s, p, match.stat_names or [], rank=idx)
            for idx, (s, p) in enumerate(rows, start=1)
        ],
    }


@app.get("/matches/{match_id}/players/{player_id}", tags=["Analytics"])
def player_stats(match_id: int, player_id: str, db: Session = Depends(get_db)):
    match = get_match_or_404(db, match_id)
    record = db.execute(
        select(MatchPlayerStats, Player)
        .join(Player, Player.player_id == MatchPlayerStats.player_id)
        .where(
            MatchPlayerStats.match_id == match_id,
            MatchPlayerStats.player_id == player_id,
        )
    ).first()
    if not record:
        raise HTTPException(status_code=404, detail="Player is not in this match")
    live_player = live_players_by_id(match).get(player_id)
    return {
        "match_id": match_id,
        "status": match.status,
        "as_of": match_as_of(match),
        "version": match.version,
        **format_player_row(record[0], record[1], match.stat_names or [], live_player=live_player),
    }


@app.get("/matches/{match_id}/stats", tags=["Analytics"])
def match_stats(match_id: int, db: Session = Depends(get_db)):
    match = get_match_or_404(db, match_id)
    rows = sorted_stats_rows(db, match)
    stat_names = match.stat_names or []
    count_events = db.scalar(
        select(func.count(GameEvent.event_id)).where(GameEvent.match_id == match_id)
    )
    totals = {
        stat: sum(getattr(s, stat) for s, _ in rows)
        for stat in stat_names
        if stat in STAT_COLUMNS
    }
    return {
        "match_id": match_id,
        "mode": match.mode,
        "status": match.status,
        "duration_s": match.duration_seconds,
        "time_remaining_s": time_remaining_s(match),
        "overtime": bool((match.live_state or {}).get("overtime", False)),
        "as_of": match_as_of(match),
        "version": match.version,
        "team_scores": fetch_team_scores(db, match_id),
        "total_events": count_events,
        "totals": totals,
        "top_player": format_player_row(*rows[0], stat_names, rank=1) if rows else None,
        "summary": match.summary,
    }


@app.get("/matches/{match_id}/state", tags=["Analytics"])
def game_state(match_id: int, db: Session = Depends(get_db)):
    """Live telemetry + score snapshot (Rocket League & Arena modes)."""
    match = get_match_or_404(db, match_id)
    rows = sorted_stats_rows(db, match)
    teams = db.scalars(
        select(Team).where(Team.match_id == match_id).order_by(Team.team_id)
    ).all()
    live_players = live_players_by_id(match)
    live = match.live_state or {}

    team_list = [
        {
            "teamID": team.team_id,
            "name": team.name,
            "playerIds": [s.player_id for s, _ in rows if s.team_id == team.team_id],
            "teamScore": team.score,
        }
        for team in teams
    ]
    players_out = []
    for s, p in rows:
        lp = live_players.get(p.player_id, {})
        players_out.append({
            "playerID": p.player_id,
            "userName": p.display_name,
            "teamID": s.team_id,
            "playerScore": s.score,
            "playerBoost": lp.get("boost"),
            "health": lp.get("health"),
            "pos": lp.get("pos"),
        })

    return {
        "gameID": match_id,
        "mode": match.mode,
        "timeRemaining": time_remaining_s(match),
        "overtime": bool(live.get("overtime", False)),
        "status": match.status,
        "as_of": match_as_of(match),
        "version": match.version,
        "ball": live.get("ball"),
        "teams": team_list,
        "players": players_out,
    }


@app.get("/matches/{match_id}/events/recent", tags=["Events"])
def recent_events(
    match_id: int,
    limit: int = Query(default=20, ge=1, le=100),
    db: Session = Depends(get_db),
):
    match = get_match_or_404(db, match_id)
    events = db.scalars(
        select(GameEvent)
        .where(GameEvent.match_id == match_id)
        .order_by(GameEvent.seq.desc())
        .limit(limit)
    ).all()
    return {
        "match_id": match_id,
        "version": match.version,
        "as_of": match_as_of(match),
        "events": [
            {
                "event_id": e.event_id,
                "seq": e.seq,
                "type": e.event_type,
                "timestamp": ensure_utc(e.occurred_at),
                "game_time_s": e.game_time_s,
                "player_id": e.player_id,
                "target_player_id": e.target_player_id,
                "team_id": e.team_id,
                "points": e.points,
                "stat": e.stat,
                "value": e.value,
                "team_score_delta": e.team_score_delta,
            }
            for e in events
        ],
    }


@app.patch("/matches/{match_id}/finish", tags=["Matches"])
def finish_match(match_id: int, db: Session = Depends(get_db)):
    match = get_match_or_404(db, match_id, lock=True)
    if match.status != "finished":
        match.status = "finished"
        match.ended_at = utcnow()
        match.updated_at = utcnow()
        db.commit()
    return {"match_id": match_id, "status": "finished", "version": match.version}