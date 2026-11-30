"""
Routes for AA Desktop.

Only imported when aa-desktop-bridge is in INSTALLED_APPS (see auth_hooks.py).
The bridge mounts the router at ``/api/desktop/v1/modules/pilotstats/``.
Sessions and cookies are not accepted.

Scopes
------
``desktop.pilotstats.read``
    Leaderboard, dashboard, my stats, a session, compare, events, fleets,
    and the signed-in pilot's own privacy and wallet settings. Same visibility
    as the website: any active member, except My Uploads, which stays behind
    ``pilotstats.basic_access``.
``desktop.pilotstats.upload``
    Upload a combat log, list the pilot's own character names, and delete
    one of their own uploads. Also needs ``pilotstats.basic_access``.

The bridge requires every route to carry the module's ``required_permissions``.
That floor is ``pilotstats.basic_access``, so a read route with no extra
permission is refused and the whole module (including upload) would not
mount. When this installed bridge still has that rule, read routes require
``pilotstats.basic_access`` too. When the bridge allows a route to require
fewer permissions than the floor, those read routes open to any active user
with the read scope, matching the website. ``READS_FOR_SIGNED_IN_MEMBERS``
says which of those is in effect.

ESI consent (wallet connect, fleet-boss ``esi-fleets``) stays a browser hop
to the existing website views. The JSON only reports whether a token is on
file and the path to open. Nothing here accepts a session cookie.
"""

# Standard Library
from datetime import date, datetime
from datetime import timezone as dt_timezone
from decimal import Decimal

# Django
from django.http import HttpResponse
from django.urls import reverse
from django.utils.functional import Promise

# Third Party
from aa_desktop_bridge.auth import DesktopBearer
from aa_desktop_bridge.modules import DesktopModule, ModuleRefused, check_module
from ninja import Router, Schema
from ninja.errors import HttpError

from . import __title__, __version__, compare, fleets, typenames
from .app_settings import FLEET_SCOPE, MINING_SCOPE, WALLET_SCOPE
from .leaderboard import SORT_FIELDS, SUM_FIELDS, cached_leaderboard_rows, group_rows, normalize_sort_key
from .models import CombatLogUpload, Payout, TrackedFleet
from .parsing import PARSE_VERSION
from .views import (
    _can_delete,
    _can_stop_fleet,
    _characters_with_scope,
    _my_uploads_context,
    _privacy_initial,
    _recent_feed_rows,
    _recent_killmails,
    _session_links,
    dashboard_summary,
    fleet_history_context,
    mining_board_context,
    my_mining_context,
    my_stats_context,
    own_character_names,
    save_privacy,
    upload_json,
)

SCOPE_UPLOAD = "desktop.pilotstats.upload"
SCOPE_READ = "desktop.pilotstats.read"
SCOPE_UPLOAD_DESCRIPTION = "Upload your own characters' EVE combat logs to Pilot Stats."
SCOPE_READ_DESCRIPTION = "Read Pilot Stats the same way you can on the website."
PERMISSIONS = ("pilotstats.basic_access",)

_RANGES = ("7d", "30d", "all")
_GROUPS = ("", "corporation", "alliance")


def _signed_in_reads_allowed() -> bool:
    """True when a route may omit the module permission and still be mounted."""
    probe = Router()

    @probe.get("ping", auth=DesktopBearer(["desktop.probe.read"], permissions=()))
    def ping(request):
        return {}

    try:
        check_module(DesktopModule(
            id="probe",
            name="Probe",
            version="1",
            scopes={"desktop.probe.read": "Probe whether a route may skip the module permission."},
            required_permissions=PERMISSIONS,
            router=probe,
        ))
    except ModuleRefused:
        return False
    except Exception:
        return False
    return True


# See the module docstring. Read this before building bearers.
READS_FOR_SIGNED_IN_MEMBERS = _signed_in_reads_allowed()
_READ_PERMISSIONS = () if READS_FOR_SIGNED_IN_MEMBERS else PERMISSIONS

_read = DesktopBearer([SCOPE_READ], permissions=_READ_PERMISSIONS)
_read_upload_perm = DesktopBearer([SCOPE_READ], permissions=PERMISSIONS)
_upload = DesktopBearer([SCOPE_UPLOAD], permissions=PERMISSIONS)

router = Router()


def _no_store(response):
    response["Cache-Control"] = "no-store"
    return response


def _plain(value):
    """JSON-safe copy. Money stays a decimal string so ISK is not rounded."""
    if isinstance(value, Promise):
        return str(value)
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=dt_timezone.utc)
        return value.astimezone(dt_timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    if isinstance(value, set):
        return [_plain(item) for item in value]
    return value


def _character_brief(character):
    if character is None:
        return None
    return {
        "character_id": character.character_id,
        "name": character.character_name,
        "corporation_id": character.corporation_id,
        "corporation_name": character.corporation_name or "",
        "alliance_id": character.alliance_id or None,
        "alliance_name": character.alliance_name or "",
    }


def _when(value):
    return _plain(value) if value else None


def _pilot_row(row, user) -> dict:
    data = {
        "yours": row.get("user_id") == getattr(user, "id", None),
        "label": row.get("label") or "",
        "character": _character_brief(row.get("main")),
        "upload_count": row.get("upload_count") or 0,
        "by_character": [
            {"name": name, **_plain(stats)}
            for name, stats in (row.get("by_character") or [])
        ],
    }
    for field in SORT_FIELDS:
        if field in row:
            data[field] = _plain(row[field])
    if "wallet_connected" in row:
        data["wallet_connected"] = bool(row["wallet_connected"])
    if row.get("payout_by_type"):
        labels = dict(Payout.EntryType.choices)
        data["payout_by_type"] = [
            {"type": key, "label": str(labels.get(key, key)), "amount": _plain(amount)}
            for key, amount in row["payout_by_type"].items()
        ]
    return data


def _group_row(group, user) -> dict:
    data = {
        "key": group.get("key"),
        "label": group.get("label") or "",
        "known": bool(group.get("known")),
        "alliance": group.get("alliance") or "",
        "pilot_count": group.get("pilot_count") or 0,
        "wallet_connected": bool(group.get("wallet_connected")),
        "pilots": [_pilot_row(pilot, user) for pilot in group.get("pilots") or []],
    }
    for field in SORT_FIELDS:
        if field in group:
            data[field] = _plain(group[field])
    if "upload_count" in group:
        data["upload_count"] = group["upload_count"]
    return data


def _session_brief(session) -> dict:
    """A session as a list row. No file hash, no feed, no chart."""
    if session is None:
        return None
    return {
        "id": session.pk,
        "character": _character_brief(session.character),
        "source_filename": session.source_filename,
        "uploaded_at": _when(session.uploaded_at),
        "started": _when(session.session_started),
        "ended": _when(session.session_ended),
        "duration": session.duration_display if session.session_started and session.session_ended else "",
        "duration_seconds": session.duration_seconds,
        "activity": session.activity or "",
        "activity_label": session.get_activity_display() or "",
        "damage_out": session.damage_out,
        "damage_in": session.damage_in,
        "reps_given": session.reps_given_total,
        "reps_received": session.reps_received_total,
        "dps_out": session.dps_out if session.duration_seconds else None,
        "isk_per_hour": _plain(session.isk_per_hour),
        "needs_reread": session.needs_reread,
    }


def _killmail(participant, names) -> dict:
    killmail = participant.killmail
    ship_id = killmail.victim_ship_type_id
    return {
        "killmail_id": killmail.killmail_id,
        "time": _when(killmail.killmail_time),
        "character": _character_brief(participant.character),
        "is_victim": participant.is_victim,
        "final_blow": participant.final_blow,
        "damage": participant.damage,
        "victim_ship_type_id": ship_id,
        "victim_ship": typenames.label(ship_id, names) if ship_id else "",
        "total_value": _plain(killmail.total_value),
        "zkill_url": killmail.zkill_url,
    }


def _session_detail(session, user) -> dict:
    linked = _session_links(session)
    names = linked.get("names") or {}
    labels = {key: str(label) for key, label in (linked.get("payout_labels") or {}).items()}
    detail = _session_brief(session)
    detail.update({
        "can_delete": _can_delete(user, session),
        "shots_out": session.shots_out,
        "shots_in": session.shots_in,
        "hit_rate": compare.hit_rate(session),
        "combat_lines": session.combat_lines,
        "matched_lines": session.matched_lines,
        "parse_version": session.parse_version,
        "top_targets": _plain(session.top_targets),
        "top_attackers": _plain(session.top_attackers),
        "quality_out": _plain(session.quality_out),
        "quality_in": _plain(session.quality_in),
        "reps_by_healer": _plain(session.reps_by_healer),
        "reps_by_recipient": _plain(session.reps_by_recipient),
        "feed": _plain(session.feed),
        "timeline": _plain(session.timeline),
        "weapons": _plain(session.weapon_table),
        "links": {
            "payout_total": _plain(linked.get("payout_total")),
            "payout_count": linked.get("payout_count"),
            "payouts_by_type": [
                {"type": key, "label": labels.get(key, str(key)), "amount": _plain(amount)}
                for key, amount in linked.get("payouts_by_type") or []
            ],
            "rat_total": linked.get("rat_total"),
            "rats": [
                {"type_id": type_id, "name": typenames.label(type_id, names), "count": count}
                for type_id, count in linked.get("rats") or []
            ],
            "kills": [_killmail(row, names) for row in linked.get("kills") or []],
            "losses": [_killmail(row, names) for row in linked.get("losses") or []],
            "hull_type_id": linked.get("hull"),
            "hull": typenames.label(linked.get("hull"), names) if linked.get("hull") else "",
            "window_minutes": linked.get("window_minutes"),
            "tail_minutes": linked.get("tail_minutes"),
        } if linked else None,
    })
    return detail


def _record_session(session) -> dict:
    if session is None:
        return None
    return {
        "id": session.pk,
        "character": session.character.character_name,
        "started": _when(session.session_started),
        "damage_out": session.damage_out,
        "dps_out": session.dps_out if session.duration_seconds else None,
        "isk_per_hour": _plain(session.isk_per_hour),
    }


def _week(row) -> dict:
    return {
        "week": _plain(row["week"]),
        "sessions": row["sessions"],
        "seconds": row["seconds"],
        "hours": row["hours"],
        "damage_out": row["damage_out"],
        "reps_given": row["reps_given"],
        "dps": _plain(row["dps"]),
        "isk_per_hour": _plain(row["isk_per_hour"]),
        "payouts": _plain(row["payouts"]),
        "rats": row["rats"],
    }


def _day_total(item) -> dict:
    if not item:
        return None
    return {"day": _plain(item["day"]), "total": _plain(item["total"])}


def _consent(user) -> dict:
    """Status and browser-hop paths for ESI. The paths need a website login."""
    privacy = _privacy_initial(user)
    return {
        "privacy": privacy,
        "wallet": {
            "scope": WALLET_SCOPE,
            "opted_out": privacy["wallet_opt_out"],
            "characters": _characters_with_scope(user, WALLET_SCOPE),
            "connect_path": reverse("pilotstats:connect_wallet"),
        },
        "fleet": {
            "scope": FLEET_SCOPE,
            "characters": _characters_with_scope(user, FLEET_SCOPE),
            "track_path": reverse("pilotstats:track_fleet"),
        },
    }


def _fleet_brief(fleet, user) -> dict:
    return {
        "id": fleet.pk,
        "boss": _character_brief(fleet.boss),
        "started_at": _when(fleet.started_at),
        "ended_at": _when(fleet.ended_at),
        "last_polled_at": _when(fleet.last_polled_at),
        "is_open": fleet.is_open,
        "end_reason": fleet.end_reason,
        "pilots": getattr(fleet, "pilots", None),
        "can_stop": fleet.is_open and _can_stop_fleet(user, fleet),
        "started_by_you": fleet.started_by_id == user.id,
    }


def _apply_privacy(user, *, hide_from_live_feed=None, wallet_opt_out=None) -> dict:
    current = _privacy_initial(user)
    hide = current["hide_from_live_feed"] if hide_from_live_feed is None else hide_from_live_feed
    opt_out = current["wallet_opt_out"] if wallet_opt_out is None else wallet_opt_out
    deleted = save_privacy(user, hide, opt_out)
    state = _privacy_initial(user)
    state["wallet_data_deleted"] = deleted
    return state


class HideFromFeedIn(Schema):
    hide_from_live_feed: bool


class WalletOptOutIn(Schema):
    wallet_opt_out: bool


@router.post("upload", auth=_upload)
def upload(request):
    return _no_store(upload_json(request))


@router.get("characters", auth=_upload)
def characters(request, response: HttpResponse):
    _no_store(response)
    return {"characters": own_character_names(request.user), "parse_version": PARSE_VERSION}


@router.get("leaderboard", auth=_read)
def leaderboard(
    request,
    response: HttpResponse,
    range: str = "30d",
    activity: str = "",
    group: str = "",
    sort: str = "damage_out",
):
    """Fleet standings. ``range`` is 7d, 30d or all. ``group`` is corporation or alliance."""
    _no_store(response)
    range_key = range if range in _RANGES else "all"
    if activity not in CombatLogUpload.Activity.values:
        activity = ""
    sort_key = normalize_sort_key(sort, SORT_FIELDS)
    if activity and sort_key not in SUM_FIELDS + ("isk_per_hour",):
        sort_key = "damage_out"
    if group not in _GROUPS:
        group = ""
    rows = cached_leaderboard_rows(range_key, sort_key, activity=activity or None)
    body = {
        "range": range_key,
        "activity": activity,
        "group": group,
        "sort": sort_key,
        "rows": None,
        "groups": None,
    }
    if group:
        body["groups"] = [_group_row(item, request.user) for item in group_rows(rows, by=group, sort_key=sort_key)]
    else:
        body["rows"] = [_pilot_row(row, request.user) for row in rows]
    return body


@router.get("dashboard", auth=_read)
def dashboard(request, response: HttpResponse):
    """The same numbers as the website dashboard widget, for the token's user."""
    _no_store(response)
    summary = dashboard_summary(request.user)
    last = summary["last_session"]
    return {
        "damage_out": summary["damage_out"] or 0,
        "reps_given": summary["reps_given"] or 0,
        "upload_count": summary["upload_count"] or 0,
        "payout_isk": _plain(summary["payout_isk"] or 0),
        "wallet_connected": bool(summary["wallet_connected"]),
        "isk_per_hour": _plain(summary["isk_per_hour"]),
        "kills": summary["kills"],
        "rank": summary["rank"],
        "can_upload": summary["can_upload"],
        "last_session": _session_brief(last),
    }


@router.get("my-stats", auth=_read)
def my_stats(request, response: HttpResponse):
    """Twelve EVE weeks and personal records. Only the token user's own numbers."""
    _no_store(response)
    context = my_stats_context(request.user)
    records = context["records"]
    return {
        "week_count": context["week_count"],
        "has_sessions": context["has_sessions"],
        "wallet_connected": context["wallet_connected"],
        "this_week": _week(context["this_week"]),
        "last_week": _week(context["last_week"]),
        "weeks": [_week(row) for row in context["weeks_oldest_first"]],
        "chart": context["chart"],
        "records": {
            "damage": _record_session(records["damage"]),
            "dps": _record_session(records["dps"]),
            "isk_per_hour": _record_session(records["isk_per_hour"]),
            "payout_day": _day_total(records["payout_day"]),
            "rats_day": _day_total(records["rats_day"]),
        },
        "weapons": _plain(context["weapons"]),
        "weapon_weeks": _plain(context["weapon_trend"]),
    }


@router.get("uploads", auth=_read_upload_perm)
def uploads(request, response: HttpResponse):
    """The token user's own uploads. Same gate as the My Uploads page."""
    _no_store(response)
    context = _my_uploads_context(request.user)
    return {
        "rank_30d": context["rank"],
        "last_session": _session_brief(context["last_session"]),
        "compare_max": context["compare_max"],
        "uploads": [_session_brief(row) for row in context["uploads"]],
    }


@router.delete("uploads/{session_id}", auth=_upload)
def delete_upload(request, response: HttpResponse, session_id: int):
    """Delete one of the token user's own uploads. Someone else's id is a 404."""
    _no_store(response)
    session = CombatLogUpload.objects.filter(pk=session_id, uploaded_by=request.user).first()
    if session is None:
        raise HttpError(404, "not_found")
    session.delete()
    return {"deleted": True, "id": session_id}


@router.get("sessions/{session_id}", auth=_read)
def session_detail(request, response: HttpResponse, session_id: int):
    """One session. Any member who can open it on the website can open it here."""
    _no_store(response)
    session = (
        CombatLogUpload.objects.select_related("character", "uploaded_by")
        .filter(pk=session_id)
        .first()
    )
    if session is None:
        raise HttpError(404, "not_found")
    return _session_detail(session, request.user)


@router.get("compare", auth=_read)
def compare_sessions(request, response: HttpResponse):
    """Two to four sessions, any member's, the same as the compare page."""
    _no_store(response)
    ids = compare.session_ids(request.GET)
    if len(ids) > compare.MAX_SESSIONS:
        raise HttpError(400, "too_many_sessions")
    found = CombatLogUpload.objects.select_related("character").in_bulk(ids)
    sessions = [found[pk] for pk in ids if pk in found]
    if len(sessions) < compare.MIN_SESSIONS:
        raise HttpError(400, "need_two_sessions")
    return {
        "sessions": [_session_brief(session) for session in sessions],
        "rows": [
            {
                "label": str(row.label),
                "kind": row.kind,
                "group": row.group,
                "hint": str(row.hint),
                "values": _plain(row.values),
                "best": sorted(row.best),
            }
            for row in compare.table(sessions)
        ],
        "chart": compare.chart(sessions),
    }


@router.get("events", auth=_read)
def events(request, response: HttpResponse):
    """Recent feed and killmails, plus this pilot's privacy and ESI status.

    Pilots who hid themselves are left out of the feed and the killmail list.
    Privacy and wallet fields are only the token user's.
    """
    _no_store(response)
    killmails = _recent_killmails()
    names = typenames.names(row.killmail.victim_ship_type_id for row in killmails)
    return {
        "feed": _plain(_recent_feed_rows()),
        "killmails": [_killmail(row, names) for row in killmails],
        **_consent(request.user),
    }


@router.get("settings", auth=_read)
def settings(request, response: HttpResponse):
    """This pilot's privacy flags and whether wallet or fleet ESI is connected."""
    _no_store(response)
    return _consent(request.user)


@router.put("settings/privacy", auth=_read)
def update_privacy(request, response: HttpResponse, payload: HideFromFeedIn):
    _no_store(response)
    return _apply_privacy(request.user, hide_from_live_feed=payload.hide_from_live_feed)


@router.put("settings/wallet-opt-out", auth=_read)
def update_wallet_opt_out(request, response: HttpResponse, payload: WalletOptOutIn):
    """Turn wallet reading off or on for the token user. Off deletes stored payouts."""
    _no_store(response)
    return _apply_privacy(request.user, wallet_opt_out=payload.wallet_opt_out)


def _fleet_detail(fleet, user) -> dict:
    cover = fleets.coverage(fleet)
    report = fleets.battle_report(fleet, cover)
    ship_ids = {hull for row in cover.rows for hull in row["hulls"]}
    names = typenames.names(ship_ids)
    body = _fleet_brief(fleet, user)
    # The list endpoint uses ``pilots`` for the annotated head-count. Detail
    # has a roster and a battle report instead, and this fleet was not annotated.
    body.pop("pilots", None)
    body["coverage"] = {
        "on_auth": cover.on_auth,
        "with_log": cover.with_log,
        "not_on_auth": cover.not_on_auth,
    }
    body["report"] = {
        "totals": _plain(report.totals),
        "dps": report.dps,
        "span_seconds": report.span_seconds,
        "on_auth": report.on_auth,
        "with_log": report.with_log,
        "not_on_auth": report.not_on_auth,
        "chart": _plain(report.chart),
        "pilots": [
            {
                "character": _character_brief(pilot.character),
                "hulls": [
                    {"type_id": hull, "name": typenames.label(hull, names)} for hull in pilot.hulls
                ],
                "totals": _plain(pilot.totals),
                "seconds": pilot.seconds,
                "dps": pilot.dps,
                "whole_session": pilot.whole_session,
                "isk_per_hour": _plain(pilot.isk_per_hour),
                "share": pilot.share,
                "sessions": [_session_brief(session) for session in pilot.sessions],
            }
            for pilot in report.pilots
        ],
    }
    body["roster"] = [
        {
            "eve_character_id": row["eve_character_id"],
            "character": _character_brief(row["character"]),
            "hulls": [
                {"type_id": hull, "name": typenames.label(hull, names)} for hull in row["hulls"]
            ],
            "first_seen": _when(row["first_seen"]),
            "last_seen": _when(row["last_seen"]),
            "session_ids": [session.pk for session in row["sessions"]],
        }
        for row in cover.rows
    ]
    return body


_MINING_KINDS = ("ore", "moon", "ice", "gas")


def _mining_amounts(row) -> dict:
    return {
        "units": row["units"],
        "isk": _plain(row["isk"]),
        "by_kind": {kind: _plain(row[kind]) for kind in _MINING_KINDS},
        "units_by_kind": {kind: row[f"{kind}_units"] for kind in _MINING_KINDS},
    }


def _ore(ore) -> dict:
    return {"type_id": ore["type_id"], "name": ore["name"], "kind": ore["kind"], "units": ore["units"],
            "isk": _plain(ore["isk"]) if ore["priced"] else None}


@router.get("mining", auth=_read)
def mining_board(request, response: HttpResponse, range: str = "30d", sort: str = "isk", group: str = ""):
    """The mining leaderboard. ``range`` 7d, 30d or all; ``sort`` isk, units, ore, moon, ice or gas;
    ``group`` corporation, alliance or ore (one row per ore type). ISK is an estimate
    (units × ESI average price), as a decimal string, or null for an ore with no price yet."""
    _no_store(response)
    context = mining_board_context(range, sort, group)
    body = {
        "range": context["range_key"],
        "sort": context["sort_key"],
        "group": context["group"],
        "prices_updated_at": _when(context["prices_updated_at"]),
        "rows": [
            {
                "rank": index,
                "label": row["label"],
                "main": _character_brief(row["main"]),
                "characters": [
                    {"name": character["name"], "units": character["units"], "isk": _plain(character["isk"])}
                    for character in row["characters"]
                ],
                "ores": [_ore(ore) for ore in row["ores"]],
                "unpriced_units": row["unpriced"],
                **_mining_amounts(row),
            }
            for index, row in enumerate(context["rows"], start=1)
        ],
    }
    if context["ores"] is not None:
        body["ores"] = [
            {**_ore(ore), "pilots": ore["pilots"], "share": ore["share"]} for ore in context["ores"]
        ]
    if context["groups"] is not None:
        body["groups"] = [
            {"id": group_row["key"], "label": group_row["label"], "known": group_row["known"],
             "pilots": group_row["pilots"], **_mining_amounts(group_row)}
            for group_row in context["groups"]
        ]
    return body


@router.get("mining/me", auth=_read)
def my_mining(request, response: HttpResponse):
    """The token user's own mining (12 EVE weeks), their characters' mining connection, and the opt-out."""
    _no_store(response)
    context = my_mining_context(request.user)
    data = context["mining"]
    return {
        "week_count": context["week_count"],
        "units": data["units"],
        "isk": _plain(data["isk"]),
        "unpriced_units": data["unpriced"],
        "prices_updated_at": _when(context["prices_updated_at"]),
        "weeks": [
            {"week": _plain(week["week"]), "units": week["units"], "isk": _plain(week["isk"]),
             "by_kind": {kind: _plain(week[kind]) for kind in _MINING_KINDS}}
            for week in data["weeks"]
        ],
        "ores": [
            {"type_id": ore["type_id"], "name": ore["name"], "kind": ore["kind"], "units": ore["units"],
             "isk": _plain(ore["isk"]) if ore["priced"] else None, "days": ore["days"]}
            for ore in data["ores"]
        ],
        "systems": [
            {"system_id": place["system_id"], "name": place["name"], "units": place["units"],
             "isk": _plain(place["isk"])}
            for place in data["systems"]
        ],
        "mining": {
            "scope": MINING_SCOPE,
            "opted_out": context["opted_out"],
            "characters": [
                {"character_id": row["character"].character_id, "name": row["character"].character_name,
                 "connected": row["connected"]}
                for row in context["characters"]
            ],
            "connect_path": reverse("pilotstats:connect_mining"),
            "settings_path": reverse("pilotstats:my_mining"),
        },
    }


DESKTOP_FLEETS_PER_PAGE = 50


@router.get("fleets", auth=_read)
def fleet_list(request, response: HttpResponse, range: str = "all", group: str = "corporation", page: int = 1):
    """Tracked fleets, newest first, 50 a page, with battle report totals.

    ``range`` (7d, 30d or all, by fleet start) and ``group`` (corporation or
    alliance) work like the website's Fleets page. ``totals`` and ``groups``
    cover the newest 200 fleets in the range (``capped`` says if there were more).
    """
    _no_store(response)
    context = fleet_history_context(range, group, page, per_page=DESKTOP_FLEETS_PER_PAGE)
    page_obj = context["page_obj"]
    rows = []
    for fleet in page_obj:
        brief = _fleet_brief(fleet, request.user)
        brief["summary"] = _plain({key: value for key, value in fleet.summary.items() if key != "pilots"})
        rows.append(brief)
    return {
        "fleets": rows,
        "range": context["range_key"],
        "group": context["group"],
        "totals": _plain(context["totals"]),
        "groups": _plain(context["groups"]),
        "capped": context["capped"],
        "page": page_obj.number,
        "pages": page_obj.paginator.num_pages,
        "count": page_obj.paginator.count,
    }


@router.get("fleets/{fleet_id}", auth=_read)
def fleet_detail(request, response: HttpResponse, fleet_id: int):
    """Roster and battle report for one tracked fleet. ``fleet_id`` is the Pilot Stats id."""
    _no_store(response)
    fleet = TrackedFleet.objects.select_related("boss", "started_by").filter(pk=fleet_id).first()
    if fleet is None:
        raise HttpError(404, "not_found")
    return _fleet_detail(fleet, request.user)


def desktop_module() -> DesktopModule:
    return DesktopModule(
        id="pilotstats",
        name=str(__title__),
        version=__version__,
        scopes={
            SCOPE_READ: SCOPE_READ_DESCRIPTION,
            SCOPE_UPLOAD: SCOPE_UPLOAD_DESCRIPTION,
        },
        required_permissions=PERMISSIONS,
        router=router,
    )
