"""
Fleet history: per-fleet summaries (cached for ended fleets), totals and the
corporation / alliance table on the Fleets page, its CSV, and paging.
"""

# Standard Library
import csv
import io
from datetime import timedelta
from unittest import mock

# Django
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

# Alliance Auth
from allianceauth.authentication.models import CharacterOwnership
from allianceauth.tests.auth_utils import AuthUtils

from .. import app_settings, fleets, leaderboard, views
from ..models import CombatLogUpload, FleetMember, TrackedFleet

LOCMEM = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "fleet-history"}}


@override_settings(CACHES=LOCMEM)
class FleetHistoryTestCase(TestCase):
    def setUp(self):
        for module in (app_settings, leaderboard):  # dev settings turn caching off
            patcher = mock.patch.object(module, "LEADERBOARD_CACHE_SECONDS", 300)
            patcher.start()
            self.addCleanup(patcher.stop)
        cache.clear()  # the database reuses fleet ids from test to test
        self.base = timezone.now().replace(microsecond=0) - timedelta(days=1)
        self.boss_user, self.boss = self.person("Example Boss", 1000000601)
        self.client.force_login(self.boss_user)

    def at(self, minutes, days_ago=0):
        return self.base - timedelta(days=days_ago) + timedelta(minutes=minutes)

    def person(self, name, character_id, corp_id=2345, corp_name="Example Corp", alliance_id=None, alliance_name=""):
        user = AuthUtils.create_user(name.lower().replace(" ", "_"))
        character = AuthUtils.add_main_character_2(
            user, name, character_id, corp_id=corp_id, corp_name=corp_name,
            alliance_id=alliance_id, alliance_name=alliance_name,
        )
        CharacterOwnership.objects.create(character=character, user=user, owner_hash=f"hash-{character_id}")
        return user, character

    def fleet(self, days_ago=0, minutes=60, open_=False):
        fleet = TrackedFleet.objects.create(fleet_id=500 + TrackedFleet.objects.count(), boss=self.boss,
                                            started_by=self.boss_user)
        TrackedFleet.objects.filter(pk=fleet.pk).update(
            started_at=self.at(0, days_ago), ended_at=None if open_ else self.at(minutes, days_ago),
            last_polled_at=self.at(minutes, days_ago),
        )
        fleet.refresh_from_db()
        return fleet

    def flew(self, fleet, person, damage, reps=0, days_ago=0, minutes=60):
        user, character = person
        FleetMember.objects.create(
            fleet=fleet, eve_character_id=character.character_id, character=character,
            ship_type_id=17738, first_seen=self.at(0, days_ago), last_seen=self.at(minutes, days_ago),
        )
        CombatLogUpload.objects.create(
            character=character, uploaded_by=user, source_filename="s.txt",
            file_hash=f"h{CombatLogUpload.objects.count()}",
            session_started=self.at(0, days_ago), session_ended=self.at(minutes, days_ago),
            damage_out=damage, reps_given_total=reps, timeline={},
        )


class SummaryTests(FleetHistoryTestCase):
    def test_summary_matches_the_battle_report(self):
        fleet = self.fleet()
        self.flew(fleet, self.person("Example One", 1000000701), damage=3000, reps=500)
        self.flew(fleet, self.person("Example Two", 1000000702, corp_id=3456, corp_name="Example Other Corp"), 1000)
        FleetMember.objects.create(fleet=fleet, eve_character_id=2000000001, ship_type_id=17738,
                                   first_seen=self.at(0), last_seen=self.at(10))  # not on Auth
        item = fleets.summary(fleet)
        report = fleets.battle_report(fleet)
        self.assertEqual(item["totals"], report.totals)
        self.assertEqual((item["pilots_seen"], item["on_auth"], item["with_log"]), (3, 2, 2))
        self.assertEqual(item["duration_seconds"], 3600)
        self.assertAlmostEqual(item["dps"], report.dps)
        one = next(pilot for pilot in item["pilots"] if pilot["name"] == "Example One")
        self.assertEqual((one["corporation_name"], one["damage_out"], one["remote_rep_out"]),
                         ("Example Corp", 3000, 500))

    def test_ended_fleets_are_cached_until_an_upload(self):
        fleet = self.fleet()
        person = self.person("Example One", 1000000701)
        self.flew(fleet, person, damage=3000)
        self.assertEqual(fleets.summary(fleet)["totals"]["damage_out"], 3000)
        with mock.patch.object(fleets, "battle_report", side_effect=AssertionError("not cached")):
            self.assertEqual(fleets.summary(fleet)["totals"]["damage_out"], 3000)
        with self.captureOnCommitCallbacks(execute=True):
            CombatLogUpload.objects.create(
                character=person[1], uploaded_by=person[0], source_filename="late.txt", file_hash="late",
                session_started=self.at(30), session_ended=self.at(50), damage_out=200, timeline={},
            )
        self.assertEqual(fleets.summary(fleet)["totals"]["damage_out"], 3200)

    def test_no_caching_when_turned_off(self):
        fleet = self.fleet()
        fleets.summary(fleet)
        with mock.patch.object(app_settings, "LEADERBOARD_CACHE_SECONDS", 0),                 mock.patch.object(fleets, "_build_summary", wraps=fleets._build_summary) as build:
            fleets.summary(fleet)
        build.assert_called_once()

    def test_open_fleets_are_never_cached(self):
        fleet = self.fleet(open_=True)
        self.flew(fleet, self.person("Example One", 1000000701), damage=3000)
        fleets.summary(fleet)
        with mock.patch.object(fleets, "_build_summary", wraps=fleets._build_summary) as build:
            fleets.summary(fleet)
        build.assert_called_once()


class GroupTests(FleetHistoryTestCase):
    def setUp(self):
        super().setUp()
        self.one = self.person("Example One", 1000000701, alliance_id=99000001, alliance_name="Example Alliance")
        self.two = self.person("Example Two", 1000000702, alliance_id=99000001, alliance_name="Example Alliance")
        self.three = self.person("Example Three", 1000000703, corp_id=3456, corp_name="Example Other Corp")
        first, second = self.fleet(), self.fleet(days_ago=2)
        self.flew(first, self.one, damage=3000, reps=100)
        self.flew(first, self.three, damage=1000)
        self.flew(second, self.one, damage=500, days_ago=2)
        self.flew(second, self.two, damage=500, days_ago=2)
        self.summaries = [fleets.summary(first), fleets.summary(second)]

    def test_by_corporation(self):
        groups = fleets.history_groups(self.summaries, by="corporation")
        self.assertEqual([group["label"] for group in groups], ["Example Corp", "Example Other Corp"])
        corp = groups[0]
        self.assertEqual((corp["fleets"], corp["pilots"], corp["damage_out"], corp["remote_rep_out"]),
                         (2, 2, 4000, 100))
        self.assertEqual(corp["share"], 80)

    def test_by_alliance_puts_no_alliance_last(self):
        groups = fleets.history_groups(self.summaries, by="alliance")
        self.assertEqual([(group["label"], group["known"]) for group in groups],
                         [("Example Alliance", True), ("", False)])
        self.assertEqual(groups[1]["damage_out"], 1000)

    def test_totals(self):
        totals = fleets.history_totals(self.summaries)
        self.assertEqual((totals["fleets"], totals["with_log"], totals["damage_out"]), (2, 4, 5000))


class FleetPageTests(FleetHistoryTestCase):
    def test_page_shows_totals_groups_and_columns(self):
        fleet = self.fleet()
        self.flew(fleet, self.person("Example One", 1000000701), damage=3600)
        response = self.client.get(reverse("pilotstats:fleets"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "In-fleet totals")
        self.assertContains(response, "Example Corp")
        self.assertContains(response, "1h 00m")
        self.assertContains(response, "1/1")  # logs of pilots on Auth
        self.assertEqual(response.context["totals"]["damage_out"], 3600)
        self.assertEqual(response.context["fleets"][0].summary["dps"], 1.0)

    def test_range_filters_by_fleet_start(self):
        self.fleet()
        self.fleet(days_ago=10)
        self.fleet(days_ago=40)
        counts = {
            key: self.client.get(reverse("pilotstats:fleets"), {"range": key}).context["totals"]["fleets"]
            for key in ("7d", "30d", "all", "bogus")
        }
        self.assertEqual(counts, {"7d": 1, "30d": 2, "all": 3, "bogus": 2})

    def test_alliance_toggle(self):
        fleet = self.fleet()
        self.flew(fleet, self.person("Example One", 1000000701, alliance_id=99000001, alliance_name="Example Alliance"),
                  damage=100)
        response = self.client.get(reverse("pilotstats:fleets"), {"group": "alliance"})
        self.assertEqual(response.context["group"], "alliance")
        self.assertContains(response, "Example Alliance")

    def test_pages(self):
        for _index in range(views.FLEETS_PER_PAGE + 2):
            self.fleet()
        first = self.client.get(reverse("pilotstats:fleets"))
        self.assertEqual(len(first.context["fleets"]), views.FLEETS_PER_PAGE)
        self.assertContains(first, "Page 1 of 2")
        second = self.client.get(reverse("pilotstats:fleets"), {"page": 2})
        self.assertEqual(len(second.context["fleets"]), 2)
        self.assertEqual(second.context["totals"]["fleets"], views.FLEETS_PER_PAGE + 2)

    def test_the_cap_is_noted(self):
        for _index in range(3):
            self.fleet()
        with mock.patch.object(fleets, "HISTORY_GROUP_CAP", 2):
            response = self.client.get(reverse("pilotstats:fleets"))
        self.assertTrue(response.context["capped"])
        self.assertEqual(response.context["totals"]["fleets"], 2)
        self.assertContains(response, "Totals cover the newest 2 fleets")

    def test_csv(self):
        fleet = self.fleet()
        self.flew(fleet, self.person("Example One", 1000000701), damage=3600, reps=50)
        response = self.client.get(reverse("pilotstats:fleets"), {"format": "csv", "range": "all"})
        self.assertEqual(response["Content-Type"], "text/csv; charset=utf-8")
        self.assertIn("pilotstats-fleets-all.csv", response["Content-Disposition"])
        rows = list(csv.reader(io.StringIO(response.content.decode())))
        self.assertEqual(rows[0][:3], ["Fleet", "Boss", "Started (UTC)"])
        self.assertEqual(rows[1][1], "Example Boss")
        self.assertEqual(rows[1][4:], ["60", "1", "1", "3600", "0", "50", "0", "1.0"])

    def test_empty_range(self):
        self.fleet(days_ago=40)
        response = self.client.get(reverse("pilotstats:fleets"), {"range": "7d"})
        self.assertContains(response, "No fleets tracked in this range.")
        self.assertNotContains(response, "In-fleet totals")
