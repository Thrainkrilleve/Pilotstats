"""
Fleet tracking with the fleet boss's ESI token.

A tracked fleet's roster is polled about once a minute. Each pilot gets one
FleetMember row per hull flown (first and last seen). Tracking ends by
itself when the boss leaves the fleet, hands boss over, or the token stops
working; it never retries in a loop.
"""

# Standard Library
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from decimal import Decimal
from typing import Optional

# Django
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

# Alliance Auth
from allianceauth.eveonline.models import EveCharacter

from esi.exceptions import HTTPClientError
from esi.models import Token

from . import providers
from .app_settings import FLEET_SCOPE, SESSION_LINK_MINUTES
from .models import ISK_RATE_MIN_SECONDS, CombatLogUpload, FleetMember, TrackedFleet
from .parsing import TIMELINE_BUCKETS, TIMELINE_MAX_POINTS, TIMELINE_SERIES

logger = logging.getLogger(__name__)


class FleetError(Exception):
    """Why a fleet can't be (or stops being) tracked, in words for the user."""


def boss_token(character_id: int):
    return Token.get_token(character_id, [FLEET_SCOPE])


def fleet_of(character_id: int, token):
    """(fleet_id, fleet_boss_id) for the character, or FleetError when not in a fleet."""
    try:
        info = providers.character_fleet(character_id, token)
    except HTTPClientError as exc:
        if exc.status_code == 404:
            raise FleetError("That character isn't in a fleet.") from exc
        raise
    return int(_get(info, "fleet_id")), int(_get(info, "fleet_boss_id") or 0)


def start_tracking(user, token) -> TrackedFleet:
    """Begin tracking the fleet *token*'s character bosses. Reuses an open row for the same fleet."""
    character = EveCharacter.objects.filter(character_id=token.character_id).first()
    if character is None:
        raise FleetError("That character isn't on Auth yet.")
    fleet_id, boss_id = fleet_of(token.character_id, token)
    if boss_id and boss_id != token.character_id:
        raise FleetError("Only the fleet boss can start tracking a fleet.")
    tracked = TrackedFleet.objects.filter(fleet_id=fleet_id, ended_at__isnull=True).first()
    if tracked is None:
        tracked = TrackedFleet.objects.create(fleet_id=fleet_id, boss=character, started_by=user)
    return tracked


def end_tracking(fleet: TrackedFleet, reason: str) -> None:
    fleet.ended_at = timezone.now()
    fleet.end_reason = reason[:255]
    fleet.save(update_fields=["ended_at", "end_reason"])


def poll_fleet(fleet: TrackedFleet, now=None) -> None:
    """Refresh one open fleet's roster, or close it with a reason."""
    now = now or timezone.now()
    boss_id = fleet.boss.character_id
    token = boss_token(boss_id)
    if token is None:
        end_tracking(fleet, "The boss's fleet token is missing or expired.")
        return
    try:
        current_fleet, current_boss = fleet_of(boss_id, token)
    except FleetError:
        end_tracking(fleet, "The boss left the fleet.")
        return
    if current_fleet != fleet.fleet_id:
        end_tracking(fleet, "The boss is now in a different fleet.")
        return
    if current_boss and current_boss != boss_id:
        end_tracking(fleet, "The boss handed fleet boss to someone else.")
        return
    try:
        members = providers.fleet_members(fleet.fleet_id, token)
    except HTTPClientError as exc:
        if exc.status_code in (403, 404):
            end_tracking(fleet, "ESI no longer shows this fleet's members to the boss.")
            return
        raise
    record_members(fleet, members, now)


def record_members(fleet: TrackedFleet, members, now) -> None:
    rows = [
        (int(_get(m, "character_id")), int(_get(m, "ship_type_id")))
        for m in members
        if _get(m, "character_id") and _get(m, "ship_type_id")
    ]
    on_auth = {
        c.character_id: c
        for c in EveCharacter.objects.filter(character_id__in={cid for cid, _ in rows})
    }
    with transaction.atomic():
        for character_id, ship_type_id in rows:
            member, created = FleetMember.objects.get_or_create(
                fleet=fleet,
                eve_character_id=character_id,
                ship_type_id=ship_type_id,
                defaults={
                    "character": on_auth.get(character_id),
                    "first_seen": now,
                    "last_seen": now,
                },
            )
            if not created:
                member.last_seen = now
                if member.character_id is None and character_id in on_auth:
                    member.character = on_auth[character_id]
                member.save(update_fields=["last_seen", "character"])
        fleet.last_polled_at = now
        fleet.save(update_fields=["last_polled_at"])


def hull_for_session(session: CombatLogUpload):
    """Ship type id a tracked fleet saw this session's character flying, or None.

    Caches the answer on ``session.ship_type_id``.
    """
    if session.ship_type_id:
        return session.ship_type_id
    if not session.session_started or not session.session_ended:
        return None
    slack = timedelta(minutes=SESSION_LINK_MINUTES)
    member = (
        FleetMember.objects.filter(
            character_id=session.character_id,
            first_seen__lte=session.session_ended + slack,
            last_seen__gte=session.session_started - slack,
        )
        .order_by("-last_seen")
        .first()
    )
    if member is None:
        return None
    CombatLogUpload.objects.filter(pk=session.pk).update(ship_type_id=member.ship_type_id)
    session.ship_type_id = member.ship_type_id
    return member.ship_type_id


@dataclass
class Coverage:
    on_auth: int = 0
    with_log: int = 0
    not_on_auth: int = 0
    rows: list = field(default_factory=list)


def _fleet_end(fleet: TrackedFleet):
    return fleet.ended_at or fleet.last_polled_at or timezone.now()


def coverage(fleet: TrackedFleet) -> Coverage:
    """Who was in the fleet, and which Auth pilots uploaded a Gamelog for that time.

    One row per pilot: ``hulls``, ``first_seen`` / ``last_seen`` (their time
    in fleet), and ``sessions``, every uploaded session of theirs that
    overlaps that time give or take ``SESSION_LINK_MINUTES`` (several when
    they relogged). ``session`` is the first of them.
    """
    end = _fleet_end(fleet)
    slack = timedelta(minutes=SESSION_LINK_MINUTES)
    members = list(fleet.members.select_related("character").order_by("first_seen"))
    character_pks = {m.character_id for m in members if m.character_id}
    uploads = list(
        CombatLogUpload.objects.filter(
            Q(character_id__in=character_pks),
            session_started__lte=end + slack,
            session_ended__gte=fleet.started_at - slack,
        )
        .select_related("character")
        .order_by("session_started")
    )

    result = Coverage()
    seen_pilots = {}
    for member in members:
        pilot = seen_pilots.setdefault(member.eve_character_id, {
            "eve_character_id": member.eve_character_id,
            "character": member.character,
            "hulls": [],
            "first_seen": member.first_seen,
            "last_seen": member.last_seen,
            "sessions": [],
        })
        if member.ship_type_id not in pilot["hulls"]:
            pilot["hulls"].append(member.ship_type_id)
        pilot["first_seen"] = min(pilot["first_seen"], member.first_seen)
        pilot["last_seen"] = max(pilot["last_seen"], member.last_seen)
    for pilot in seen_pilots.values():
        if pilot["character"] is not None:
            pilot["sessions"] = [
                upload for upload in uploads
                if upload.character_id == pilot["character"].pk
                and upload.session_started <= pilot["last_seen"] + slack
                and upload.session_ended >= pilot["first_seen"] - slack
            ]
        pilot["session"] = pilot["sessions"][0] if pilot["sessions"] else None
        if pilot["character"] is None:
            result.not_on_auth += 1
        else:
            result.on_auth += 1
            if pilot["sessions"]:
                result.with_log += 1
        result.rows.append(pilot)
    return result


# ---------------------------------------------------------------------------
# Battle report: the members' uploaded logs, added up for the fleet
# ---------------------------------------------------------------------------

REPORT_SERIES = TIMELINE_SERIES  # damage_out, damage_in, remote_rep_in, remote_rep_out
MIN_CLIP_SLACK_SECONDS = 60  # roster polls are a minute apart


def _timeline_start(timeline: dict):
    return datetime.strptime(timeline["start"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt_timezone.utc)


def _overlap_seconds(start, end, window_start, window_end) -> float:
    if not start or not end:
        return 0.0
    return max((min(end, window_end) - max(start, window_start)).total_seconds(), 0.0)


@dataclass
class PilotReport:
    character: EveCharacter
    hulls: list
    sessions: list
    totals: dict
    seconds: float
    whole_session: bool  # some session had no timeline, so it counted whole
    isk_per_hour: Optional[Decimal]
    share: float = 0.0

    @property
    def dps(self) -> Optional[float]:
        return self.totals["damage_out"] / self.seconds if self.seconds else None


@dataclass
class BattleReport:
    pilots: list
    totals: dict
    span_seconds: float
    on_auth: int
    with_log: int
    not_on_auth: int
    chart: dict

    @property
    def dps(self) -> Optional[float]:
        return self.totals["damage_out"] / self.span_seconds if self.span_seconds else None


def _clip(session: CombatLogUpload, window_start, window_end, buckets: list) -> tuple:
    """This session's totals inside the window: ``(totals, whole_session)``.

    With a timeline, only buckets that overlap the window count (each one
    also goes to *buckets* for the fleet chart as ``(start, seconds, kind,
    amount)``). Without one, the whole session counts.
    """
    timeline = session.timeline or {}
    if not timeline.get("bucket"):
        totals = {
            "damage_out": session.damage_out, "damage_in": session.damage_in,
            "remote_rep_in": session.reps_received_total, "remote_rep_out": session.reps_given_total,
        }
        return totals, True
    size = timeline["bucket"]
    start = _timeline_start(timeline)
    totals = dict.fromkeys(REPORT_SERIES, 0)
    for kind in REPORT_SERIES:
        for index, amount in enumerate(timeline.get(kind) or []):
            bucket_start = start + timedelta(seconds=index * size)
            if amount and bucket_start < window_end and bucket_start + timedelta(seconds=size) > window_start:
                totals[kind] += amount
                buckets.append((bucket_start, size, kind, amount))
    return totals, False


def _session_isk_per_hour(sessions: list) -> Optional[Decimal]:
    """Payout ISK per logged hour over these sessions (the session figure, not clipped)."""
    isk = Decimal(0)
    seconds = 0.0
    for session in sessions:
        if session.payout_isk is not None and session.duration_seconds >= ISK_RATE_MIN_SECONDS:
            isk += session.payout_isk
            seconds += session.duration_seconds
    return isk * 3600 / Decimal(str(seconds)) if seconds else None


def _fleet_chart(buckets: list, start, end) -> dict:
    """The clipped buckets on one grid, in the session timeline's shape (parsing.build_timeline)."""
    if not buckets:
        return {}
    # Clipping keeps a little slack either side, so a bucket can start before
    # the fleet or end after it: widen the grid instead of piling them up at
    # the edges.
    start = min([start] + [bucket_start for bucket_start, _, _, _ in buckets])
    end = max([end] + [bucket_start + timedelta(seconds=size) for bucket_start, size, _, _ in buckets])
    start = start.replace(second=0, microsecond=0)
    span = max((end - start).total_seconds(), 0)
    largest = max(size for _, size, _, _ in buckets)
    size = next(
        (b for b in TIMELINE_BUCKETS if b >= largest and span // b + 1 <= TIMELINE_MAX_POINTS),
        TIMELINE_BUCKETS[-1],
    )
    points = min(int(span // size) + 1, TIMELINE_MAX_POINTS)
    series = {kind: [0] * points for kind in REPORT_SERIES}
    for bucket_start, _, kind, amount in buckets:
        index = int((bucket_start - start).total_seconds() // size)
        series[kind][min(max(index, 0), points - 1)] += amount
    return {"start": start.strftime("%Y-%m-%dT%H:%M:%SZ"), "bucket": size, **series}


def battle_report(fleet: TrackedFleet, cover: Optional[Coverage] = None) -> BattleReport:
    """Damage and reps from the members' uploaded logs, counted only while each was in the fleet.

    Each pilot's sessions (``coverage``) are clipped to their own time in
    fleet, a minute either side (or one timeline bucket, if larger), so a pilot
    who joined late isn't credited with what they did before. A session
    without a timeline can't be clipped and counts whole (``whole_session``).
    Payouts can't be split by time, so ISK per hour is each pilot's session
    figure and isn't added up for the fleet.
    """
    cover = cover or coverage(fleet)
    end = _fleet_end(fleet)
    buckets: list = []
    pilots = []
    totals = dict.fromkeys(REPORT_SERIES, 0)
    for row in cover.rows:
        if not row["sessions"]:
            continue
        pilot_totals = dict.fromkeys(REPORT_SERIES, 0)
        seconds = 0.0
        whole = False
        for session in row["sessions"]:
            slack = timedelta(seconds=max(
                MIN_CLIP_SLACK_SECONDS, (session.timeline or {}).get("bucket") or 0,
            ))
            clipped, is_whole = _clip(
                session, row["first_seen"] - slack, row["last_seen"] + slack, buckets,
            )
            for kind in REPORT_SERIES:
                pilot_totals[kind] += clipped[kind]
            # Time logged while actually in fleet (no slack), or the whole
            # session when it couldn't be clipped.
            seconds += session.duration_seconds if is_whole else _overlap_seconds(
                session.session_started, session.session_ended, row["first_seen"], row["last_seen"],
            )
            whole = whole or is_whole
        for kind in REPORT_SERIES:
            totals[kind] += pilot_totals[kind]
        pilots.append(PilotReport(
            character=row["character"], hulls=row["hulls"], sessions=row["sessions"],
            totals=pilot_totals, seconds=seconds, whole_session=whole,
            isk_per_hour=_session_isk_per_hour(row["sessions"]),
        ))
    for pilot in pilots:
        pilot.share = pilot.totals["damage_out"] * 100 / totals["damage_out"] if totals["damage_out"] else 0.0
    pilots.sort(key=lambda pilot: (-pilot.totals["damage_out"], pilot.character.character_name))

    rows = cover.rows
    span_start = min((row["first_seen"] for row in rows), default=fleet.started_at)
    span_end = max((row["last_seen"] for row in rows), default=end)
    return BattleReport(
        pilots=pilots,
        totals=totals,
        span_seconds=max((span_end - span_start).total_seconds(), 0.0),
        on_auth=cover.on_auth,
        with_log=cover.with_log,
        not_on_auth=cover.not_on_auth,
        chart=_fleet_chart(buckets, min(fleet.started_at, span_start), max(end, span_end)),
    )


def _get(obj, name):
    if isinstance(obj, dict):
        return obj.get(name)
    return getattr(obj, name, None)


# ---------------------------------------------------------------------------
# Fleet history: one summary per fleet, and totals by corporation or alliance
# ---------------------------------------------------------------------------

HISTORY_GROUP_CAP = 200  # most fleets summed for the corporation / alliance table
HISTORY_GROUPS = ("corporation", "alliance")


def _summary_key(fleet_pk: int) -> str:
    from .leaderboard import cache_version

    return f"pilotstats:fleet-summary:{cache_version()}:{fleet_pk}"


def _build_summary(fleet: TrackedFleet) -> dict:
    from .leaderboard import character_buckets

    cover = coverage(fleet)
    report = battle_report(fleet, cover)
    buckets = character_buckets([pilot.character.pk for pilot in report.pilots])
    pilots = []
    for pilot in report.pilots:
        main = buckets.get(pilot.character.pk, (None, None, None, None))[2]
        pilots.append({
            "character_pk": pilot.character.pk,
            "name": pilot.character.character_name,
            "corporation_id": getattr(main, "corporation_id", None) or None,
            "corporation_name": getattr(main, "corporation_name", "") or "",
            "alliance_id": getattr(main, "alliance_id", None) or None,
            "alliance_name": getattr(main, "alliance_name", "") or "",
            **{kind: pilot.totals[kind] for kind in REPORT_SERIES},
        })
    end = _fleet_end(fleet)
    return {
        "id": fleet.pk,
        "duration_seconds": max((end - fleet.started_at).total_seconds(), 0.0),
        "pilots_seen": len(cover.rows),
        "on_auth": cover.on_auth,
        "with_log": cover.with_log,
        "totals": dict(report.totals),
        "dps": report.dps,
        "pilots": pilots,
    }


def summary(fleet: TrackedFleet) -> dict:
    """The fleet's battle report as plain numbers, for the fleet list.

    ``{id, duration_seconds, pilots_seen, on_auth, with_log, totals, dps,
    pilots}``; ``totals`` and each pilot carry the battle report's series
    (damage_out, damage_in, remote_rep_in, remote_rep_out) and each pilot
    their main's corporation and alliance. An ended fleet's summary is
    cached like the leaderboard: uploads and changes to who owns which
    character clear it, so a log uploaded after the fleet still shows.
    An open fleet is always worked out fresh.
    """
    from .app_settings import LEADERBOARD_CACHE_SECONDS

    if fleet.is_open or LEADERBOARD_CACHE_SECONDS <= 0:
        return _build_summary(fleet)

    # Django
    from django.core.cache import cache

    key = _summary_key(fleet.pk)
    result = cache.get(key)
    if result is None:
        result = _build_summary(fleet)
        cache.set(key, result, timeout=LEADERBOARD_CACHE_SECONDS)
    return result


def history_totals(summaries: list) -> dict:
    """Totals over several fleet summaries: fleet count, series sums and pilot logs counted."""
    totals = {"fleets": len(summaries), "with_log": 0, **dict.fromkeys(REPORT_SERIES, 0)}
    for item in summaries:
        totals["with_log"] += item["with_log"]
        for kind in REPORT_SERIES:
            totals[kind] += item["totals"][kind]
    return totals


def history_groups(summaries: list, by: str = "corporation") -> list:
    """In-fleet damage and reps per corporation or alliance (of each pilot's main), most damage first.

    ``[{key, label, known, fleets, pilots, damage_out, damage_in,
    remote_rep_out, remote_rep_in, share}]``. Pilots with no main (or, by
    alliance, a main in no alliance) go into one group with ``known`` False.
    """
    groups: dict = {}
    total_damage = 0
    for item in summaries:
        for pilot in item["pilots"]:
            key = pilot[f"{by}_id"]
            group = groups.get(key)
            if group is None:
                group = groups[key] = {
                    "key": key,
                    "label": pilot[f"{by}_name"] if key else "",
                    "known": key is not None,
                    "_fleets": set(),
                    "_pilots": set(),
                    **dict.fromkeys(REPORT_SERIES, 0),
                }
            group["_fleets"].add(item["id"])
            group["_pilots"].add(pilot["character_pk"])
            for kind in REPORT_SERIES:
                group[kind] += pilot[kind]
            total_damage += pilot["damage_out"]
    result = []
    for group in groups.values():
        group["fleets"] = len(group.pop("_fleets"))
        group["pilots"] = len(group.pop("_pilots"))
        group["share"] = group["damage_out"] * 100 / total_damage if total_damage else 0.0
        result.append(group)
    result.sort(key=lambda group: (not group["known"], -group["damage_out"], group["label"]))
    return result
