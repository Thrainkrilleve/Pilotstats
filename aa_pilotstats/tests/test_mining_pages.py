"""
Mining pages: the leaderboard (roll-up, ranges, sorting, groups, CSV,
opt-out), My Mining (weeks, ores, systems, own data only), the opt-out form,
connecting a character, and the AA Desktop routes.
"""

# Standard Library
import csv
import inspect
import io
import json
import unittest
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

# Django
from django.contrib.messages.storage.fallback import FallbackStorage
from django.test import RequestFactory, TestCase
from django.urls import reverse
from django.utils import timezone

# Alliance Auth
from allianceauth.tests.auth_utils import AuthUtils

from .. import mining, views
from ..app_settings import MINING_SCOPE
from ..models import MiningDay, OrePrice, PilotSettings, SolarSystemName, TypeName
from .test_sources import _own, _pilot, _token

VELDSPAR, MOON_ORE, ICE = 1230, 45490, 16262
SYSTEM, OTHER_SYSTEM = 30000142, 30002187
NOW = datetime(2026, 11, 25, 12, 0, tzinfo=dt_timezone.utc)  # Wednesday; the week starts Nov 23


class MiningTestCase(TestCase):
    def setUp(self):
        TypeName.objects.create(type_id=VELDSPAR, name="Example Veldspar", group_name="Veldspar")
        TypeName.objects.create(type_id=MOON_ORE, name="Example Moon Ore", group_name="Rare Moon Asteroids")
        TypeName.objects.create(type_id=ICE, name="Example Ice", group_name="Ice")
        fetched = timezone.now()
        OrePrice.objects.create(type_id=VELDSPAR, average_price=Decimal("10"), fetched_at=fetched)
        OrePrice.objects.create(type_id=MOON_ORE, average_price=Decimal("100"), fetched_at=fetched)
        OrePrice.objects.create(type_id=ICE, average_price=None, fetched_at=fetched)  # ESI had none
        SolarSystemName.objects.create(system_id=SYSTEM, name="Example System")
        self.user, self.main = _pilot("miner", "Example Miner", 1000000801, corp_id=98000001)
        self.alt = AuthUtils.add_main_character_2(
            AuthUtils.create_user("alt_holder"), "Example Miner Alt", 1000000803, corp_id=98000001,
        )
        from allianceauth.authentication.models import CharacterOwnership

        CharacterOwnership.objects.filter(character=self.alt).delete()
        _own(self.user, self.alt)
        self.other_user, self.other = _pilot("other", "Example Other", 1000000802, corp_id=98000002,
                                             alliance_id=None)

    def mined(self, character, day, quantity, type_id=VELDSPAR, system=SYSTEM):
        return MiningDay.objects.create(character=character, day=day, solar_system_id=system,
                                        type_id=type_id, quantity=quantity)


class LeaderboardTests(MiningTestCase):
    def test_rolls_alts_up_and_values_by_kind(self):
        today = timezone.now().date()
        self.mined(self.main, today, 1000)                     # 10,000 ISK ore
        self.mined(self.alt, today, 50, MOON_ORE)              # 5,000 ISK moon ore
        self.mined(self.alt, today, 7, ICE)                    # no price
        self.mined(self.other, today, 3000)                    # 30,000 ISK ore
        rows = mining.leaderboard("30d")
        self.assertEqual([row["label"] for row in rows], ["Example Other", "Example Miner"])
        miner = rows[1]
        self.assertEqual((miner["units"], miner["isk"], miner["ore"], miner["moon"]),
                         (1057, Decimal("15000"), Decimal("10000"), Decimal("5000")))
        self.assertEqual(miner["unpriced"], 7)
        self.assertEqual({character["name"] for character in miner["characters"]},
                         {"Example Miner", "Example Miner Alt"})

    def test_range_sort_and_opt_out(self):
        today = timezone.now().date()
        self.mined(self.main, today - timedelta(days=20), 5000)
        self.mined(self.other, today, 2000)
        self.assertEqual([row["label"] for row in mining.leaderboard("7d")], ["Example Other"])
        self.assertEqual([row["label"] for row in mining.leaderboard("all", "units")],
                         ["Example Miner", "Example Other"])
        PilotSettings.objects.create(user=self.user, mining_opt_out=True)
        self.assertEqual([row["label"] for row in mining.leaderboard("all")], ["Example Other"])

    def test_groups(self):
        today = timezone.now().date()
        self.mined(self.main, today, 1000)
        self.mined(self.other, today, 1000)
        rows = mining.leaderboard("all")
        by_corp = mining.group_rows(rows, "corporation")
        self.assertEqual([(group["key"], group["pilots"]) for group in by_corp], [(98000001, 1), (98000002, 1)])
        by_alliance = mining.group_rows(rows, "alliance")
        self.assertEqual([(group["known"], group["isk"]) for group in by_alliance],
                         [(True, Decimal("10000")), (False, Decimal("10000"))])


class MyMiningTests(MiningTestCase):
    def test_weeks_ores_and_systems_are_my_own(self):
        self.mined(self.main, NOW.date(), 1000)                                  # this week
        self.mined(self.alt, NOW.date() - timedelta(days=7), 10, MOON_ORE, OTHER_SYSTEM)  # last week
        self.mined(self.main, NOW.date() - timedelta(weeks=20), 999)             # before the 12 weeks
        self.mined(self.other, NOW.date(), 5000)                                 # someone else's
        data = mining.my_mining(self.user, now=NOW)
        self.assertEqual(len(data["weeks"]), mining.MY_WEEKS)
        self.assertEqual((data["weeks"][-1]["isk"], data["weeks"][-1]["ore"]), (Decimal("10000"), Decimal("10000")))
        self.assertEqual((data["weeks"][-2]["isk"], data["weeks"][-2]["moon"]), (Decimal("1000"), Decimal("1000")))
        self.assertEqual((data["units"], data["isk"]), (1010, Decimal("11000")))
        self.assertEqual([ore["name"] for ore in data["ores"]], ["Example Veldspar", "Example Moon Ore"])
        self.assertEqual([place["name"] for place in data["systems"]], ["Example System", str(OTHER_SYSTEM)])


class PageTests(MiningTestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)

    def test_leaderboard_page_groups_and_csv(self):
        self.mined(self.main, timezone.now().date(), 1000)
        page = self.client.get(reverse("pilotstats:mining"))
        self.assertContains(page, "Example Miner")
        self.assertContains(page, 'href="/pilotstats/mining/"', html=False)  # the nav link
        grouped = self.client.get(reverse("pilotstats:mining"), {"group": "corporation"})
        self.assertEqual(grouped.context["groups"][0]["pilots"], 1)
        response = self.client.get(reverse("pilotstats:mining"), {"format": "csv", "range": "all"})
        rows = list(csv.reader(io.StringIO(response.content.decode())))
        self.assertEqual(rows[0][:3], ["Pilot", "Units", "Estimated ISK"])
        self.assertEqual(rows[1][:3], ["Example Miner", "1000", "10000.00"])

    def test_empty_leaderboard(self):
        self.assertContains(self.client.get(reverse("pilotstats:mining")), "No mining in this range yet.")

    def test_my_mining_page(self):
        _token(self.user, self.main, MINING_SCOPE)
        self.mined(self.main, timezone.now().date(), 1000)
        response = self.client.get(reverse("pilotstats:my_mining"))
        self.assertContains(response, "Example Veldspar")
        self.assertContains(response, 'id="pstats-mining-data"')
        self.assertContains(response, "mining_chart.js")
        self.assertEqual([row["connected"] for row in response.context["characters"]], [True, False])

    def test_my_mining_without_data_invites_to_connect(self):
        response = self.client.get(reverse("pilotstats:my_mining"))
        self.assertContains(response, "Connect a character below")
        self.assertNotContains(response, "mining_chart.js")

    def test_opt_out_deletes_and_back_on_keeps_nothing(self):
        self.mined(self.main, timezone.now().date(), 1000)
        response = self.client.post(reverse("pilotstats:mining_settings"), {"mining_opt_out": "on"}, follow=True)
        self.assertContains(response, "the stored mining was deleted")
        self.assertFalse(MiningDay.objects.filter(character=self.main).exists())
        self.client.post(reverse("pilotstats:mining_settings"), {})
        self.assertFalse(PilotSettings.objects.get(user=self.user).mining_opt_out)

    def test_dashboard_widget_has_no_mining(self):
        self.mined(self.main, timezone.now().date(), 1000)
        request = RequestFactory().get("/dashboard/")
        request.user = self.user
        html = views.pilotstats_dashboard(request)
        self.assertNotIn("Mining", html)
        self.assertNotIn("mining", html)


class ConnectTests(MiningTestCase):
    def call(self, token_character_id, user=None):
        request = RequestFactory().get("/pilotstats/mining/connect/")
        request.user = user or self.user
        request.session = {}
        request._messages = FallbackStorage(request)
        view = inspect.unwrap(views.connect_mining)
        token = SimpleNamespace(character_id=token_character_id, character_name="Example Miner")
        with mock.patch.object(views.tasks.pull_mining_ledger, "delay") as pull:
            response = view(request, token)
        return response, pull

    def test_own_character_queues_a_pull(self):
        response, pull = self.call(1000000801)
        self.assertEqual(response.url, reverse("pilotstats:my_mining"))
        pull.assert_called_once_with(1000000801)

    def test_someone_elses_character_is_refused(self):
        _response, pull = self.call(1000000802)
        pull.assert_not_called()

    def test_opted_out_is_not_pulled(self):
        PilotSettings.objects.create(user=self.user, mining_opt_out=True)
        _response, pull = self.call(1000000801)
        pull.assert_not_called()


from .test_desktop import BASE, BRIDGE  # noqa: E402
from .test_desktop_api import DesktopApiTestCase  # noqa: E402


@unittest.skipUnless(BRIDGE, "aa-desktop-bridge is not installed")
class DesktopMiningTests(DesktopApiTestCase):
    def test_board_and_me(self):
        TypeName.objects.create(type_id=VELDSPAR, name="Example Veldspar", group_name="Veldspar")
        OrePrice.objects.create(type_id=VELDSPAR, average_price=Decimal("10"), fetched_at=timezone.now())
        MiningDay.objects.create(character=self.character, day=timezone.now().date(),
                                 solar_system_id=SYSTEM, type_id=VELDSPAR, quantity=100)
        token = self.read_token()
        board = self.api.get(f"{BASE}/mining?range=7d", HTTP_AUTHORIZATION=f"Bearer {token}")
        self.assertEqual(board.status_code, 200)
        body = board.json()
        self.assertEqual((body["range"], body["rows"][0]["units"], body["rows"][0]["isk"]), ("7d", 100, "1000.00"))
        self.assertNotIn("groups", body)
        grouped = self.api.get(f"{BASE}/mining?group=alliance", HTTP_AUTHORIZATION=f"Bearer {token}").json()
        self.assertIn("groups", grouped)
        me = self.api.get(f"{BASE}/mining/me", HTTP_AUTHORIZATION=f"Bearer {token}")
        self.assertEqual(me["Cache-Control"], "no-store")
        data = me.json()
        self.assertEqual((data["units"], data["ores"][0]["name"]), (100, "Example Veldspar"))
        self.assertTrue(data["mining"]["connect_path"].endswith("/mining/connect/"))
        self.assertNotIn("user_id", json.dumps(data))
