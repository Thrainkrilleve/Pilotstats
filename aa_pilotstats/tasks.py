"""
Celery tasks. Schedule them in local.py (see the README):

    pull_all_wallet_journals   hourly    ESI wallet journal → payouts, rat counts
    pull_all_mining_ledgers    hourly    ESI mining ledger → mining per day; ore prices daily
    drain_r2z2                 1 min     zKill R2Z2 → killmails
    poll_tracked_fleets        1 min     ESI fleet roster for tracked fleets
    purge_old_data             daily     drop itemized payouts (and, if set, old sessions) past retention
    post_discord_daily         5 min     daily top 10 to Discord, once at the set time

Every task is safe to run late, twice, or not at all for a while. Each one
records its runs (taskruns.record_run) for the Status page. purge_old_payouts
is purge_old_data's old name, kept so existing beat entries keep working.
"""

# Standard Library
import logging
import time
from datetime import timedelta

# Third Party
import requests
from celery import shared_task

# Django
from django.core.cache import cache
from django.db.models import Q
from django.utils import timezone

# Alliance Auth
from allianceauth.authentication.models import CharacterOwnership
from allianceauth.eveonline.models import EveCharacter

from esi.exceptions import (
    ESIBucketLimitException,
    ESIErrorLimitException,
    HTTPClientError,
    HTTPNotModified,
    HTTPServerError,
)
from esi.models import Token

from . import discord, fleets, mining, payouts, providers, typenames, zkill
from .app_settings import (
    MINING_SCOPE,
    PAYOUT_RETENTION_DAYS,
    R2Z2_MAX_PER_RUN,
    R2Z2_REQUEST_INTERVAL,
    R2Z2_URL,
    SESSION_RETENTION_DAYS,
    USER_AGENT,
    WALLET_SCOPE,
)
from .leaderboard import invalidate_cache
from .taskruns import note_error, record_run
from .models import (
    CombatLogUpload,
    DiscordPost,
    Killmail,
    KillmailParticipant,
    MiningDay,
    NpcKillDaily,
    Payout,
    PayoutDaily,
    R2Z2State,
    TrackedFleet,
)

logger = logging.getLogger(__name__)

R2Z2_LOCK = "pilotstats:lock:drain_r2z2"
FLEET_LOCK = "pilotstats:lock:poll_tracked_fleets"
# Past this many missing sequence numbers (e.g. after a long outage, older
# R2Z2 files expire after ~24 h) jump straight to the newest sequence.
R2Z2_MAX_GAP = 2000
# Spread wallet pulls over the hour instead of firing them all at once.
WALLET_STAGGER_SECONDS = 5


# ---- Wallet journal ----------------------------------------------------------


def wallet_character_ids() -> list:
    """EVE ids of characters whose owner granted the wallet scope and didn't opt out."""
    opted_out = payouts.wallet_opted_out_user_ids()
    tokens = (
        Token.objects.filter(scopes__name=WALLET_SCOPE)
        .exclude(user_id__in=opted_out)
        .values_list("character_id", "user_id")
        .distinct()
    )
    owned = set(CharacterOwnership.objects.values_list("character__character_id", "user_id"))
    return sorted({cid for cid, uid in tokens if (cid, uid) in owned})


@shared_task
@record_run
def pull_all_wallet_journals():
    for index, character_id in enumerate(wallet_character_ids()):
        pull_wallet_journal.apply_async(
            args=[character_id], countdown=index * WALLET_STAGGER_SECONDS,
        )


@shared_task(bind=True, max_retries=3)
def pull_wallet_journal(self, character_id: int):
    character = EveCharacter.objects.filter(character_id=character_id).first()
    if character is None:
        return
    ownership = CharacterOwnership.objects.filter(character=character).select_related("user").first()
    if ownership is None or ownership.user_id in payouts.wallet_opted_out_user_ids():
        return
    token = Token.get_token(character_id, [WALLET_SCOPE])
    if not token or token.user_id != ownership.user_id:
        return
    # Pilot Stats' ETag for the journal outlives what it stored. With nothing
    # stored for this character (a first pull, or right after "Don't read my
    # wallet" deleted it and was turned off again), fetch in full: an ETag
    # request would answer 304 until the next journal entry, and those 30
    # days would never come back.
    stored = (
        PayoutDaily.objects.filter(character=character).exists()
        or NpcKillDaily.objects.filter(character=character).exists()
    )
    try:
        entries = providers.wallet_journal(character_id, token, use_etag=stored)
    except HTTPNotModified:
        return
    except (ESIBucketLimitException, ESIErrorLimitException) as exc:
        wait = int(getattr(exc, "reset", 0) or 60)
        raise self.retry(exc=exc, countdown=max(wait, 60))
    except HTTPServerError as exc:
        raise self.retry(exc=exc, countdown=300)
    except HTTPClientError as exc:
        logger.warning("Wallet journal for %s refused: %s", character_id, exc)
        return
    except ValueError:
        # A journal type newer than the pinned spec, failing validation.
        logger.warning("Wallet journal for %s didn't validate; skipped", character_id, exc_info=True)
        return
    if payouts.store_journal(character, entries):
        discord.check_payouts(character)
        unnamed = typenames.missing(
            NpcKillDaily.objects.filter(character=character)
            .values_list("npc_type_id", flat=True).distinct()
        )
        if unnamed:
            resolve_type_names.delay(unnamed)
    # Every successful pull, even with nothing new: a session uploaded since
    # the last pull, or a wallet connected for the first time, gets its ISK.
    payouts.match_sessions(character)


# ---- Mining ledger -----------------------------------------------------------------


@shared_task
@record_run
def pull_all_mining_ledgers():
    """Hourly: queue a ledger pull per connected character, and refresh ore prices about once a day."""
    if mining.prices_stale():
        refresh_ore_prices()
    for index, character_id in enumerate(mining.character_ids()):
        pull_mining_ledger.apply_async(
            args=[character_id], countdown=index * WALLET_STAGGER_SECONDS,
        )


def refresh_ore_prices():
    try:
        mining.store_prices(providers.market_prices())
    except (HTTPClientError, HTTPServerError, ESIBucketLimitException, ESIErrorLimitException) as exc:
        logger.warning("Market prices unavailable; ore values keep the last prices")
        note_error("pull_all_mining_ledgers", exc)


ORE_PRICE_LOCK = "pilotstats:ore-price-refresh"
ORE_PRICE_LOCK_SECONDS = 300


@shared_task
def price_new_ores():
    """Fetch ore prices now because a pull stored an ore with no price yet.

    Many first pulls land together after connecting, so one fetch per five minutes.
    """
    # Django
    from django.core.cache import cache

    if not mining.prices_stale() or not cache.add(ORE_PRICE_LOCK, 1, timeout=ORE_PRICE_LOCK_SECONDS):
        return
    refresh_ore_prices()


@shared_task(bind=True, max_retries=3)
def pull_mining_ledger(self, character_id: int):
    character = EveCharacter.objects.filter(character_id=character_id).first()
    if character is None:
        return
    ownership = CharacterOwnership.objects.filter(character=character).select_related("user").first()
    if ownership is None or ownership.user_id in mining.opted_out_user_ids():
        return
    token = Token.get_token(character_id, [MINING_SCOPE])
    if not token or token.user_id != ownership.user_id:
        return
    try:
        entries = providers.mining_ledger(character_id, token)
    except HTTPNotModified:
        return
    except (ESIBucketLimitException, ESIErrorLimitException) as exc:
        wait = int(getattr(exc, "reset", 0) or 60)
        raise self.retry(exc=exc, countdown=max(wait, 60))
    except HTTPServerError as exc:
        raise self.retry(exc=exc, countdown=300)
    except HTTPClientError as exc:
        logger.warning("Mining ledger for %s refused: %s", character_id, exc)
        return
    except ValueError:
        logger.warning("Mining ledger for %s didn't validate; skipped", character_id, exc_info=True)
        return
    mining.store_ledger(character, entries)
    # Every successful pull, even with nothing new, so a name lookup that
    # failed last time gets another go.
    rows = MiningDay.objects.filter(character=character)
    unnamed = typenames.missing(rows.values_list("type_id", flat=True).distinct())
    if unnamed:
        resolve_type_names.delay(unnamed)
    systems = mining.missing_system_names(rows.values_list("solar_system_id", flat=True).distinct())
    if systems:
        resolve_system_names.delay(systems)
    # A first pull (or a new ore) would otherwise show 0 ISK until the next
    # hourly run prices it.
    if mining.unpriced_type_ids(rows.values_list("type_id", flat=True).distinct()):
        price_new_ores.delay()


@shared_task
def resolve_system_names(system_ids):
    """Look up solar system names for the mining pages (ESI, at most 1000 a call)."""
    system_ids = mining.missing_system_names(system_ids)
    for start in range(0, len(system_ids), 1000):
        try:
            mining.store_system_names(providers.universe_names(system_ids[start:start + 1000]))
        except (HTTPClientError, HTTPServerError, ESIBucketLimitException, ESIErrorLimitException):
            logger.warning("Solar system names unavailable; they show as ids for now", exc_info=True)
            return


@shared_task
@record_run
def purge_old_data():
    """Daily: itemized payouts past their retention, and old sessions when a retention is set.

    Daily payout and rat totals are never purged.
    """
    now = timezone.now()
    Payout.objects.filter(occurred_at__lt=now - timedelta(days=PAYOUT_RETENTION_DAYS)).delete()
    if SESSION_RETENTION_DAYS > 0:
        cutoff = now - timedelta(days=SESSION_RETENTION_DAYS)
        deleted, _ = CombatLogUpload.objects.filter(
            Q(session_started__lt=cutoff) | Q(session_started__isnull=True, uploaded_at__lt=cutoff)
        ).delete()
        if deleted:
            logger.info("Deleted %s combat-log rows older than %s days", deleted, SESSION_RETENTION_DAYS)
            invalidate_cache()


@shared_task
def purge_old_payouts():
    """purge_old_data's old name, so a beat entry from before v0.3.0 keeps working."""
    purge_old_data()


# ---- zKill R2Z2 ------------------------------------------------------------------


def _r2z2_session():
    session = requests.Session()
    session.headers["User-Agent"] = USER_AGENT
    session.headers["Accept"] = "application/json"
    return session


def _latest_sequence(session) -> int:
    response = session.get(f"{R2Z2_URL}/sequence.json", timeout=10)
    response.raise_for_status()
    return int(response.json()["sequence"])


@shared_task
@record_run
def drain_r2z2(max_files: int = R2Z2_MAX_PER_RUN, interval: float = R2Z2_REQUEST_INTERVAL):
    """Read new R2Z2 sequence files until caught up (404) or *max_files*, keeping tracked mails."""
    if not cache.add(R2Z2_LOCK, 1, timeout=600):
        return
    try:
        zkill.refresh_auto_entities()
        corps, alliances = zkill.tracked_ids()
        state = R2Z2State.get()
        session = _r2z2_session()
        if not corps and not alliances:
            # Nothing would be kept, so don't download the files. Stay at the
            # newest one: once something is tracked, reading starts from now,
            # the same as a first run.
            state.last_sequence = _latest_sequence(session) - 1
            state.save(update_fields=["last_sequence", "updated_at"])
            return
        if state.last_sequence is None:
            state.last_sequence = _latest_sequence(session) - 1
            state.save(update_fields=["last_sequence", "updated_at"])
        next_sequence = state.last_sequence + 1
        ship_types = set()

        for _index in range(max_files):
            response = session.get(f"{R2Z2_URL}/{next_sequence}.json", timeout=10)
            if response.status_code == 404:
                latest = _latest_sequence(session)
                if latest < next_sequence:
                    break  # caught up; the next run waits the required ≥6 s
                if latest - next_sequence > R2Z2_MAX_GAP:
                    logger.warning("R2Z2 fell %s files behind; skipping to the newest", latest - next_sequence)
                    next_sequence = latest
                else:
                    next_sequence += 1  # a missing file inside the window
                continue
            if response.status_code == 429:
                logger.warning("R2Z2 rate limited us; stopping this run")
                note_error("drain_r2z2", "R2Z2 answered 429 (rate limited); stopped this run")
                break
            response.raise_for_status()
            package = response.json()
            if zkill.process_killmail(package, corps, alliances):
                kept = Killmail.objects.filter(killmail_id=package.get("killmail_id")).first()
                if kept is not None:
                    discord.check_killmail(kept)
                esi = package.get("esi") or {}
                ship_types.add((esi.get("victim") or {}).get("ship_type_id"))
                ship_types.update(a.get("ship_type_id") for a in esi.get("attackers") or [])
            state.last_sequence = next_sequence
            state.save(update_fields=["last_sequence", "updated_at"])
            next_sequence += 1
            if interval:
                time.sleep(interval)

        ship_types.discard(None)
        if ship_types:
            resolve_type_names.delay(sorted(ship_types))
    except requests.RequestException as exc:
        logger.warning("R2Z2 request failed; will resume from the saved sequence", exc_info=True)
        note_error("drain_r2z2", exc)
    finally:
        cache.delete(R2Z2_LOCK)


# ---- Fleets ------------------------------------------------------------------------


@shared_task
@record_run
def poll_tracked_fleets():
    if not cache.add(FLEET_LOCK, 1, timeout=300):
        return
    try:
        ship_types = set()
        for fleet in TrackedFleet.objects.filter(ended_at__isnull=True).select_related("boss"):
            try:
                fleets.poll_fleet(fleet)
            except (ESIBucketLimitException, ESIErrorLimitException, HTTPServerError) as exc:
                logger.warning("ESI busy while polling fleet %s; next run retries", fleet.fleet_id)
                note_error("poll_tracked_fleets", exc)
                continue
            ship_types.update(fleet.members.values_list("ship_type_id", flat=True))
        if ship_types:
            resolve_type_names.delay(sorted(ship_types))
    finally:
        cache.delete(FLEET_LOCK)


@shared_task
def poll_fleet_now(fleet_pk: int):
    """First poll right after someone starts tracking, so the page isn't empty for a minute."""
    fleet = TrackedFleet.objects.filter(pk=fleet_pk, ended_at__isnull=True).select_related("boss").first()
    if fleet:
        fleets.poll_fleet(fleet)
        resolve_type_names.delay(sorted(set(fleet.members.values_list("ship_type_id", flat=True))))


# ---- Type names --------------------------------------------------------------------


@shared_task
def resolve_type_names(type_ids):
    typenames.resolve(type_ids)


@shared_task
def resolve_known_type_names():
    """Backfill names for every hull seen so far (cheap; only missing ids are fetched)."""
    ids = set(Killmail.objects.values_list("victim_ship_type_id", flat=True))
    ids.update(KillmailParticipant.objects.values_list("ship_type_id", flat=True))
    typenames.resolve(ids)


# ---- Discord ------------------------------------------------------------------------


@shared_task
@record_run
def post_discord_daily():
    """Runs every few minutes; posts the daily top 10 once, at the configured local time."""
    discord.post_daily()


@shared_task
def check_session_records(session_pk: int):
    session = CombatLogUpload.objects.filter(pk=session_pk).first()
    if session is not None:
        discord.check_session_records(session)


@shared_task(bind=True, max_retries=5)
def send_discord_post(self, post_pk: int, body: dict):
    """POST one message to the webhook. Honors 429 retry_after; retries server errors."""
    post = DiscordPost.objects.filter(pk=post_pk).first()
    config = discord.DiscordSettings.get()
    if post is None or not config.is_active:
        return
    try:
        response = requests.post(
            config.webhook_url, json=body, timeout=10, headers={"User-Agent": USER_AGENT},
        )
    except requests.RequestException as exc:
        raise self.retry(exc=exc, countdown=60 * (self.request.retries + 1))
    if response.status_code == 429:
        try:
            wait = float(response.json().get("retry_after", 5))
        except ValueError:
            wait = float(response.headers.get("Retry-After", 5))
        raise self.retry(countdown=max(1, int(wait) + 1))
    if response.status_code >= 500:
        raise self.retry(countdown=60 * (self.request.retries + 1))
    if response.status_code >= 400:
        # Bad or deleted webhook: retrying won't help.
        logger.warning("Discord webhook refused a post (%s)", response.status_code)
        DiscordPost.objects.filter(pk=post_pk).update(
            status=DiscordPost.Status.FAILED, detail=f"HTTP {response.status_code}",
        )
        return
    DiscordPost.objects.filter(pk=post_pk).update(status=DiscordPost.Status.SENT)
