"""
Weapon trend on My Stats: week-by-week DPS and hit rate per weapon.
"""

# Standard Library
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from unittest import mock

# Django
from django.test import TestCase
from django.urls import reverse

# Alliance Auth
from allianceauth.authentication.models import CharacterOwnership
from allianceauth.tests.auth_utils import AuthUtils

from .. import trends
from ..models import CombatLogUpload
from ..parsing import PARSE_VERSION, WEAPONS_OTHER

NOW = datetime(2026, 11, 25, 12, 0, tzinfo=dt_timezone.utc)  # a Wednesday; its week starts Nov 23
THIS_WEEK = datetime(2026, 11, 23, 18, 0, tzinfo=dt_timezone.utc)


def weapon(name, damage, hits, misses):
    return {"weapon": name, "damage": damage, "hits": hits, "misses": misses, "max_hit": damage,
            "quality": [["Hits", hits]]}


class WeaponWeeksTests(TestCase):
    def setUp(self):
        self.user = AuthUtils.create_user("pilot")
        self.character = AuthUtils.add_main_character_2(self.user, "Example Pilot", 1000000099, corp_id=2345)
        CharacterOwnership.objects.create(character=self.character, user=self.user, owner_hash="hash-99")

    def session(self, weapons, start=THIS_WEEK, minutes=60, version=PARSE_VERSION):
        return CombatLogUpload.objects.create(
            character=self.character, uploaded_by=self.user, source_filename="s.txt",
            file_hash=f"h{CombatLogUpload.objects.count()}",
            session_started=start, session_ended=start + timedelta(minutes=minutes),
            weapons_out=weapons, parse_version=version,
        )

    def trend(self):
        return trends.weapon_weeks(self.user, now=NOW)

    def test_sums_each_weapon_per_week(self):
        self.session([weapon("Laser", 3600, 8, 2), weapon("Drone", 360, 5, 0)])
        self.session([weapon("Laser", 7200, 2, 8)], start=THIS_WEEK + timedelta(hours=3))
        self.session([weapon("Laser", 1800, 1, 0)], start=THIS_WEEK - timedelta(weeks=2))
        result = self.trend()
        self.assertEqual(len(result["labels"]), trends.WEEKS)
        self.assertEqual(result["labels"][-1], "Nov 23")
        laser, drone = result["weapons"]
        self.assertEqual(laser["weapon"], "Laser")
        self.assertEqual(laser["dps"][-1], 1.5)  # 10,800 damage over two hours
        self.assertEqual(laser["hit_rate"][-1], 50.0)  # 10 hits of 20 shots
        self.assertEqual(laser["dps"][-3], 0.5)
        self.assertIsNone(laser["dps"][-2])  # not fired that week
        self.assertIsNone(laser["hit_rate"][-2])
        self.assertEqual(drone["dps"][-1], 0.1)  # only the hour it flew in
        self.assertEqual(drone["dps"][:-1], [None] * (trends.WEEKS - 1))

    def test_other_is_left_out(self):
        self.session([weapon("Laser", 3600, 1, 0), weapon(WEAPONS_OTHER, 9000, 9, 0)])
        self.assertEqual([row["weapon"] for row in self.trend()["weapons"]], ["Laser"])

    def test_short_sessions_count_for_hit_rate_but_not_dps(self):
        self.session([weapon("Laser", 600, 3, 1)], minutes=5)
        laser = self.trend()["weapons"][0]
        self.assertIsNone(laser["dps"][-1])
        self.assertEqual(laser["hit_rate"][-1], 75.0)

    def test_old_parser_sessions_and_no_weapons(self):
        self.session([], version=1)
        self.assertEqual(self.trend()["weapons"], [])

    def test_only_the_top_weapons(self):
        self.session([weapon(f"Gun {index:02}", 1000 - index, 1, 0) for index in range(14)])
        names = [row["weapon"] for row in self.trend()["weapons"]]
        self.assertEqual(len(names), trends.WEAPONS_SHOWN)
        self.assertEqual(names[0], "Gun 00")


class WeaponTrendPanelTests(TestCase):
    def setUp(self):
        self.user = AuthUtils.create_user("pilot")
        self.character = AuthUtils.add_main_character_2(self.user, "Example Pilot", 1000000099, corp_id=2345)
        CharacterOwnership.objects.create(character=self.character, user=self.user, owner_hash="hash-99")
        self.client.force_login(self.user)

    def page(self):
        with mock.patch("django.utils.timezone.now", return_value=NOW):
            return self.client.get(reverse("pilotstats:my_stats"))

    def test_panel_with_picker_and_data(self):
        CombatLogUpload.objects.create(
            character=self.character, uploaded_by=self.user, source_filename="s.txt", file_hash="h1",
            session_started=THIS_WEEK, session_ended=THIS_WEEK + timedelta(hours=1),
            weapons_out=[weapon("Example Railgun", 3600, 4, 1)], parse_version=PARSE_VERSION,
        )
        response = self.page()
        self.assertContains(response, "Weapon trend")
        self.assertContains(response, '<option value="0">Example Railgun</option>', html=True)
        self.assertContains(response, 'id="pstats-weapon-data"')
        self.assertContains(response, "weapon_trend_chart.js")
        self.assertEqual(response.context["weapon_trend"]["weapons"][0]["dps"][-1], 1.0)

    def test_no_panel_without_weapon_data(self):
        CombatLogUpload.objects.create(
            character=self.character, uploaded_by=self.user, source_filename="s.txt", file_hash="h1",
            session_started=THIS_WEEK, session_ended=THIS_WEEK + timedelta(hours=1), parse_version=1,
        )
        response = self.page()
        self.assertNotContains(response, "Weapon trend")
        self.assertNotContains(response, "weapon_trend_chart.js")
