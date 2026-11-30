"""
Mining from the ESI mining ledger: storing it, the opt-out, ore prices,
what kind of ore a type is, and solar system names.

The ledger (``GET /characters/{id}/mining``) gives units mined per day,
solar system and type for the last 30 days. Each pull overwrites those
days (today keeps growing); older days stay, so history builds up.

Value is an estimate: units times ESI's average market price for the type
(``GET /markets/prices``), refreshed about once a day.
"""

# Standard Library
import logging
from datetime import date, datetime, timedelta
from decimal import Decimal

# Django
from django.db import transaction
from django.utils import timezone

# Alliance Auth
from allianceauth.authentication.models import CharacterOwnership

from esi.models import Token

from .app_settings import MINING_SCOPE
from .leaderboard import invalidate_cache
from .models import MiningDay, OrePrice, PilotSettings, SolarSystemName, TypeName

logger = logging.getLogger(__name__)

PRICE_MAX_AGE = timedelta(hours=23)  # refreshed by the hourly pull about once a day

# What was mined, from the type's group name.
KIND_ORE = "ore"
KIND_MOON = "moon"
KIND_ICE = "ice"
KIND_GAS = "gas"
KIND_UNKNOWN = "unknown"  # the type's name and group haven't been looked up yet
KINDS = (KIND_ORE, KIND_MOON, KIND_ICE, KIND_GAS, KIND_UNKNOWN)


def kind_of(group_name: str) -> str:
    """Ore, moon ore, ice or gas, from an EVE group name ("Rare Moon Asteroids", "Ice", "Harvestable Cloud")."""
    group = (group_name or "").strip().lower()
    if not group:
        return KIND_UNKNOWN
    if "moon asteroid" in group:
        return KIND_MOON
    if group == "ice" or group.endswith(" ice"):
        return KIND_ICE
    if "cloud" in group or "gas" in group:
        return KIND_GAS
    return KIND_ORE


def kinds(type_ids) -> dict:
    """``{type_id: kind}`` from the cached type names (unknown when not looked up yet)."""
    groups = dict(TypeName.objects.filter(type_id__in=set(type_ids)).values_list("type_id", "group_name"))
    return {type_id: kind_of(groups.get(type_id, "")) for type_id in type_ids}


# ---- Who is read ---------------------------------------------------------------


def opted_out_user_ids() -> set:
    return set(PilotSettings.objects.filter(mining_opt_out=True).values_list("user_id", flat=True))


def character_ids() -> list:
    """EVE ids of characters whose owner granted the mining scope for them and didn't opt out."""
    opted_out = opted_out_user_ids()
    tokens = (
        Token.objects.filter(scopes__name=MINING_SCOPE)
        .exclude(user_id__in=opted_out)
        .values_list("character_id", "user_id")
        .distinct()
    )
    owned = set(CharacterOwnership.objects.values_list("character__character_id", "user_id"))
    return sorted({cid for cid, uid in tokens if (cid, uid) in owned})


def tracked(character) -> bool:
    """True when *character*'s owner granted the mining scope for it and hasn't opted out."""
    ownership = CharacterOwnership.objects.filter(character=character).first()
    if ownership is None or ownership.user_id in opted_out_user_ids():
        return False
    return Token.objects.filter(
        character_id=character.character_id, user_id=ownership.user_id, scopes__name=MINING_SCOPE,
    ).exists()


def delete_mining_data(user) -> None:
    """Remove every stored mining row for *user*'s characters (the opt-out)."""
    character_pks = CharacterOwnership.objects.filter(user=user).values_list("character_id", flat=True)
    MiningDay.objects.filter(character_id__in=character_pks).delete()
    invalidate_cache()


# ---- Storing the ledger --------------------------------------------------------------


def _field(entry, name):
    return entry.get(name) if isinstance(entry, dict) else getattr(entry, name, None)


def store_ledger(character, entries) -> int:
    """Upsert the ledger's rows for *character*. Returns how many rows are new or changed."""
    incoming: dict = {}
    for entry in entries:
        day, system, type_id = _field(entry, "date"), _field(entry, "solar_system_id"), _field(entry, "type_id")
        if day is None or system is None or type_id is None:
            continue
        if isinstance(day, datetime):
            day = day.date()
        elif isinstance(day, str):
            day = date.fromisoformat(day[:10])
        key = (day, int(system), int(type_id))
        incoming[key] = incoming.get(key, 0) + int(_field(entry, "quantity") or 0)
    if not incoming:
        return 0
    days = {key[0] for key in incoming}
    existing = {
        (row.day, row.solar_system_id, row.type_id): row
        for row in MiningDay.objects.filter(character=character, day__in=days)
    }
    new_rows, changed_rows = [], []
    for (day, system, type_id), quantity in incoming.items():
        row = existing.get((day, system, type_id))
        if row is None:
            new_rows.append(MiningDay(
                character=character, day=day, solar_system_id=system, type_id=type_id, quantity=quantity,
            ))
        elif row.quantity != quantity:
            row.quantity = quantity
            changed_rows.append(row)
    with transaction.atomic():
        MiningDay.objects.bulk_create(new_rows, ignore_conflicts=True)
        MiningDay.objects.bulk_update(changed_rows, ["quantity"])
    if new_rows or changed_rows:
        invalidate_cache()  # bulk writes send no signals
    return len(new_rows) + len(changed_rows)


# ---- Prices -------------------------------------------------------------------------


def prices_stale(now=None) -> bool:
    """True when a mined type has no price row, or the prices are about a day old."""
    now = now or timezone.now()
    mined = set(MiningDay.objects.values_list("type_id", flat=True).distinct())
    if not mined:
        return False
    priced = set(OrePrice.objects.filter(type_id__in=mined).values_list("type_id", flat=True))
    if mined - priced:
        return True
    oldest = OrePrice.objects.filter(type_id__in=mined).order_by("fetched_at").values_list("fetched_at", flat=True).first()
    return oldest is None or now - oldest > PRICE_MAX_AGE


def unpriced_type_ids(type_ids) -> set:
    """The given mined types that have no price row yet (not even ESI's "no price")."""
    type_ids = set(type_ids)
    return type_ids - set(OrePrice.objects.filter(type_id__in=type_ids).values_list("type_id", flat=True))


def _price(value):
    return Decimal(str(value)).quantize(Decimal("0.01")) if value is not None else None


def store_prices(entries, now=None) -> int:
    """Keep ESI's prices for the types seen mined. Types ESI has no price for get an empty row."""
    now = now or timezone.now()
    mined = set(MiningDay.objects.values_list("type_id", flat=True).distinct())
    if not mined:
        return 0
    found = {}
    for entry in entries:
        type_id = _field(entry, "type_id")
        if type_id in mined:
            found[type_id] = (_price(_field(entry, "average_price")), _price(_field(entry, "adjusted_price")))
    rows = [
        OrePrice(type_id=type_id, average_price=found.get(type_id, (None, None))[0],
                 adjusted_price=found.get(type_id, (None, None))[1], fetched_at=now)
        for type_id in mined
    ]
    with transaction.atomic():
        OrePrice.objects.filter(type_id__in=mined).delete()
        OrePrice.objects.bulk_create(rows)
    invalidate_cache()
    return len(rows)


def prices(type_ids) -> dict:
    """``{type_id: Decimal average price}`` for the types that have one."""
    return {
        type_id: price
        for type_id, price in OrePrice.objects.filter(
            type_id__in=set(type_ids), average_price__isnull=False,
        ).values_list("type_id", "average_price")
    }


def prices_updated_at():
    """When the prices of the mined types were last fetched (the oldest of them), or None."""
    return OrePrice.objects.order_by("fetched_at").values_list("fetched_at", flat=True).first()


# ---- Solar system names -----------------------------------------------------------------


def missing_system_names(system_ids) -> list:
    known = set(SolarSystemName.objects.filter(system_id__in=set(system_ids)).values_list("system_id", flat=True))
    return sorted(set(system_ids) - known)


def store_system_names(entries) -> int:
    rows = [
        SolarSystemName(system_id=_field(entry, "id"), name=_field(entry, "name") or "")
        for entry in entries
        if _field(entry, "category") in ("solar_system", None) and _field(entry, "id")
    ]
    SolarSystemName.objects.bulk_create(rows, ignore_conflicts=True)
    return len(rows)


def system_names(system_ids) -> dict:
    return dict(SolarSystemName.objects.filter(system_id__in=set(system_ids)).values_list("system_id", "name"))


# ---- Leaderboard and My Mining ---------------------------------------------------------

RANGE_DAYS = {"7d": 7, "30d": 30}
SORT_KEYS = ("isk", "units", KIND_ORE, KIND_MOON, KIND_ICE, KIND_GAS)
MY_WEEKS = 12


def _since(range_key, today=None):
    today = today or timezone.now().date()
    days = RANGE_DAYS.get(range_key)
    return today - timedelta(days=days - 1) if days else None


def _value(rows, price, kind) -> tuple:
    """Units, estimated ISK, ISK and units per kind, unpriced units and per-type totals
    for ``(type_id, quantity)`` rows."""
    units, isk = 0, Decimal(0)
    by_kind = dict.fromkeys(KINDS, Decimal(0))
    kind_units = dict.fromkeys(KINDS, 0)
    per_type: dict = {}
    unpriced = 0
    for type_id, quantity in rows:
        units += quantity
        kind_units[kind[type_id]] += quantity
        ore = per_type.setdefault(type_id, {"units": 0, "isk": Decimal(0)})
        ore["units"] += quantity
        if type_id in price:
            value = price[type_id] * quantity
            isk += value
            ore["isk"] += value
            by_kind[kind[type_id]] += value
        else:
            unpriced += quantity
    return units, isk, by_kind, kind_units, unpriced, per_type


def _ore_list(per_type, price, kind, type_names) -> list:
    """Per-type totals as ``[{type_id, name, kind, units, isk, priced}]``, most ISK (then units) first."""
    ores = [
        {"type_id": type_id, "name": type_names.get(type_id, f"Type {type_id}"), "kind": kind[type_id],
         "units": totals["units"], "isk": totals["isk"], "priced": type_id in price}
        for type_id, totals in per_type.items()
    ]
    return sorted(ores, key=lambda ore: (-ore["isk"], -ore["units"], ore["name"]))


def leaderboard(range_key="30d", sort_key="isk", today=None) -> list:
    """Miners ranked for the range, one row per main (alts rolled up), like the combat leaderboard.

    ``{key, label, main, characters: [{name, units, isk}], ores: [{type_id, name, kind,
    units, isk, priced}], units, isk, ore, moon, ice, gas, unknown (ISK per kind),
    ore_units, moon_units, ... (units per kind), unpriced}``. Opted-out pilots aren't listed.
    """
    from .leaderboard import character_buckets

    sort_key = sort_key if sort_key in SORT_KEYS else "isk"
    rows = MiningDay.objects.exclude(
        character__character_ownership__user_id__in=opted_out_user_ids(),
    )
    since = _since(range_key, today)
    if since:
        rows = rows.filter(day__gte=since)
    per_character: dict = {}
    for character_pk, type_id, quantity in rows.values_list("character_id", "type_id", "quantity"):
        per_character.setdefault(character_pk, []).append((type_id, quantity))
    if not per_character:
        return []
    buckets = character_buckets(per_character.keys())
    names = dict(
        MiningDay.objects.filter(character_id__in=per_character.keys())
        .values_list("character_id", "character__character_name").distinct()
    )
    type_ids = {type_id for character_rows in per_character.values() for type_id, _quantity in character_rows}
    price, kind = prices(type_ids), kinds(type_ids)
    type_names = dict(TypeName.objects.filter(type_id__in=type_ids).values_list("type_id", "name"))
    result: dict = {}
    for character_pk, character_rows in per_character.items():
        key, label, main, _user_id = buckets.get(character_pk, (f"char:{character_pk}", "", None, None))
        units, isk, by_kind, kind_units, unpriced, per_type = _value(character_rows, price, kind)
        row = result.setdefault(key, {
            "key": key, "label": label, "main": main, "characters": [], "_ores": {},
            "units": 0, "isk": Decimal(0), "unpriced": 0, **dict.fromkeys(KINDS, Decimal(0)),
            **{f"{kind_name}_units": 0 for kind_name in KINDS},
        })
        row["characters"].append({"name": names.get(character_pk, ""), "units": units, "isk": isk})
        row["units"] += units
        row["isk"] += isk
        row["unpriced"] += unpriced
        for kind_name in KINDS:
            row[kind_name] += by_kind[kind_name]
            row[f"{kind_name}_units"] += kind_units[kind_name]
        for type_id, totals in per_type.items():
            ore = row["_ores"].setdefault(type_id, {"units": 0, "isk": Decimal(0)})
            ore["units"] += totals["units"]
            ore["isk"] += totals["isk"]
    ranked = sorted(result.values(), key=lambda row: (-row[sort_key], row["label"]))
    for row in ranked:
        row["characters"].sort(key=lambda character: -character["isk"])
        row["ores"] = _ore_list(row.pop("_ores"), price, kind, type_names)
    return ranked


def cached_leaderboard(range_key="30d", sort_key="isk") -> list:
    """``leaderboard`` through Django's cache, cleared with the combat leaderboard's version."""
    from .app_settings import LEADERBOARD_CACHE_SECONDS
    from .leaderboard import cache_version

    range_key = range_key if range_key in RANGE_DAYS else "all"
    sort_key = sort_key if sort_key in SORT_KEYS else "isk"
    if LEADERBOARD_CACHE_SECONDS <= 0:
        return leaderboard(range_key, sort_key)

    # Django
    from django.core.cache import cache

    key = f"pilotstats:mining-board:{cache_version()}:{range_key}:{sort_key}"
    rows = cache.get(key)
    if rows is None:
        rows = leaderboard(range_key, sort_key)
        cache.set(key, rows, timeout=LEADERBOARD_CACHE_SECONDS)
    return rows


def group_rows(rows, by="corporation") -> list:
    """Leaderboard rows folded into one per corporation or alliance of the pilot's main, most ISK first."""
    groups: dict = {}
    for row in rows:
        main = row.get("main")
        key = getattr(main, f"{by}_id", None) or None
        group = groups.setdefault(key, {
            "key": key,
            "label": getattr(main, f"{by}_name", "") if key else "",
            "known": key is not None,
            "pilots": 0, "units": 0, "isk": Decimal(0), **dict.fromkeys(KINDS, Decimal(0)),
            **{f"{kind_name}_units": 0 for kind_name in KINDS},
        })
        group["pilots"] += 1
        group["units"] += row["units"]
        group["isk"] += row["isk"]
        for kind_name in KINDS:
            group[kind_name] += row[kind_name]
            group[f"{kind_name}_units"] += row[f"{kind_name}_units"]
    return sorted(groups.values(), key=lambda group: (not group["known"], -group["isk"], group["label"]))


def ore_rows(rows) -> list:
    """The leaderboard folded into one row per ore type: what was mined, by how many pilots.

    ``[{type_id, name, kind, priced, pilots, units, isk, share}]``, most ISK (then units)
    first; ``share`` is the percentage of all units in the range.
    """
    ores: dict = {}
    for row in rows:
        for ore in row["ores"]:
            total = ores.setdefault(ore["type_id"], {
                "type_id": ore["type_id"], "name": ore["name"], "kind": ore["kind"], "priced": ore["priced"],
                "pilots": 0, "units": 0, "isk": Decimal(0),
            })
            total["pilots"] += 1
            total["units"] += ore["units"]
            total["isk"] += ore["isk"]
    all_units = sum(total["units"] for total in ores.values())
    for total in ores.values():
        total["share"] = round(100 * total["units"] / all_units, 1) if all_units else 0.0
    return sorted(ores.values(), key=lambda total: (-total["isk"], -total["units"], total["name"]))


def my_mining(user, weeks=MY_WEEKS, now=None) -> dict:
    """One pilot's mining over the last *weeks* EVE weeks: per week, per ore type and per solar system.

    ``{weeks: [{week, units, isk, ore, moon, ice, gas, unknown}], ores: [...],
    systems: [...], units, isk, unpriced}``, weeks oldest first.
    """
    from .trends import week_start

    now = now or timezone.now()
    first = week_start(now) - timedelta(weeks=weeks - 1)
    character_pks = CharacterOwnership.objects.filter(user=user).values_list("character_id", flat=True)
    rows = list(
        MiningDay.objects.filter(character_id__in=character_pks, day__gte=first.date())
        .values_list("day", "solar_system_id", "type_id", "quantity")
    )
    type_ids = {type_id for _day, _system, type_id, _quantity in rows}
    price, kind = prices(type_ids), kinds(type_ids)
    type_names = dict(TypeName.objects.filter(type_id__in=type_ids).values_list("type_id", "name"))
    week_rows = {}
    for index in range(weeks):
        start = (first + timedelta(weeks=index)).date()
        week_rows[start] = {"week": start, "units": 0, "isk": Decimal(0), **dict.fromkeys(KINDS, Decimal(0))}
    ores: dict = {}
    systems: dict = {}
    total_units, total_isk, unpriced = 0, Decimal(0), 0
    for day, system, type_id, quantity in rows:
        value = price[type_id] * quantity if type_id in price else None
        monday = day - timedelta(days=day.weekday())
        week = week_rows.get(monday)
        ore = ores.setdefault(type_id, {
            "type_id": type_id, "name": type_names.get(type_id, f"Type {type_id}"), "kind": kind[type_id],
            "units": 0, "isk": Decimal(0), "priced": type_id in price, "_days": set(),
        })
        place = systems.setdefault(system, {"system_id": system, "units": 0, "isk": Decimal(0)})
        ore["units"] += quantity
        ore["_days"].add(day)
        place["units"] += quantity
        total_units += quantity
        if week is not None:
            week["units"] += quantity
        if value is None:
            unpriced += quantity
            continue
        ore["isk"] += value
        place["isk"] += value
        total_isk += value
        if week is not None:
            week["isk"] += value
            week[kind[type_id]] += value
    for ore in ores.values():
        ore["days"] = len(ore.pop("_days"))
    system_name = system_names(systems.keys())
    for place in systems.values():
        place["name"] = system_name.get(place["system_id"], str(place["system_id"]))
    return {
        "weeks": list(week_rows.values()),
        "ores": sorted(ores.values(), key=lambda ore: (-ore["isk"], -ore["units"], ore["name"])),
        "systems": sorted(systems.values(), key=lambda place: (-place["isk"], -place["units"], place["name"])),
        "units": total_units,
        "isk": total_isk,
        "unpriced": unpriced,
    }
