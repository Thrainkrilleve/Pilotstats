"""
Health checks for the Status page and ``manage.py pilotstats_status``.

Each check reports ``ok``, ``info``, ``warning`` or ``error``, with a short
summary and an optional detail line. They only read: nothing here creates
rows or calls ESI, zKill or Discord.
"""

from __future__ import annotations

# Standard Library
from dataclasses import dataclass
from datetime import timedelta

# Django
from django.apps import apps
from django.conf import settings
from django.db.models import Max
from django.utils import timezone
from django.utils.timesince import timesince

from . import mining, typenames, zkill
from .app_settings import SESSION_RETENTION_DAYS, ZKILL_AUTO_STATES
from .models import (
    CombatLogUpload,
    DiscordPost,
    DiscordSettings,
    FleetMember,
    Killmail,
    KillmailParticipant,
    MiningDay,
    NpcKillDaily,
    Payout,
    R2Z2State,
    TaskRun,
    TrackedFleet,
)
from .parsing import PARSE_VERSION

TASK_MODULE = "aa_pilotstats.tasks"

# Scheduled tasks, how often the README schedules them, and other names that
# count as scheduling them (purge_old_data's pre-v0.3.0 name).
SCHEDULED = (
    ("pull_all_wallet_journals", timedelta(hours=1), ()),
    ("pull_all_mining_ledgers", timedelta(hours=1), ()),
    ("drain_r2z2", timedelta(minutes=1), ()),
    ("poll_tracked_fleets", timedelta(minutes=1), ()),
    ("purge_old_data", timedelta(days=1), ("purge_old_payouts",)),
    ("post_discord_daily", timedelta(minutes=5), ()),
)

R2Z2_STALE = timedelta(minutes=10)
LEVELS = ("ok", "info", "warning", "error")


@dataclass
class Check:
    title: str
    level: str
    summary: str
    detail: str = ""
    task: bool = False  # the title is a task name


def worst(checks) -> str:
    return max((check.level for check in checks), key=LEVELS.index, default="ok")


def settings_schedule() -> set:
    """Task paths in ``CELERYBEAT_SCHEDULE``."""
    schedule = getattr(settings, "CELERYBEAT_SCHEDULE", None) or {}
    return {entry.get("task") for entry in schedule.values() if isinstance(entry, dict)}


def scheduled_tasks() -> set:
    """Task paths scheduled in settings or, with django-celery-beat, enabled in the database."""
    paths = settings_schedule()
    if apps.is_installed("django_celery_beat"):
        from django_celery_beat.models import PeriodicTask

        paths.update(PeriodicTask.objects.filter(enabled=True).values_list("task", flat=True))
    return paths


def missing_from(paths: set) -> list:
    """Scheduled task names (``SCHEDULED``) that *paths* doesn't contain, under any of their names."""
    return [
        name for name, _every, aliases in SCHEDULED
        if not any(f"{TASK_MODULE}.{alias}" in paths for alias in (name, *aliases))
    ]


def _ago(moment, now) -> str:
    return f"{timesince(moment, now)} ago" if moment else "never"


def _task_checks(now) -> list:
    unscheduled = missing_from(scheduled_tasks())
    runs = {run.name: run for run in TaskRun.objects.all()}
    beat_runs = any(run.last_started for run in runs.values())
    discord_on = DiscordSettings.objects.filter(enabled=True).exists()
    mining_on = bool(mining.character_ids())
    checks = []
    for name, every, _aliases in SCHEDULED:
        if name in unscheduled:
            # Without the Discord feed turned on, or nobody's mining ledger to
            # read, the task has nothing to do.
            idle = (name == "post_discord_daily" and not discord_on) or (
                name == "pull_all_mining_ledgers" and not mining_on
            )
            level = "info" if idle else "warning"
            checks.append(Check(name, level, "Not scheduled", "Add it to CELERYBEAT_SCHEDULE (see the README)."))
            continue
        run = runs.get(name)
        if run is None or not run.last_started:
            if beat_runs and every >= timedelta(hours=1):
                # Other tasks run, so beat does; this one's time hasn't come yet.
                checks.append(Check(name, "info", "Scheduled; no run recorded yet",
                                    "Runs are recorded from v0.3.0 on; it shows up after its next scheduled time."))
            else:
                checks.append(Check(name, "warning", "Scheduled, but hasn't run yet",
                                    "Is Celery beat running? Runs are recorded from v0.3.0 on."))
            continue
        if run.failing:
            checks.append(Check(name, "error", f"Failed {_ago(run.error_at, now)}", run.last_error))
            continue
        late_after = max(every * 3, every + timedelta(minutes=10))
        if not run.last_success or now - run.last_success > late_after:
            checks.append(Check(name, "warning", f"Last succeeded {_ago(run.last_success, now)}",
                                f"Expected about every {timesince(now - every, now)}."))
            continue
        detail = f"Last error {_ago(run.error_at, now)}: {run.last_error}" if run.error_at else ""
        checks.append(Check(name, "ok", f"Last ran {_ago(run.last_started, now)}", detail))
    for check in checks:
        check.task = True
    return checks


def _zkill_check(now) -> Check:
    corps, alliances = zkill.tracked_ids()
    if not corps and not alliances:
        states = ", ".join(ZKILL_AUTO_STATES) or "none"
        return Check(
            "zKill feed", "warning", "Not keeping killmails: no corporation or alliance is tracked",
            f"Mains in these states are tracked automatically: {states}. Add a corporation or alliance "
            "under “Tracked corporations and alliances” in the admin, or set PILOTSTATS_ZKILL_AUTO_STATES.",
        )
    state = R2Z2State.objects.first()
    if state is None or state.last_sequence is None:
        return Check("zKill feed", "info", "Not started", "Starts with drain_r2z2's first run.")
    age = now - state.updated_at
    level = "warning" if age > R2Z2_STALE else "ok"
    newest = Killmail.objects.aggregate(newest=Max("killmail_time"))["newest"]
    return Check(
        "zKill feed", level, f"At sequence {state.last_sequence}, moved {_ago(state.updated_at, now)}",
        f"Tracking {len(corps)} corporation(s) and {len(alliances)} alliance(s). "
        f"{Killmail.objects.count()} killmails kept; newest {_ago(newest, now)}.",
    )


def _wallet_check(now) -> Check:
    from .tasks import wallet_character_ids  # tasks imports a lot; keep it out of import time

    characters = len(wallet_character_ids())
    newest = Payout.objects.aggregate(newest=Max("occurred_at"))["newest"]
    if not characters:
        return Check("Wallets", "info", "No pilot has connected a wallet")
    return Check("Wallets", "ok", f"{characters} character(s) connected", f"Newest payout line {_ago(newest, now)}.")


def _mining_check(now) -> Check:
    characters = len(mining.character_ids())
    if not characters:
        return Check("Mining", "info", "No pilot has connected a mining ledger")
    newest = MiningDay.objects.aggregate(newest=Max("day"))["newest"]
    priced_at = mining.prices_updated_at()
    detail = f"Newest mining day {newest.isoformat() if newest else 'none yet'}. "
    detail += f"Ore prices from ESI, fetched {_ago(priced_at, now)}." if priced_at else "No ore prices yet."
    level = "warning" if priced_at and now - priced_at > timedelta(days=3) else "ok"
    return Check("Mining", level, f"{characters} character(s) connected", detail)


def _fleet_check(now) -> Check:
    open_count = TrackedFleet.objects.filter(ended_at__isnull=True).count()
    reasons: dict = {}
    for reason in (
        TrackedFleet.objects.filter(ended_at__gte=now - timedelta(days=1))
        .exclude(end_reason="").values_list("end_reason", flat=True)
    ):
        reasons[reason] = reasons.get(reason, 0) + 1
    detail = "Ended in the last day: " + "; ".join(
        f"{reason.rstrip('.')} ({count}×)" if count > 1 else reason.rstrip(".")
        for reason, count in reasons.items()
    ) if reasons else ""
    return Check("Fleets", "ok" if open_count else "info", f"{open_count} being tracked", detail)


def _discord_check(now) -> Check:
    config = DiscordSettings.objects.first()
    if config is None or not config.enabled:
        return Check("Discord", "info", "Off")
    if not config.webhook_url:
        return Check("Discord", "warning", "On, but no webhook URL is set")
    failed = DiscordPost.objects.filter(
        status=DiscordPost.Status.FAILED, created_at__gte=now - timedelta(days=7),
    ).count()
    last = DiscordPost.objects.first()
    summary = f"Last post {_ago(last.created_at, now)} ({last.get_status_display()})" if last else "Nothing posted yet"
    if failed:
        return Check("Discord", "warning", summary, f"{failed} failed post(s) in the last 7 days.")
    return Check("Discord", "ok", summary)


def _type_name_check(now) -> Check:
    ids = set(FleetMember.objects.values_list("ship_type_id", flat=True).distinct())
    ids.update(Killmail.objects.values_list("victim_ship_type_id", flat=True).distinct())
    ids.update(KillmailParticipant.objects.values_list("ship_type_id", flat=True).distinct())
    ids.update(NpcKillDaily.objects.values_list("npc_type_id", flat=True).distinct())
    ids.discard(None)
    unresolved = typenames.missing(ids)
    if unresolved:
        return Check("Type names", "info", f"{len(unresolved)} of {len(ids)} names not looked up yet",
                     "They fill in on their own; run the resolve_known_type_names task to hurry it.")
    return Check("Type names", "ok", f"All {len(ids)} known")


def _session_check(now) -> Check:
    total = CombatLogUpload.objects.count()
    older = CombatLogUpload.objects.filter(parse_version__lt=PARSE_VERSION).count()
    retention = f"Kept for {SESSION_RETENTION_DAYS} days." if SESSION_RETENTION_DAYS else "Kept forever."
    detail = f"{older} read by an older parser (re-uploading the file updates them). {retention}" if older else retention
    return Check("Sessions", "ok" if total else "info", f"{total} stored", detail)


def checks(now=None) -> list:
    """Every check, scheduled tasks first."""
    now = now or timezone.now()
    return [
        *_task_checks(now),
        _zkill_check(now),
        _wallet_check(now),
        _mining_check(now),
        _fleet_check(now),
        _discord_check(now),
        _type_name_check(now),
        _session_check(now),
    ]
