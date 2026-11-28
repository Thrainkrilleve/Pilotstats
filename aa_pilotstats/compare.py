"""
Session comparison: two to four sessions side by side.

``session_ids`` reads the ids from a request; ``table`` builds the rows the
compare page shows (one value per session, with the best ones marked);
``chart`` builds the overlaid outgoing-DPS lines, on minutes since each
session started.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from django.utils.translation import gettext_lazy as _

from .parsing import QUALITY_ORDER

MIN_SESSIONS = 2
MAX_SESSIONS = 4


def session_ids(query) -> list:
    """Distinct positive ids, in the order given, from ``?ids=1,2`` or ``?ids=1&ids=2``."""
    ids = []
    for value in query.getlist("ids"):
        for part in str(value).split(","):
            part = part.strip()
            if part.isdigit() and int(part) > 0 and int(part) not in ids:
                ids.append(int(part))
    return ids


def hit_rate(session) -> Optional[float]:
    """Hits as a percentage of shots fired, or None when nothing was fired."""
    if not session.shots_out:
        return None
    misses = dict(session.quality_out or []).get("Misses", 0)
    return (session.shots_out - misses) * 100 / session.shots_out


def top_weapon(session) -> str:
    return session.weapons_out[0]["weapon"] if session.weapons_out else ""


@dataclass
class Row:
    label: str
    kind: str  # text, number, rate, percent, isk
    values: list
    best: set = field(default_factory=set)
    hint: str = ""
    group: str = ""


def _mark_best(row: Row) -> Row:
    """Mark the highest value(s), when at least two sessions have one above zero."""
    present = [value for value in row.values if value is not None]
    if len(present) >= 2 and max(present) > 0:
        top = max(present)
        row.best = {index for index, value in enumerate(row.values) if value == top}
    return row


def table(sessions: list) -> list:
    """The compare page's rows, one value per session in ``sessions``' order."""

    def values(getter):
        return [getter(session) for session in sessions]

    rows = [
        Row(_("Pilot"), "text", values(lambda s: s.character.character_name)),
        Row(_("Started (EVE time)"), "text", values(
            lambda s: s.session_started.strftime("%Y-%m-%d %H:%M") if s.session_started else "",
        )),
        Row(_("Activity"), "text", values(lambda s: s.get_activity_display() or "")),
        Row(_("Duration"), "text", values(lambda s: s.duration_display if s.session_started else "")),
        _mark_best(Row(_("Damage dealt"), "number", values(lambda s: s.damage_out), group="out")),
        _mark_best(Row(_("DPS"), "rate", values(lambda s: s.dps_out if s.duration_seconds else None),
                       hint=_("Damage dealt divided by the session length"), group="out")),
        _mark_best(Row(_("Hit rate"), "percent", values(hit_rate),
                       hint=_("Shots that hit, of all shots fired"), group="out")),
        Row(_("Damage received"), "number", values(lambda s: s.damage_in), group="in"),
        Row(_("Reps received"), "number", values(lambda s: s.reps_received_total), group="rep"),
        _mark_best(Row(_("Reps given"), "number", values(lambda s: s.reps_given_total), group="rep")),
        _mark_best(Row(_("ISK per hour"), "isk", values(lambda s: s.isk_per_hour),
                       hint=_("Needs a connected wallet and a session of 10 minutes or more"),
                       group="isk")),
    ]
    if any(session.weapons_out for session in sessions):
        rows.append(Row(_("Top weapon"), "text", values(top_weapon)))
    for quality in QUALITY_ORDER:
        shares = [
            dict(session.quality_out or []).get(quality, 0) * 100 / session.shots_out
            if session.shots_out else None
            for session in sessions
        ]
        if any(shares):
            rows.append(Row(quality, "percent", shares, group="quality"))
    return rows


def chart(sessions: list) -> list:
    """Outgoing DPS per bucket, one line per session that has a timeline.

    ``[{"label", "series", "bucket", "dps": [...]}]``. ``series`` is the
    session's column (1-based), which picks its color. The page plots each
    point at ``index * bucket / 60`` minutes after that session's first event.
    """
    lines = []
    for column, session in enumerate(sessions, start=1):
        timeline = session.timeline or {}
        bucket = timeline.get("bucket")
        damage = timeline.get("damage_out") or []
        if not bucket or not any(damage):
            continue
        started = session.session_started.strftime("%b %d %H:%M") if session.session_started else ""
        lines.append({
            "label": f"{session.character.character_name} · {started}",
            "series": column,
            "bucket": bucket,
            "dps": [round(value / bucket, 1) for value in damage],
        })
    return lines
