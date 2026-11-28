"""
Weapon breakdown: per-weapon rows in the parser, re-reading old sessions when
the same file comes in again, the session page panel and My Stats totals.
"""

# Standard Library
from datetime import datetime, timedelta
from unittest import mock

# Django
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

# Alliance Auth
from allianceauth.authentication.models import CharacterOwnership
from allianceauth.tests.auth_utils import AuthUtils

from .. import tasks, trends
from ..models import CombatLogUpload
from ..parsing import PARSE_VERSION, WEAPONS_OTHER, CombatEvent, summarize, weapon_rows
from .test_views import GROWN_LOG, SAMPLE_LOG

T0 = datetime(2026, 11, 27, 20, 15, 0)


def _shot(seconds, weapon, amount=0, quality="Hits"):
    kind = "damage_out" if amount else "miss_out"
    return CombatEvent(
        T0 + timedelta(seconds=seconds), kind, amount, "Example Rat", weapon,
        quality if amount else "Misses",
    )


class WeaponRowsTests(TestCase):
    def test_sums_damage_hits_misses_and_best_hit_per_weapon(self):
        summary = summarize([
            _shot(0, "Mega Pulse Laser II", 1000, "Hits"),
            _shot(5, "Mega Pulse Laser II", 1500, "Wrecks"),
            _shot(10, "Mega Pulse Laser II"),
            _shot(12, "Hammerhead II", 200, "Grazes"),
            CombatEvent(T0, "damage_in", 300, "Example Rat", "", "Hits"),
        ])
        self.assertEqual(summary["weapons_out"], [
            {"weapon": "Mega Pulse Laser II", "damage": 2500, "hits": 2, "misses": 1, "max_hit": 1500,
             "quality": [["Wrecks", 1], ["Hits", 1], ["Misses", 1]]},
            {"weapon": "Hammerhead II", "damage": 200, "hits": 1, "misses": 0, "max_hit": 200,
             "quality": [["Grazes", 1]]},
        ])

    def test_rows_add_up_to_the_session_totals(self):
        events = [_shot(i, f"Weapon {i % 3}", 100 + i) for i in range(30)] + [_shot(40, "Weapon 0")]
        summary = summarize(events)
        rows = summary["weapons_out"]
        self.assertEqual(sum(row["damage"] for row in rows), summary["damage_out"])
        self.assertEqual(sum(row["hits"] + row["misses"] for row in rows), summary["shots_out"])

    def test_past_the_limit_the_smallest_weapons_become_other(self):
        weapons = {
            f"Weapon {n:02d}": {"damage": 100 - n, "hits": 1, "misses": 0, "max_hit": 100 - n,
                                "quality": {"Hits": 1}}
            for n in range(15)
        }
        weapons[WEAPONS_OTHER] = {"damage": 1, "hits": 0, "misses": 2, "max_hit": 0, "quality": {"Misses": 2}}
        rows = weapon_rows(weapons, limit=12)
        self.assertEqual(len(rows), 12)
        self.assertEqual([row["weapon"] for row in rows[:11]], [f"Weapon {n:02d}" for n in range(11)])
        other = rows[-1]
        self.assertEqual(other["weapon"], WEAPONS_OTHER)
        self.assertEqual(other["damage"], sum(100 - n for n in range(11, 15)) + 1)
        self.assertEqual(other["hits"], 4)
        self.assertEqual(other["misses"], 2)
        self.assertEqual(other["quality"], [["Hits", 4], ["Misses", 2]])

    def test_a_line_without_a_weapon_name_goes_to_other_last(self):
        rows = summarize([_shot(0, "", 50), _shot(1, "Small Laser", 10)])["weapons_out"]
        self.assertEqual([row["weapon"] for row in rows], ["Small Laser", WEAPONS_OTHER])

    def test_no_shots_no_rows(self):
        self.assertEqual(summarize([])["weapons_out"], [])


class ReReadTests(TestCase):
    def setUp(self):
        self.user = AuthUtils.create_user("pilot")
        AuthUtils.add_permissions_to_user_by_name(["pilotstats.basic_access"], self.user)
        self.character = AuthUtils.add_main_character_2(self.user, "Example Pilot", 1000000099, corp_id=2345)
        CharacterOwnership.objects.create(character=self.character, user=self.user, owner_hash="hash-99")
        self.client.force_login(self.user)
        patcher = mock.patch.object(tasks.check_session_records, "delay")
        patcher.start()
        self.addCleanup(patcher.stop)

    def upload(self, content=SAMPLE_LOG, user=None):
        if user is not None:
            self.client.force_login(user)
        return self.client.post(
            reverse("pilotstats:upload"),
            {"log_file": SimpleUploadedFile("log.txt", content.encode("utf-8"))},
            HTTP_ACCEPT="application/json",
        )

    def make_old(self):
        """As if the session was read before the weapon breakdown existed."""
        CombatLogUpload.objects.update(parse_version=1, weapons_out=[])

    def test_new_upload_stores_weapons_and_the_current_version(self):
        self.upload()
        session = CombatLogUpload.objects.get()
        self.assertEqual(session.parse_version, PARSE_VERSION)
        self.assertEqual(session.weapons_out[0]["weapon"], "Mega Pulse Laser II")
        self.assertEqual(session.weapons_out[0]["damage"], 1022)

    def test_same_file_again_rereads_an_old_session(self):
        self.upload()
        self.make_old()
        response = self.upload()
        self.assertEqual(response.json()["result"], "updated")
        session = CombatLogUpload.objects.get()
        self.assertEqual(session.parse_version, PARSE_VERSION)
        self.assertEqual(session.weapons_out[0]["damage"], 1022)
        self.assertEqual(session.damage_out, 1022)

    def test_same_file_again_on_a_current_session_is_a_duplicate(self):
        self.upload()
        self.assertEqual(self.upload().json()["result"], "duplicate")

    def test_someone_else_cannot_reread_a_session(self):
        self.upload()
        self.make_old()
        other = AuthUtils.create_user("other")
        AuthUtils.add_permissions_to_user_by_name(["pilotstats.basic_access"], other)
        AuthUtils.add_main_character_2(other, "Example Other", 1000000098, corp_id=2345)
        self.assertEqual(self.upload(user=other).json()["result"], "duplicate")
        self.assertEqual(CombatLogUpload.objects.get().parse_version, 1)

    def test_a_grown_log_also_fills_in_weapons(self):
        self.upload()
        self.make_old()
        self.assertEqual(self.upload(GROWN_LOG).json()["result"], "updated")
        session = CombatLogUpload.objects.get()
        self.assertEqual(session.parse_version, PARSE_VERSION)
        self.assertEqual(session.weapons_out[0]["damage"], 1522)

    def test_characters_json_reports_the_parser_version(self):
        data = self.client.get(reverse("pilotstats:upload_characters")).json()
        self.assertEqual(data["parse_version"], PARSE_VERSION)
        self.assertEqual(data["characters"], ["Example Pilot"])


class WeaponPanelTests(TestCase):
    def setUp(self):
        self.user = AuthUtils.create_user("viewer")
        self.character = AuthUtils.add_main_character_2(self.user, "Example Viewer", 1000000097, corp_id=2345)
        self.client.force_login(self.user)

    def session(self, **fields):
        start = timezone.now() - timedelta(hours=1)
        values = dict(
            character=self.character, uploaded_by=self.user, source_filename="s.txt",
            file_hash=f"h{CombatLogUpload.objects.count()}",
            session_started=start, session_ended=start + timedelta(seconds=100),
            damage_out=1000, parse_version=PARSE_VERSION,
        )
        values.update(fields)
        return CombatLogUpload.objects.create(**values)

    def page(self, session):
        return self.client.get(reverse("pilotstats:session", args=[session.pk]))

    def test_panel_shows_share_dps_hit_rate_and_best_hit(self):
        session = self.session(weapons_out=[
            {"weapon": "Mega Pulse Laser II", "damage": 750, "hits": 3, "misses": 1, "max_hit": 400,
             "quality": [["Wrecks", 1], ["Hits", 2], ["Misses", 1]]},
            {"weapon": "Hammerhead II", "damage": 250, "hits": 5, "misses": 0, "max_hit": 60,
             "quality": [["Hits", 5]]},
        ])
        response = self.page(session)
        self.assertContains(response, "Mega Pulse Laser II")
        self.assertContains(response, "75%")       # share of 1000 damage
        self.assertContains(response, "7.5")       # 750 damage over 100 s
        self.assertContains(response, "25.00%")    # one of four shots wrecked
        self.assertContains(response, "Hammerhead II")

    def test_old_session_explains_how_to_add_weapons(self):
        response = self.page(self.session(parse_version=1))
        self.assertContains(response, "read before weapons were tracked")

    def test_current_session_without_shots(self):
        response = self.page(self.session(damage_out=0))
        self.assertContains(response, "no shots fired")
        self.assertNotContains(response, "read before weapons were tracked")


class MyStatsWeaponsTests(TestCase):
    def setUp(self):
        self.user = AuthUtils.create_user("pilot")
        self.character = AuthUtils.add_main_character_2(self.user, "Example Pilot", 1000000099, corp_id=2345)
        CharacterOwnership.objects.create(character=self.character, user=self.user, owner_hash="hash-99")

    def session(self, weapons, version=PARSE_VERSION, days_ago=1):
        start = timezone.now() - timedelta(days=days_ago)
        return CombatLogUpload.objects.create(
            character=self.character, uploaded_by=self.user, source_filename="s.txt",
            file_hash=f"h{CombatLogUpload.objects.count()}",
            session_started=start, session_ended=start + timedelta(hours=1),
            weapons_out=weapons, parse_version=version,
        )

    @staticmethod
    def weapon(name, damage, hits, misses):
        return {"weapon": name, "damage": damage, "hits": hits, "misses": misses, "max_hit": damage,
                "quality": [["Hits", hits]]}

    def test_sums_weapons_over_sessions_and_counts_old_ones(self):
        self.session([self.weapon("Laser", 1000, 8, 2), self.weapon("Drone", 300, 10, 0)])
        self.session([self.weapon("Laser", 500, 2, 8)])
        self.session([], version=1)
        self.session([self.weapon("Laser", 9999, 1, 0)], days_ago=200)  # outside the window
        result = trends.weapons(self.user)
        self.assertEqual(result["counted"], 2)
        self.assertEqual(result["missing"], 1)
        laser, drone = result["rows"]
        self.assertEqual((laser["weapon"], laser["damage"], laser["sessions"]), ("Laser", 1500, 2))
        self.assertEqual(laser["hit_rate"], 50)
        self.assertEqual(drone["damage"], 300)

    def test_my_stats_page_shows_the_table(self):
        self.session([self.weapon("Laser", 1000, 8, 2)])
        self.session([], version=1)
        self.client.force_login(self.user)
        response = self.client.get(reverse("pilotstats:my_stats"))
        self.assertContains(response, "Your weapons")
        self.assertContains(response, "Laser")
        self.assertContains(response, "1 older session has no weapon breakdown yet")
