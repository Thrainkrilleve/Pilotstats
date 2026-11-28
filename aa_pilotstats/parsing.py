"""
Parser for EVE Online Gamelog combat lines.

Ported from the standalone `eve-damage-tracker` prototype (validated there
against 6,520/6,520 and 2,960/2,960 real combat lines from an actual pilot's
logs), with one addition: `remote_rep_out`, mirroring `remote_rep_in` with
"to" instead of "by" so a logi pilot's own log credits reps *given*. That
regex is UNVERIFIED — we only had DPS-pilot log samples to test against, no
real logi-pilot log showing the outgoing-rep line shape. It's an isolated
pattern, so fixing it later (once someone uploads a real logi log) is a
one-line change; results derived from it are flagged as estimated wherever
they're surfaced.

Gamelog files are plain UTF-8 text. Each line is either a header line, or:

    [ YYYY.MM.DD HH:MM:SS ] (channel) message

For (combat) lines, the message is wrapped in EVE's rich-text markup
(<color=...>, <b>, <font size=10>), e.g.:

    <color=0xff00ffff><b>1022</b> <color=0x77ffffff><font size=10>to</font>
    <b><color=0xffffffff>Bewildering Lathe</b><font size=10><color=0x77ffffff>
    - Mega Pulse Laser II - Hits

Stripping the known markup tags (but NOT other angle-bracket text, since EVE
also writes alliance tickers as literal "<TICKER>" with no closing tag, e.g.
"Tyler Lynch [C5-F]<FRT>") collapses that down to:

    1022 to Bewildering Lathe - Mega Pulse Laser II - Hits

which is what the regexes below match against.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Iterable, Optional

_MARKUP_RE = re.compile(r"</?(?:color(?:=0x[0-9a-fA-F]+)?|b|font(?:\s+size=\d+)?)>", re.IGNORECASE)
_WS_RE = re.compile(r"\s+")

_LINE_RE = re.compile(
    r"^\[\s*(?P<ts>\d{4}\.\d{2}\.\d{2} \d{2}:\d{2}:\d{2})\s*\]\s*\((?P<channel>[^)]*)\)\s*(?P<msg>.*)$"
)

_QUALITIES = "Hits|Grazes|Wrecks|Penetrates|Glances Off|Smashes|Misses"

_DAMAGE_OUT_RE = re.compile(
    rf"^(?P<amount>\d+)\s+to\s+(?P<target>.+?)\s+-\s+(?P<weapon>.+?)\s+-\s+(?P<quality>{_QUALITIES})$"
)
# NPC lines are "<amt> from <attacker> - <quality>". Player lines add the
# weapon: "<amt> from <pilot>[TICKER](Ship) - <weapon> - <quality>". The
# optional weapon group keeps the weapon out of the attacker name, so one
# player doesn't split into a row per weapon in Top Attackers.
_DAMAGE_IN_RE = re.compile(
    rf"^(?P<amount>\d+)\s+from\s+(?P<attacker>.+?)(?:\s+-\s+(?P<weapon>.+?))?\s+-\s+(?P<quality>{_QUALITIES})$"
)
_MISS_OUT_RE = re.compile(
    r"^Your (?:group of )?(?P<weapon>.+?) misses (?P<target>.+?) completely(?:\s+-\s+.+)?$"
)
_MISS_IN_RE = re.compile(r"^(?P<attacker>.+?) misses you completely$")
_JAMMED_RE = re.compile(r"^You're jammed by (?P<attacker>.+?)\s+-\s+.+$")
_REMOTE_REP_KINDS = "armor repaired|shield boosted|capacitor transmitted"
# The healer / recipient part is "Pilot [TICKER]<ALLY> - Ship "Name"", so it
# contains a spaced " - " itself; the module is the last " - " segment. Module
# names can still contain unspaced hyphens (faction / deadspace "A-Type",
# "X-Type"), so the module excludes only the spaced separator, not "-".
_LAST_SEGMENT = r"(?:(?!\s-\s).)+"
_REMOTE_REP_IN_RE = re.compile(
    rf"^(?P<amount>\d+)\s+remote (?P<kind>{_REMOTE_REP_KINDS})\s+by\s+(?P<healer>.+)\s+-\s+(?P<module>{_LAST_SEGMENT})$"
)
# Unverified — see module docstring.
_REMOTE_REP_OUT_RE = re.compile(
    rf"^(?P<amount>\d+)\s+remote (?P<kind>{_REMOTE_REP_KINDS})\s+to\s+(?P<recipient>.+)\s+-\s+(?P<module>{_LAST_SEGMENT})$"
)
_ENERGY_NEUT_RE = re.compile(r"^(?P<amount>\d+)\s*GJ\s+energy neutralized\s+(?P<target>.+?)\s+-\s+.+$")

QUALITY_ORDER = ["Wrecks", "Hits", "Penetrates", "Smashes", "Grazes", "Glances Off", "Misses"]
FEED_KINDS = {"damage_out", "damage_in", "remote_rep_in", "remote_rep_out", "miss_out", "miss_in", "jammed"}
FEED_LIMIT = 60

# Session timeline (the damage-over-time chart): totals per time bucket for
# these event kinds. Buckets start at one minute and grow for long sessions
# so a timeline never has more than TIMELINE_MAX_POINTS points.
TIMELINE_SERIES = ("damage_out", "damage_in", "remote_rep_in", "remote_rep_out")
TIMELINE_BUCKETS = (60, 120, 300, 600, 900, 1800, 3600)
TIMELINE_MAX_POINTS = 360

# Per-weapon breakdown of outgoing fire: the busiest weapons by damage, the
# rest folded into one "Other" row so the rows still add up to the totals.
WEAPONS_LIMIT = 12
WEAPONS_OTHER = "Other"

# Bumped whenever summarize() starts storing something new. A session stored
# by an older version is re-read when its pilot uploads the same file again
# (version 1: everything before the weapon breakdown).
PARSE_VERSION = 2


@dataclass
class CombatEvent:
    timestamp: datetime
    kind: str  # damage_out, damage_in, miss_out, miss_in, remote_rep_in, remote_rep_out, jammed, energy_neutralized, other
    amount: int = 0
    other_party: str = ""  # target/attacker/healer/recipient depending on kind
    weapon: str = ""
    quality: str = ""
    raw: str = ""


@dataclass
class ParseStats:
    combat_lines: int = 0
    matched: int = 0
    unmatched_samples: list = None

    def __post_init__(self):
        if self.unmatched_samples is None:
            self.unmatched_samples = []


def strip_markup(text: str) -> str:
    return _WS_RE.sub(" ", _MARKUP_RE.sub("", text)).strip()


def parse_line(line: str) -> Optional[tuple]:
    m = _LINE_RE.match(line.strip())
    if not m:
        return None
    ts = datetime.strptime(m.group("ts"), "%Y.%m.%d %H:%M:%S")
    return ts, m.group("channel"), m.group("msg")


def parse_combat_message(ts: datetime, msg: str, stats: Optional[ParseStats] = None) -> Optional[CombatEvent]:
    clean = strip_markup(msg)

    m = _DAMAGE_OUT_RE.match(clean)
    if m:
        return CombatEvent(ts, "damage_out", int(m.group("amount")), m.group("target"),
                            m.group("weapon"), m.group("quality"), clean)

    m = _DAMAGE_IN_RE.match(clean)
    if m:
        return CombatEvent(ts, "damage_in", int(m.group("amount")), m.group("attacker"),
                            m.group("weapon") or "", m.group("quality"), clean)

    m = _MISS_OUT_RE.match(clean)
    if m:
        return CombatEvent(ts, "miss_out", 0, m.group("target"), m.group("weapon"), "Misses", clean)

    m = _MISS_IN_RE.match(clean)
    if m:
        return CombatEvent(ts, "miss_in", 0, m.group("attacker"), "", "Misses", clean)

    m = _REMOTE_REP_IN_RE.match(clean)
    if m:
        return CombatEvent(ts, "remote_rep_in", int(m.group("amount")), m.group("healer"),
                            m.group("module").strip(), m.group("kind"), clean)

    m = _REMOTE_REP_OUT_RE.match(clean)
    if m:
        return CombatEvent(ts, "remote_rep_out", int(m.group("amount")), m.group("recipient"),
                            m.group("module").strip(), m.group("kind"), clean)

    m = _JAMMED_RE.match(clean)
    if m:
        return CombatEvent(ts, "jammed", 0, m.group("attacker"), "", "", clean)

    m = _ENERGY_NEUT_RE.match(clean)
    if m:
        return CombatEvent(ts, "energy_neutralized", int(m.group("amount")), m.group("target"), "", "", clean)

    if stats is not None:
        stats.unmatched_samples.append(clean)
    return CombatEvent(ts, "other", 0, "", "", "", clean)


def iter_events_from_lines(lines: Iterable[str], stats: Optional[ParseStats] = None):
    for line in lines:
        parsed = parse_line(line)
        if not parsed:
            continue
        ts, channel, msg = parsed
        if channel != "combat":
            continue
        if stats is not None:
            stats.combat_lines += 1
        event = parse_combat_message(ts, msg, stats)
        if event and stats is not None and event.kind != "other":
            stats.matched += 1
        if event:
            yield event


def read_header_from_lines(lines: Iterable[str]) -> dict:
    """Read the 'Listener: <name>' / 'Session Started: ...' header of a gamelog file."""
    info: dict = {}
    for i, line in enumerate(lines):
        if i >= 6:
            break
        line = line.strip()
        if line.startswith("Listener:"):
            info["character"] = line.split(":", 1)[1].strip()
        elif line.startswith("Session Started:"):
            info["session_started"] = line.split(":", 1)[1].strip()
    return info


def parse_header_timestamp(value: Optional[str]) -> Optional[datetime]:
    """Parse a header 'Session Started:' value (EVE time, UTC). None when unreadable."""
    if not value:
        return None
    try:
        return datetime.strptime(value.strip(), "%Y.%m.%d %H:%M:%S")
    except ValueError:
        return None


def summarize(events: Iterable[CombatEvent]) -> dict:
    """Reduce a stream of CombatEvents to a plain, JSON/model-field-ready dict.

    Mirrors the standalone tool's `Summary` class, minus the rolling-DPS
    window (only meaningful while watching a log grow live). The event feed
    IS carried over — capped to the most recent FEED_LIMIT events — since
    it's part of the same visual design and costs little to keep.
    """
    damage_out = damage_in = 0
    hits_out = misses_out = hits_in = misses_in = 0
    quality_out: dict = {}
    quality_in: dict = {}
    damage_by_target: dict = {}
    damage_by_attacker: dict = {}
    reps_received_total = reps_given_total = 0
    reps_by_healer: dict = {}
    reps_by_recipient: dict = {}
    first_ts = last_ts = None
    feed: list = []
    per_minute: list = []  # (timestamp, kind, amount) for the timeline
    weapons: dict = {}

    for e in events:
        if first_ts is None or e.timestamp < first_ts:
            first_ts = e.timestamp
        if last_ts is None or e.timestamp > last_ts:
            last_ts = e.timestamp
        if e.kind in TIMELINE_SERIES and e.amount:
            per_minute.append((e.timestamp, e.kind, e.amount))

        if e.kind in FEED_KINDS:
            feed.append({
                "date": e.timestamp.strftime("%Y-%m-%d"),
                "ts": e.timestamp.strftime("%H:%M:%S"),
                "kind": e.kind,
                "amount": e.amount,
                "party": e.other_party,
                "quality": e.quality,
            })

        if e.kind in ("damage_out", "miss_out"):
            _add_weapon(weapons, e)

        if e.kind == "damage_out":
            damage_out += e.amount
            hits_out += 1
            quality_out[e.quality] = quality_out.get(e.quality, 0) + 1
            damage_by_target[e.other_party] = damage_by_target.get(e.other_party, 0) + e.amount
        elif e.kind == "damage_in":
            damage_in += e.amount
            hits_in += 1
            quality_in[e.quality] = quality_in.get(e.quality, 0) + 1
            damage_by_attacker[e.other_party] = damage_by_attacker.get(e.other_party, 0) + e.amount
        elif e.kind == "miss_out":
            misses_out += 1
            quality_out["Misses"] = quality_out.get("Misses", 0) + 1
        elif e.kind == "miss_in":
            misses_in += 1
            quality_in["Misses"] = quality_in.get("Misses", 0) + 1
        elif e.kind == "remote_rep_in":
            reps_received_total += e.amount
            reps_by_healer[e.other_party] = reps_by_healer.get(e.other_party, 0) + e.amount
        elif e.kind == "remote_rep_out":
            reps_given_total += e.amount
            reps_by_recipient[e.other_party] = reps_by_recipient.get(e.other_party, 0) + e.amount

    def top(d: dict, n: int = 8) -> list:
        return [[k, v] for k, v in sorted(d.items(), key=lambda kv: kv[1], reverse=True)[:n]]

    return {
        "session_started": first_ts,
        "session_ended": last_ts,
        "damage_out": damage_out,
        "damage_in": damage_in,
        "shots_out": hits_out + misses_out,
        "shots_in": hits_in + misses_in,
        "quality_out": [[q, quality_out[q]] for q in QUALITY_ORDER if quality_out.get(q)],
        "quality_in": [[q, quality_in[q]] for q in QUALITY_ORDER if quality_in.get(q)],
        "top_targets": top(damage_by_target),
        "top_attackers": top(damage_by_attacker),
        "reps_received_total": reps_received_total,
        "reps_given_total": reps_given_total,
        "feed": feed[-FEED_LIMIT:][::-1],
        "reps_by_healer": top(reps_by_healer),
        "reps_by_recipient": top(reps_by_recipient),
        "timeline": build_timeline(per_minute, first_ts, last_ts),
        "weapons_out": weapon_rows(weapons),
    }


def _new_weapon_row() -> dict:
    return {"damage": 0, "hits": 0, "misses": 0, "max_hit": 0, "quality": {}}


def _add_weapon(weapons: dict, event: CombatEvent) -> None:
    row = weapons.setdefault(event.weapon or WEAPONS_OTHER, _new_weapon_row())
    if event.kind == "damage_out":
        row["damage"] += event.amount
        row["hits"] += 1
        row["max_hit"] = max(row["max_hit"], event.amount)
    else:
        row["misses"] += 1
    quality = event.quality or "Misses"
    row["quality"][quality] = row["quality"].get(quality, 0) + 1


def _merge_weapon_rows(rows) -> dict:
    merged = _new_weapon_row()
    for row in rows:
        for key in ("damage", "hits", "misses"):
            merged[key] += row[key]
        merged["max_hit"] = max(merged["max_hit"], row["max_hit"])
        for quality, count in row["quality"].items():
            merged["quality"][quality] = merged["quality"].get(quality, 0) + count
    return merged


def weapon_rows(weapons: dict, limit: int = WEAPONS_LIMIT) -> list:
    """Per-weapon rows, most damage first, JSON-ready.

    ``[{"weapon", "damage", "hits", "misses", "max_hit", "quality": [[q, n], ...]}]``

    At most ``limit`` rows: past that, the smallest weapons are merged into
    one "Other" row, which also holds lines with no weapon name. "Other" is
    always last.
    """
    named = sorted(
        ((name, row) for name, row in weapons.items() if name != WEAPONS_OTHER),
        key=lambda item: (-item[1]["damage"], -(item[1]["hits"] + item[1]["misses"]), item[0]),
    )
    rest = [weapons[WEAPONS_OTHER]] if WEAPONS_OTHER in weapons else []
    if len(named) + (1 if rest else 0) > limit:
        rest = [row for _, row in named[limit - 1:]] + rest
        named = named[: limit - 1]
    ranked = named + ([(WEAPONS_OTHER, _merge_weapon_rows(rest))] if rest else [])
    return [
        {
            "weapon": name,
            "damage": row["damage"],
            "hits": row["hits"],
            "misses": row["misses"],
            "max_hit": row["max_hit"],
            "quality": [[q, row["quality"][q]] for q in QUALITY_ORDER if row["quality"].get(q)],
        }
        for name, row in ranked
    ]


def build_timeline(samples, first_ts, last_ts) -> dict:
    """Bucket ``(timestamp, kind, amount)`` samples into a chart-ready dict.

    ``{"start": "2026-11-27T20:15:00Z", "bucket": 60,
       "damage_out": [...], "damage_in": [...], "remote_rep_in": [...], "remote_rep_out": [...]}``

    ``start`` is the first event's minute in EVE time (UTC). Each list holds the
    total for one bucket of ``bucket`` seconds, so rate = value / bucket. An
    empty dict means there was nothing to chart.
    """
    if not samples or first_ts is None or last_ts is None:
        return {}
    start = first_ts.replace(second=0, microsecond=0)
    span = (last_ts - start).total_seconds()
    bucket = next(
        (size for size in TIMELINE_BUCKETS if span // size + 1 <= TIMELINE_MAX_POINTS),
        TIMELINE_BUCKETS[-1],
    )
    points = min(int(span // bucket) + 1, TIMELINE_MAX_POINTS)
    series = {kind: [0] * points for kind in TIMELINE_SERIES}
    for timestamp, kind, amount in samples:
        index = min(int((timestamp - start).total_seconds() // bucket), points - 1)
        series[kind][index] += amount
    return {"start": start.strftime("%Y-%m-%dT%H:%M:%SZ"), "bucket": bucket, **series}
