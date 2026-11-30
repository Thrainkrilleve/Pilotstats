"""
Mining ledger: storing ESI's ledger, who is read (scope, ownership,
opt-out), ore prices, ore kinds, solar system names, the pull tasks, and the
Status page check.
"""

# Standard Library
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

# Alliance Auth
from allianceauth.authentication.models import CharacterOwnership

# Django
from django.test import TestCase, override_settings
from django.utils import timezone

from esi.exceptions import HTTPServerError

from .. import mining, status, tasks
from ..app_settings import MINING_SCOPE, WALLET_SCOPE
from ..models import MiningDay, OrePrice, PilotSettings, SolarSystemName, TaskRun, TypeName
from .test_sources import _pilot, _token
from .test_status import FULL_SCHEDULE, check_named

TODAY = date(2026, 11, 28)
VELDSPAR, MOON_ORE, ICE, GAS = 1230, 45490, 16262, 25268
SYSTEM, OTHER_SYSTEM = 30000142, 30002187


def row(day, quantity, type_id=VELDSPAR, system=SYSTEM):
    return SimpleNamespace(date=day, quantity=quantity, solar_system_id=system, type_id=type_id)


class KindTests(TestCase):
    def test_kinds_from_group_names(self):
        self.assertEqual(mining.kind_of("Veldspar"), mining.KIND_ORE)
        self.assertEqual(mining.kind_of("Rare Moon Asteroids"), mining.KIND_MOON)
        self.assertEqual(mining.kind_of("Ice"), mining.KIND_ICE)
        self.assertEqual(mining.kind_of("Harvestable Cloud"), mining.KIND_GAS)
        self.assertEqual(mining.kind_of(""), mining.KIND_UNKNOWN)

    def test_kinds_use_the_cached_type_names(self):
        TypeName.objects.create(type_id=MOON_ORE, name="Example Moon Ore", group_name="Common Moon Asteroids")
        self.assertEqual(mining.kinds([MOON_ORE, VELDSPAR]), {MOON_ORE: mining.KIND_MOON, VELDSPAR: mining.KIND_UNKNOWN})


class LedgerTests(TestCase):
    def setUp(self):
        self.user, self.character = _pilot("miner", "Example Miner", 1000000801)

    def test_stores_and_overwrites_a_growing_day(self):
        self.assertEqual(mining.store_ledger(self.character, [row(TODAY, 1000), row(TODAY, 50, ICE)]), 2)
        self.assertEqual(mining.store_ledger(self.character, [row(TODAY, 1500), row(TODAY, 50, ICE)]), 1)
        self.assertEqual(MiningDay.objects.get(type_id=VELDSPAR).quantity, 1500)  # replaced, not added
        self.assertEqual(mining.store_ledger(self.character, [row(TODAY, 1500), row(TODAY, 50, ICE)]), 0)

    def test_days_esi_no_longer_reports_are_kept(self):
        old = TODAY - timedelta(days=31)
        mining.store_ledger(self.character, [row(old, 700)])
        mining.store_ledger(self.character, [row(TODAY, 100)])
        self.assertEqual(MiningDay.objects.get(day=old).quantity, 700)

    def test_same_key_twice_in_one_response_is_summed_and_string_dates_work(self):
        mining.store_ledger(self.character, [row("2026-11-28", 10), row(TODAY, 5), row(TODAY, 7, system=OTHER_SYSTEM)])
        self.assertEqual(MiningDay.objects.get(solar_system_id=SYSTEM).quantity, 15)
        self.assertEqual(MiningDay.objects.count(), 2)

    def test_dict_rows_and_incomplete_rows(self):
        stored = mining.store_ledger(self.character, [
            {"date": TODAY, "quantity": 3, "solar_system_id": SYSTEM, "type_id": GAS},
            {"date": TODAY, "quantity": 3, "solar_system_id": None, "type_id": GAS},
        ])
        self.assertEqual(stored, 1)


class WhoIsReadTests(TestCase):
    def setUp(self):
        self.user, self.character = _pilot("miner", "Example Miner", 1000000801)

    def test_needs_the_mining_scope_on_an_owned_character(self):
        self.assertEqual(mining.character_ids(), [])
        _token(self.user, self.character, WALLET_SCOPE)
        self.assertEqual(mining.character_ids(), [])
        _token(self.user, self.character, MINING_SCOPE)
        self.assertEqual(mining.character_ids(), [1000000801])
        self.assertTrue(mining.tracked(self.character))

    def test_a_character_nobody_owns_does_not_count(self):
        _token(self.user, self.character, MINING_SCOPE)
        CharacterOwnership.objects.filter(character=self.character).delete()
        self.assertEqual(mining.character_ids(), [])
        self.assertFalse(mining.tracked(self.character))

    def test_opt_out(self):
        _token(self.user, self.character, MINING_SCOPE)
        mining.store_ledger(self.character, [row(TODAY, 100)])
        PilotSettings.objects.create(user=self.user, mining_opt_out=True)
        self.assertEqual(mining.character_ids(), [])
        self.assertFalse(mining.tracked(self.character))
        mining.delete_mining_data(self.user)
        self.assertFalse(MiningDay.objects.exists())


class PriceTests(TestCase):
    def setUp(self):
        self.user, self.character = _pilot("miner", "Example Miner", 1000000801)
        self.now = timezone.now()

    def test_stale_only_with_mining_and_old_or_missing_prices(self):
        self.assertFalse(mining.prices_stale(self.now))  # nothing mined, nothing to price
        mining.store_ledger(self.character, [row(TODAY, 100), row(TODAY, 5, ICE)])
        self.assertTrue(mining.prices_stale(self.now))
        mining.store_prices([
            SimpleNamespace(type_id=VELDSPAR, average_price=12.3456, adjusted_price=11.0),
            SimpleNamespace(type_id=99999, average_price=1.0, adjusted_price=1.0),  # never mined: not kept
        ], now=self.now)
        self.assertEqual(set(OrePrice.objects.values_list("type_id", flat=True)), {VELDSPAR, ICE})
        self.assertIsNone(OrePrice.objects.get(type_id=ICE).average_price)  # ESI had no price
        self.assertEqual(mining.prices([VELDSPAR, ICE]), {VELDSPAR: Decimal("12.35")})
        self.assertFalse(mining.prices_stale(self.now + timedelta(hours=1)))
        self.assertTrue(mining.prices_stale(self.now + timedelta(hours=24)))
        mining.store_ledger(self.character, [row(TODAY, 1, GAS)])
        self.assertTrue(mining.prices_stale(self.now + timedelta(hours=1)))  # a new ore has no price


class SystemNameTests(TestCase):
    def test_store_and_missing(self):
        self.assertEqual(mining.missing_system_names([SYSTEM, OTHER_SYSTEM]), [SYSTEM, OTHER_SYSTEM])
        mining.store_system_names([SimpleNamespace(id=SYSTEM, name="Example System", category="solar_system")])
        self.assertEqual(mining.missing_system_names([SYSTEM, OTHER_SYSTEM]), [OTHER_SYSTEM])
        self.assertEqual(mining.system_names([SYSTEM]), {SYSTEM: "Example System"})


class TaskTests(TestCase):
    def setUp(self):
        self.user, self.character = _pilot("miner", "Example Miner", 1000000801)
        self.token = _token(self.user, self.character, MINING_SCOPE)

    def test_pull_stores_and_looks_up_names(self):
        with mock.patch.object(tasks.Token, "get_token", return_value=self.token), \
                mock.patch.object(tasks.providers, "mining_ledger", return_value=[row(TODAY, 100)]), \
                mock.patch.object(tasks.resolve_type_names, "delay") as type_names, \
                mock.patch.object(tasks.resolve_system_names, "delay") as system_names, \
                mock.patch.object(tasks.price_new_ores, "delay") as price_new:
            tasks.pull_mining_ledger(1000000801)
        self.assertEqual(MiningDay.objects.get().quantity, 100)
        type_names.assert_called_once_with([VELDSPAR])
        system_names.assert_called_once_with([SYSTEM])
        price_new.assert_called_once_with()  # a first pull doesn't wait an hour for prices

    def test_pull_with_every_ore_priced_fetches_no_prices(self):
        mining.store_ledger(self.character, [row(TODAY, 50)])
        mining.store_prices([SimpleNamespace(type_id=VELDSPAR, average_price=1.0, adjusted_price=1.0)])
        with mock.patch.object(tasks.Token, "get_token", return_value=self.token), \
                mock.patch.object(tasks.providers, "mining_ledger", return_value=[row(TODAY, 100)]), \
                mock.patch.object(tasks.resolve_type_names, "delay"), \
                mock.patch.object(tasks.resolve_system_names, "delay"), \
                mock.patch.object(tasks.price_new_ores, "delay") as price_new:
            tasks.pull_mining_ledger(1000000801)
        price_new.assert_not_called()

    def test_price_new_ores_fetches_once_while_locked(self):
        from django.core.cache import cache

        cache.delete(tasks.ORE_PRICE_LOCK)
        mining.store_ledger(self.character, [row(TODAY, 100)])
        with mock.patch.object(tasks.providers, "market_prices", return_value=[]) as fetched:
            tasks.price_new_ores()
            mining.store_ledger(self.character, [row(TODAY, 5, GAS)])  # another new ore within 5 minutes
            tasks.price_new_ores()
        fetched.assert_called_once()
        self.assertTrue(OrePrice.objects.filter(type_id=VELDSPAR, average_price__isnull=True).exists())
        cache.delete(tasks.ORE_PRICE_LOCK)
        with mock.patch.object(tasks.providers, "market_prices", return_value=[]) as fetched:
            tasks.price_new_ores()
        fetched.assert_called_once()
        with mock.patch.object(tasks.providers, "market_prices") as fetched:
            cache.delete(tasks.ORE_PRICE_LOCK)
            tasks.price_new_ores()  # every mined ore has a price row now: nothing to do
        fetched.assert_not_called()
        cache.delete(tasks.ORE_PRICE_LOCK)

    def test_pull_skips_opted_out_and_unowned(self):
        PilotSettings.objects.create(user=self.user, mining_opt_out=True)
        with mock.patch.object(tasks.providers, "mining_ledger") as ledger:
            tasks.pull_mining_ledger(1000000801)
            tasks.pull_mining_ledger(1000009999)  # not on Auth
        ledger.assert_not_called()

    def test_pull_all_queues_each_character_and_refreshes_stale_prices(self):
        mining.store_ledger(self.character, [row(TODAY, 100)])
        with mock.patch.object(tasks.pull_mining_ledger, "apply_async") as queued, \
                mock.patch.object(tasks.providers, "market_prices",
                                  return_value=[SimpleNamespace(type_id=VELDSPAR, average_price=10.0,
                                                                adjusted_price=9.0)]) as prices:
            tasks.pull_all_mining_ledgers()
            tasks.pull_all_mining_ledgers()  # fresh now: no second price call
        queued.assert_called_with(args=[1000000801], countdown=0)
        prices.assert_called_once()
        self.assertEqual(OrePrice.objects.get().average_price, Decimal("10.00"))
        self.assertIsNotNone(TaskRun.objects.get(name="pull_all_mining_ledgers").last_success)

    def test_price_errors_are_noted_and_keep_old_prices(self):
        mining.store_ledger(self.character, [row(TODAY, 100)])
        with mock.patch.object(tasks.pull_mining_ledger, "apply_async"), \
                mock.patch.object(tasks.providers, "market_prices",
                                  side_effect=HTTPServerError(503, {}, b"busy")):
            tasks.pull_all_mining_ledgers()
        run = TaskRun.objects.get(name="pull_all_mining_ledgers")
        self.assertTrue(run.failing)
        self.assertIn("HTTPServerError", run.last_error)

    def test_system_names_task(self):
        with mock.patch.object(tasks.providers, "universe_names",
                               return_value=[SimpleNamespace(id=SYSTEM, name="Example System",
                                                             category="solar_system")]) as names:
            tasks.resolve_system_names([SYSTEM])
            tasks.resolve_system_names([SYSTEM])  # known now: no call
        names.assert_called_once_with([SYSTEM])
        self.assertTrue(SolarSystemName.objects.filter(name="Example System").exists())


@override_settings(CELERYBEAT_SCHEDULE=FULL_SCHEDULE)
class MiningStatusTests(TestCase):
    def test_no_miners_is_info(self):
        self.assertEqual(check_named(status.checks(), "Mining").level, "info")

    @override_settings(CELERYBEAT_SCHEDULE={})
    def test_unscheduled_is_info_until_someone_connects(self):
        self.assertEqual(check_named(status.checks(), "pull_all_mining_ledgers").level, "info")
        user, character = _pilot("miner", "Example Miner", 1000000801)
        _token(user, character, MINING_SCOPE)
        self.assertEqual(check_named(status.checks(), "pull_all_mining_ledgers").level, "warning")

    def test_connected_miners(self):
        user, character = _pilot("miner", "Example Miner", 1000000801)
        _token(user, character, MINING_SCOPE)
        mining.store_ledger(character, [row(TODAY, 100)])
        check = check_named(status.checks(), "Mining")
        self.assertEqual((check.level, check.summary), ("ok", "1 character(s) connected"))
        self.assertIn("Newest mining day 2026-11-28", check.detail)
        self.assertIn("No ore prices yet", check.detail)
        mining.store_prices([SimpleNamespace(type_id=VELDSPAR, average_price=1.0, adjusted_price=1.0)],
                            now=timezone.now() - timedelta(days=4))
        self.assertEqual(check_named(status.checks(), "Mining").level, "warning")
