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
