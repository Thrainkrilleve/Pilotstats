"""
Deploy polish: task run bookkeeping, the status checks, the Status page and
command, the W002 system check, and optional session retention.
"""

# Standard Library
from datetime import date, timedelta
from io import StringIO
from unittest import mock

# Third Party
import requests

# Django
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

# Alliance Auth
from allianceauth.tests.auth_utils import AuthUtils

from .. import checks, status, tasks, taskruns
from ..models import (
    CombatLogUpload,
    DiscordPost,
    DiscordSettings,
    Payout,
    PayoutDaily,
    R2Z2State,
    TaskRun,
    TrackedEntity,
)
from ..parsing import PARSE_VERSION

TASKS = "aa_pilotstats.tasks."
FULL_SCHEDULE = {
    name: {"task": TASKS + name, "schedule": 60}
    for name in ("pull_all_wallet_journals", "pull_all_mining_ledgers", "drain_r2z2", "poll_tracked_fleets",
                 "purge_old_data", "post_discord_daily")
}


def check_named(found, title):
    return next(check for check in found if check.title == title)


class DescribeTests(TestCase):
    def test_urls_keep_only_scheme_and_host(self):
        text = taskruns.describe(ValueError("POST https://discord.example.com/api/webhooks/123/secret failed"))
        self.assertEqual(text, "ValueError: POST https://discord.example.com/… failed")
        self.assertNotIn("secret", text)

    def test_long_messages_are_cut(self):
        self.assertEqual(len(taskruns.describe("x" * 1000)), taskruns.MAX_ERROR)


class RecordRunTests(TestCase):
    def test_success_is_stamped(self):
        taskruns.record_run(lambda: None)()
        run = TaskRun.objects.get(name="<lambda>")
        self.assertIsNotNone(run.last_started)
        self.assertIsNotNone(run.last_success)
        self.assertFalse(run.failing)

    def test_an_exception_is_recorded_and_raised(self):
        def broken():
            raise RuntimeError("boom")

        with self.assertRaises(RuntimeError):
            taskruns.record_run(broken)()
        run = TaskRun.objects.get(name="broken")
        self.assertEqual(run.last_error, "RuntimeError: boom")
        self.assertTrue(run.failing)

    def test_a_noted_error_means_no_success_and_a_later_success_clears_it(self):
        def handled():
            taskruns.note_error("handled", "upstream said no")

        taskruns.record_run(handled)()
        run = TaskRun.objects.get(name="handled")
        self.assertIsNone(run.last_success)
        self.assertTrue(run.failing)

        def handled():  # noqa: F811 - same task name, now healthy
            return None

        taskruns.record_run(handled)()
        run.refresh_from_db()
        self.assertFalse(run.failing)
        self.assertEqual(run.last_error, "upstream said no")  # kept for the detail line

    def test_drain_r2z2_records_a_failed_request(self):
        with mock.patch.object(tasks, "_r2z2_session") as session, \
                mock.patch.object(tasks.zkill, "refresh_auto_entities"), \
                mock.patch.object(tasks.zkill, "tracked_ids", return_value=(set(), set())):
            session.return_value.get.side_effect = requests.ConnectionError("no route to https://r2z2.example.com/x")
            tasks.drain_r2z2(max_files=1, interval=0)
        run = TaskRun.objects.get(name="drain_r2z2")
        self.assertTrue(run.failing)
        self.assertIn("ConnectionError", run.last_error)


class RetentionTests(TestCase):
    def setUp(self):
        self.user = AuthUtils.create_user("pilot")
        self.character = AuthUtils.add_main_character_2(self.user, "Example Pilot", 1000000099, corp_id=2345)

    def session(self, days_ago, **fields):
        start = timezone.now() - timedelta(days=days_ago)
        return CombatLogUpload.objects.create(
            character=self.character, uploaded_by=self.user, source_filename="s.txt",
            file_hash=f"h{CombatLogUpload.objects.count()}",
            session_started=start, session_ended=start + timedelta(hours=1), **fields,
        )

    def test_sessions_are_kept_by_default(self):
        self.session(400)
        tasks.purge_old_data()
        self.assertEqual(CombatLogUpload.objects.count(), 1)

    def test_with_a_retention_old_sessions_go_and_daily_totals_stay(self):
        old = self.session(100)
        new = self.session(10)
        PayoutDaily.objects.create(character=self.character, day=date(2026, 1, 1), entry_type="bounty_prizes", amount=5)
        Payout.objects.create(character=self.character, occurred_at=timezone.now() - timedelta(days=90),
                              entry_type="bounty_prizes", amount=5, ref_id=1)
        with mock.patch.object(tasks, "SESSION_RETENTION_DAYS", 60):
            tasks.purge_old_data()
        self.assertEqual(list(CombatLogUpload.objects.values_list("pk", flat=True)), [new.pk])
        self.assertFalse(CombatLogUpload.objects.filter(pk=old.pk).exists())
        self.assertEqual(PayoutDaily.objects.count(), 1)
        self.assertEqual(Payout.objects.count(), 0)  # past the 35-day payout retention

    def test_old_task_name_still_works_and_records_the_new_one(self):
        tasks.purge_old_payouts()
        self.assertTrue(TaskRun.objects.filter(name="purge_old_data", last_success__isnull=False).exists())


@override_settings(CELERYBEAT_SCHEDULE=FULL_SCHEDULE)
class StatusCheckTests(TestCase):
    def run_ok(self, name, ago=timedelta(seconds=30)):
        moment = timezone.now() - ago
        TaskRun.objects.update_or_create(name=name, defaults={"last_started": moment, "last_success": moment})

    def test_all_healthy(self):
        for name, _every, _aliases in status.SCHEDULED:
            self.run_ok(name)
        found = status.checks()
        self.assertEqual({check.level for check in found if check.task}, {"ok"})

    def test_scheduled_but_never_ran_warns(self):
        self.assertEqual(check_named(status.checks(), "drain_r2z2").level, "warning")

    def test_an_hourly_task_waiting_for_its_first_run_is_only_info_while_beat_runs(self):
        self.assertEqual(check_named(status.checks(), "pull_all_wallet_journals").level, "warning")
        self.run_ok("drain_r2z2")
        found = status.checks()
        self.assertEqual(check_named(found, "pull_all_wallet_journals").level, "info")
        self.assertEqual(check_named(found, "post_discord_daily").level, "warning")  # every 5 minutes

    def test_fleet_end_reasons_are_counted_once(self):
        from ..models import TrackedFleet

        user = AuthUtils.create_user("boss")
        boss = AuthUtils.add_main_character_2(user, "Example Boss", 1000000601, corp_id=2345)
        for fleet_id in (1, 2):
            TrackedFleet.objects.create(fleet_id=fleet_id, boss=boss, started_by=user,
                                        ended_at=timezone.now(), end_reason="The boss left the fleet.")
        self.assertEqual(check_named(status.checks(), "Fleets").detail,
                         "Ended in the last day: The boss left the fleet (2×)")

    def test_a_failing_task_is_an_error_with_its_message(self):
        TaskRun.objects.create(name="drain_r2z2", last_started=timezone.now(), error_at=timezone.now(),
                               last_error="ConnectionError: refused")
        check = check_named(status.checks(), "drain_r2z2")
        self.assertEqual(check.level, "error")
        self.assertEqual(check.detail, "ConnectionError: refused")

    def test_a_late_task_warns(self):
        self.run_ok("pull_all_wallet_journals", ago=timedelta(hours=5))
        self.assertEqual(check_named(status.checks(), "pull_all_wallet_journals").level, "warning")
        self.run_ok("pull_all_wallet_journals", ago=timedelta(minutes=50))
        self.assertEqual(check_named(status.checks(), "pull_all_wallet_journals").level, "ok")

    @override_settings(CELERYBEAT_SCHEDULE={})
    def test_unscheduled_tasks_warn_but_discord_only_when_it_is_on(self):
        found = status.checks()
        self.assertEqual(check_named(found, "drain_r2z2").level, "warning")
        self.assertEqual(check_named(found, "post_discord_daily").level, "info")
        DiscordSettings.objects.create(pk=1, enabled=True, webhook_url="https://discord.example.com/api/webhooks/1/x")
        self.assertEqual(check_named(status.checks(), "post_discord_daily").level, "warning")

    @override_settings(CELERYBEAT_SCHEDULE={
        "old": {"task": TASKS + "purge_old_payouts", "schedule": 60},
    })
    def test_the_old_purge_name_counts_as_scheduled(self):
        self.assertEqual(check_named(status.checks(), "purge_old_data").summary, "Scheduled, but hasn't run yet")

    def test_a_stuck_zkill_feed_warns(self):
        TrackedEntity.objects.create(kind=TrackedEntity.Kind.CORPORATION, entity_id=2345, name="Example Corp")
        R2Z2State.objects.create(last_sequence=100)
        self.assertIn("Tracking 1 corporation(s) and 0 alliance(s)", check_named(status.checks(), "zKill feed").detail)
        self.assertEqual(check_named(status.checks(), "zKill feed").level, "ok")
        R2Z2State.objects.update(updated_at=timezone.now() - timedelta(hours=1))
        self.assertEqual(check_named(status.checks(), "zKill feed").level, "warning")

    def test_zkill_feed_warns_when_nothing_is_tracked(self):
        R2Z2State.objects.create(last_sequence=100)
        check = check_named(status.checks(), "zKill feed")
        self.assertEqual(check.level, "warning")
        self.assertIn("no corporation or alliance is tracked", check.summary)
        self.assertIn("Member", check.detail)
        TrackedEntity.objects.create(kind=TrackedEntity.Kind.ALLIANCE, entity_id=3456, name="Example Alliance",
                                     enabled=False)
        self.assertEqual(check_named(status.checks(), "zKill feed").level, "warning")  # disabled rows don't count

    def test_failed_discord_posts_warn(self):
        DiscordSettings.objects.create(pk=1, enabled=True, webhook_url="https://discord.example.com/api/webhooks/1/x")
        DiscordPost.objects.create(key="daily:1", kind="daily", status=DiscordPost.Status.FAILED)
        check = check_named(status.checks(), "Discord")
        self.assertEqual(check.level, "warning")
        self.assertIn("1 failed", check.detail)

    def test_sessions_read_by_an_older_parser_are_counted(self):
        user = AuthUtils.create_user("pilot")
        character = AuthUtils.add_main_character_2(user, "Example Pilot", 1000000099, corp_id=2345)
        for version in (1, PARSE_VERSION):
            CombatLogUpload.objects.create(character=character, uploaded_by=user, source_filename="s.txt",
                                           file_hash=f"h{version}", parse_version=version)
        check = check_named(status.checks(), "Sessions")
        self.assertEqual(check.summary, "2 stored")
        self.assertIn("1 read by an older parser", check.detail)

    def test_checks_write_nothing(self):
        status.checks()
        self.assertFalse(R2Z2State.objects.exists())
        self.assertFalse(DiscordSettings.objects.exists())


@override_settings(CELERYBEAT_SCHEDULE=FULL_SCHEDULE)
class StatusPageAndCommandTests(TestCase):
    def setUp(self):
        self.user = AuthUtils.create_user("member")
        AuthUtils.add_main_character_2(self.user, "Example Member", 1000000099, corp_id=2345)

    def test_page_needs_the_permission(self):
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(reverse("pilotstats:status")).status_code, 403)
        self.assertNotContains(self.client.get(reverse("pilotstats:leaderboard")), reverse("pilotstats:status"))

    def test_page_and_nav_link_with_the_permission(self):
        AuthUtils.add_permissions_to_user_by_name(["pilotstats.view_status"], self.user)
        self.client.force_login(self.user)
        response = self.client.get(reverse("pilotstats:status"))
        self.assertContains(response, "drain_r2z2")
        self.assertContains(response, "pilotstats_status")
        self.assertContains(self.client.get(reverse("pilotstats:leaderboard")), reverse("pilotstats:status"))

    def test_command_exits_1_on_an_error_and_2_on_warnings_when_strict(self):
        out = StringIO()
        call_command("pilotstats_status", stdout=out)  # warnings only: exit 0
        self.assertIn("drain_r2z2", out.getvalue())
        with self.assertRaises(SystemExit) as strict:
            call_command("pilotstats_status", "--strict", stdout=StringIO())
        self.assertEqual(strict.exception.code, 2)
        TaskRun.objects.create(name="drain_r2z2", last_started=timezone.now(), error_at=timezone.now(),
                               last_error="ConnectionError: refused")
        with self.assertRaises(SystemExit) as failed:
            call_command("pilotstats_status", stdout=StringIO())
        self.assertEqual(failed.exception.code, 1)


class SystemCheckTests(TestCase):
    @override_settings(CELERYBEAT_SCHEDULE=FULL_SCHEDULE)
    def test_quiet_with_the_full_schedule(self):
        self.assertEqual(checks.scheduled_tasks_present(None), [])

    @override_settings(CELERYBEAT_SCHEDULE={"x": {"task": TASKS + "drain_r2z2", "schedule": 60}})
    def test_warns_with_the_missing_names(self):
        (warning,) = checks.scheduled_tasks_present(None)
        self.assertEqual(warning.id, "pilotstats.W002")
        self.assertIn("pull_all_wallet_journals", warning.msg)
        self.assertNotIn("drain_r2z2", warning.msg)

    def test_no_schedule_setting_at_all_warns(self):
        with self.settings():
            from django.conf import settings
            del settings.CELERYBEAT_SCHEDULE
            (warning,) = checks.scheduled_tasks_present(None)
        self.assertEqual(warning.id, "pilotstats.W002")
