"""
JSON read and write routes for AA Desktop (desktop.py).

Same skip rule as test_desktop.py: these run only where aa-desktop-bridge
is installed. A member with the read scope and pilotstats.basic_access can
call every read route. Whether a member without basic_access can call the
ones the website leaves open depends on the bridge (see
READS_FOR_SIGNED_IN_MEMBERS).
"""

# Standard Library
import json
import unittest
from datetime import timedelta
from decimal import Decimal

# Django
from django.utils import timezone

# Alliance Auth
from allianceauth.tests.auth_utils import AuthUtils

from .. import trends
from ..models import CombatLogUpload, Payout, PayoutDaily, PilotSettings, TrackedFleet
from ..models import FleetMember
from .test_desktop import BASE, BRIDGE, SCOPE, DesktopTestCase

SCOPE_READ = "desktop.pilotstats.read"


def _walk(value):
    if isinstance(value, dict):
        for key, item in value.items():
            yield key, item
            yield from _walk(item)
    elif isinstance(value, list):
        for item in value:
            yield from _walk(item)


@unittest.skipUnless(BRIDGE, "aa-desktop-bridge is not installed")
class DesktopApiTestCase(DesktopTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from ..desktop import READS_FOR_SIGNED_IN_MEMBERS

        cls.public_reads = READS_FOR_SIGNED_IN_MEMBERS

    def read_token(self, user=None, value=None):
        self._token_n = getattr(self, "_token_n", 0) + 1
        return self.token(
            user=user,
            scope=f"desktop.core {SCOPE_READ}",
            value=value or f"example-read-token-{self._token_n}",
        )

    def member_without_upload_permission(self):
        user = AuthUtils.create_user("desktop_member")
        character = AuthUtils.add_main_character_2(
            user, "Example Member", 1000000088, corp_id=2345, corp_name="Example Corp",
        )
        from allianceauth.authentication.models import CharacterOwnership

        CharacterOwnership.objects.create(
            character=character, user=user, owner_hash="hash-member",
        )
        return user, character

    def session(self, *, user=None, character=None, damage=1000, days_ago=0, activity="",
                payout=None, feed=None, filename="session.txt"):
        user = user or self.user
        character = character or self.character
        now = timezone.now()
        started = now - timedelta(days=days_ago, hours=1)
        # My Stats counts a session in the EVE week it was flown (Monday 00:00 UTC).
        # An hour before "now" is last week during the first hour of Monday, so a
        # current session stays on this side of that boundary. character + log_started
        # is unique, so each one steps forward from Monday 00:01 instead of sharing it.
        if days_ago == 0:
            opened = trends.week_start(now)
            if started < opened:
                started = opened + timedelta(minutes=1 + CombatLogUpload.objects.count())
        ended = started + timedelta(minutes=30)
        return CombatLogUpload.objects.create(
            character=character,
            uploaded_by=user,
            source_filename=filename,
            file_hash=f"hash-{CombatLogUpload.objects.count()}-{filename}",
            session_started=started,
            session_ended=ended,
            log_started=started,
            damage_out=damage,
            damage_in=10,
            activity=activity,
            payout_isk=payout,
            feed=feed or [],
            timeline={"start": started.strftime("%Y-%m-%dT%H:%M:%SZ"), "bucket": 60, "damage_out": [damage]},
            weapons_out=[{
                "weapon": "Mega Pulse Laser II", "damage": damage, "hits": 1, "misses": 0,
                "best": damage, "quality": [["Hits", 1]],
            }],
        )

    def get(self, path, token=None, user=None):
        token = token or self.read_token(user)
        return self.api.get(f"{BASE}/{path}", HTTP_AUTHORIZATION=f"Bearer {token}")

    def put(self, path, payload, token=None):
        token = token or self.read_token()
        return self.api.put(
            f"{BASE}/{path}",
            data=json.dumps(payload),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )


class DesktopReadAuthTests(DesktopApiTestCase):
    def test_no_token_and_a_session_cookie_are_401(self):
        for path in ("leaderboard", "dashboard", "my-stats", "uploads", "events", "fleets", "settings"):
            self.assertEqual(self.api.get(f"{BASE}/{path}").status_code, 401, path)
        self.api.force_login(self.user)
        self.assertEqual(self.api.get(f"{BASE}/leaderboard").status_code, 401)
        self.assertEqual(self.api.put(
            f"{BASE}/settings/privacy",
            data=json.dumps({"hide_from_live_feed": True}),
            content_type="application/json",
        ).status_code, 401)

    def test_the_upload_scope_cannot_read(self):
        token = self.token(scope=f"desktop.core {SCOPE}", value="example-upload-only")
        response = self.get("leaderboard", token=token)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["detail"], "insufficient_scope")
        self.assertEqual(self.get("dashboard", token=token).status_code, 403)

    def test_the_read_scope_cannot_upload_or_delete(self):
        token = self.read_token()
        upload = self.api.post(
            f"{BASE}/upload", {}, HTTP_AUTHORIZATION=f"Bearer {token}",
        )
        self.assertEqual(upload.status_code, 403)
        self.assertEqual(upload.json()["detail"], "insufficient_scope")
        session = self.session()
        deleted = self.api.delete(
            f"{BASE}/uploads/{session.pk}", HTTP_AUTHORIZATION=f"Bearer {token}",
        )
        self.assertEqual(deleted.status_code, 403)
        self.assertEqual(deleted.json()["detail"], "insufficient_scope")
        self.assertTrue(CombatLogUpload.objects.filter(pk=session.pk).exists())

    def test_my_uploads_stays_behind_basic_access(self):
        user, _character = self.member_without_upload_permission()
        response = self.get("uploads", token=self.read_token(user, value="example-member-read"))
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["detail"], "permission_denied")

    def test_signed_in_member_visibility_matches_the_bridge(self):
        """Website reads are any member. The bridge may still require basic_access."""
        user, _character = self.member_without_upload_permission()
        token = self.read_token(user, value="example-member-board")
        response = self.get("leaderboard", token=token)
        if self.public_reads:
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response["Cache-Control"], "no-store")
            self.assertIn("rows", response.json())
            self.assertEqual(self.get("dashboard", token=token).status_code, 200)
            self.assertEqual(self.get("events", token=token).status_code, 200)
        else:
            self.assertEqual(response.status_code, 403)
            self.assertEqual(response.json()["detail"], "permission_denied")


class DesktopLeaderboardTests(DesktopApiTestCase):
    def test_range_activity_and_corp_group(self):
        self.character.corporation_name = "Example Corp"
        self.character.corporation_id = 2345
        self.character.save()
        recent = self.session(damage=5000, days_ago=1, activity=CombatLogUpload.Activity.RATTING)
        self.session(damage=9000, days_ago=40, activity=CombatLogUpload.Activity.MISSION)
        other = AuthUtils.create_user("desktop_corp_other")
        other_character = AuthUtils.add_main_character_2(
            other, "Example Other", 1000000087, corp_id=777, corp_name="Other Corp",
        )
        from allianceauth.authentication.models import CharacterOwnership

        CharacterOwnership.objects.create(
            character=other_character, user=other, owner_hash="hash-other-corp",
        )
        self.session(user=other, character=other_character, damage=50, days_ago=1, filename="other.txt")

        week = self.get("leaderboard?range=7d&activity=ratting").json()
        self.assertEqual(week["range"], "7d")
        self.assertEqual(week["activity"], "ratting")
        self.assertEqual(week["groups"], None)
        self.assertEqual(len(week["rows"]), 1)
        self.assertEqual(week["rows"][0]["damage_out"], 5000)
        self.assertTrue(week["rows"][0]["yours"])
        self.assertEqual(week["rows"][0]["character"]["name"], "Example Pilot")
        self.assertNotIn("user_id", week["rows"][0])

        everyone = self.get("leaderboard?range=all").json()
        self.assertEqual(sum(row["damage_out"] for row in everyone["rows"]), 5000 + 9000 + 50)

        grouped = self.get("leaderboard?range=all&group=corporation").json()
        self.assertIsNone(grouped["rows"])
        labels = {group["label"]: group["pilot_count"] for group in grouped["groups"]}
        self.assertEqual(labels["Example Corp"], 1)
        self.assertEqual(labels["Other Corp"], 1)
        self.assertEqual(recent.activity, CombatLogUpload.Activity.RATTING)

    def test_response_does_not_carry_private_fields(self):
        self.session()
        body = self.get("leaderboard").json()
        keys = {key for key, _value in _walk(body)}
        self.assertNotIn("user_id", keys)
        self.assertNotIn("file_hash", keys)
        self.assertNotIn("email", keys)


class DesktopSummaryTests(DesktopApiTestCase):
    def test_dashboard_and_my_stats_are_the_callers_own(self):
        mine = self.session(damage=4200, payout=Decimal("1000000.00"))
        other = AuthUtils.create_user("desktop_stats_other")
        other_character = AuthUtils.add_main_character_2(other, "Example Other", 1000000086, corp_id=2345)
        from allianceauth.authentication.models import CharacterOwnership

        CharacterOwnership.objects.create(
            character=other_character, user=other, owner_hash="hash-stats-other",
        )
        self.session(user=other, character=other_character, damage=99999, filename="theirs.txt")

        dashboard = self.get("dashboard")
        self.assertEqual(dashboard.status_code, 200)
        self.assertEqual(dashboard["Cache-Control"], "no-store")
        body = dashboard.json()
        self.assertEqual(body["damage_out"], 4200)
        self.assertTrue(body["can_upload"])
        self.assertEqual(body["last_session"]["id"], mine.pk)
        self.assertEqual(body["last_session"]["character"]["name"], "Example Pilot")

        stats = self.get("my-stats").json()
        self.assertEqual(stats["week_count"], 12)
        self.assertEqual(len(stats["weeks"]), 12)
        self.assertEqual(len(stats["chart"]["labels"]), 12)
        self.assertEqual(stats["this_week"]["damage_out"], 4200)
        self.assertEqual(trends.week_start(mine.session_started), trends.week_start(timezone.now()))
        self.assertEqual(stats["records"]["damage"]["id"], mine.pk)
        self.assertEqual(stats["weapons"]["rows"][0]["weapon"], "Mega Pulse Laser II")
        self.assertEqual(stats["weapon_weeks"]["weapons"][0]["weapon"], "Mega Pulse Laser II")
        self.assertEqual(len(stats["weapon_weeks"]["labels"]), 12)
        self.assertNotIn("Example Other", json.dumps(stats))

    def test_uploads_lists_only_the_callers_rows(self):
        mine = self.session(filename="mine.txt")
        other = AuthUtils.create_user("desktop_uploads_other")
        AuthUtils.add_permissions_to_user_by_name(["pilotstats.basic_access"], other)
        other_character = AuthUtils.add_main_character_2(other, "Example Other", 1000000085, corp_id=2345)
        from allianceauth.authentication.models import CharacterOwnership

        CharacterOwnership.objects.create(
            character=other_character, user=other, owner_hash="hash-uploads-other",
        )
        theirs = self.session(user=other, character=other_character, filename="theirs.txt")
        body = self.get("uploads").json()
        ids = [row["id"] for row in body["uploads"]]
        self.assertEqual(ids, [mine.pk])
        self.assertNotIn(theirs.pk, ids)
        self.assertEqual(body["last_session"]["source_filename"], "mine.txt")
        self.assertEqual(body["compare_max"], 4)
        dumped = json.dumps(body)
        self.assertNotIn("file_hash", dumped)
        self.assertNotIn(theirs.file_hash, dumped)


class DesktopSessionTests(DesktopApiTestCase):
    def test_session_detail_shape_and_another_pilots_session(self):
        session = self.session(damage=1500, feed=[{
            "date": "2026-09-14", "ts": "23:14:14", "kind": "damage_out",
            "amount": "1500", "party": "Bewildering Lathe", "quality": "Hits",
        }])
        response = self.get(f"sessions/{session.pk}")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["damage_out"], 1500)
        self.assertEqual(body["timeline"]["damage_out"], [1500])
        self.assertEqual(body["weapons"][0]["weapon"], "Mega Pulse Laser II")
        self.assertEqual(body["feed"][0]["party"], "Bewildering Lathe")
        self.assertTrue(body["can_delete"])
        self.assertNotIn("file_hash", body)

        other = AuthUtils.create_user("desktop_session_other")
        other_character = AuthUtils.add_main_character_2(other, "Example Other", 1000000084, corp_id=2345)
        from allianceauth.authentication.models import CharacterOwnership

        CharacterOwnership.objects.create(
            character=other_character, user=other, owner_hash="hash-session-other",
        )
        theirs = self.session(user=other, character=other_character, filename="theirs.txt")
        seen = self.get(f"sessions/{theirs.pk}").json()
        self.assertEqual(seen["character"]["name"], "Example Other")
        self.assertFalse(seen["can_delete"])
        self.assertEqual(self.get("sessions/999999").status_code, 404)

    def test_compare_requires_two_to_four(self):
        one = self.session(filename="a.txt", damage=100)
        two = self.session(filename="b.txt", damage=300)
        three = self.session(filename="c.txt", damage=200)
        four = self.session(filename="d.txt", damage=50)
        five = self.session(filename="e.txt", damage=10)

        missing = self.get("compare?ids=1")
        self.assertEqual(missing.status_code, 400)
        self.assertEqual(missing.json()["detail"], "need_two_sessions")

        too_many = self.get("compare?ids=" + ",".join(str(row.pk) for row in (one, two, three, four, five)))
        self.assertEqual(too_many.status_code, 400)
        self.assertEqual(too_many.json()["detail"], "too_many_sessions")

        body = self.get(f"compare?ids={one.pk},{two.pk}").json()
        self.assertEqual([row["id"] for row in body["sessions"]], [one.pk, two.pk])
        damage = next(row for row in body["rows"] if row["label"] == "Damage dealt")
        self.assertEqual(damage["values"], [100, 300])
        self.assertEqual(damage["best"], [1])
        self.assertTrue(body["chart"])
        self.assertEqual(body["chart"][0]["series"], 1)


class DesktopEventsAndSettingsTests(DesktopApiTestCase):
    def test_events_hide_opted_out_pilots_and_only_return_own_settings(self):
        self.session(feed=[{
            "date": "2026-11-01", "ts": "12:00:00", "kind": "damage_out",
            "amount": "5", "party": "Own Rat", "quality": "Hits",
        }])
        other = AuthUtils.create_user("desktop_events_other")
        other_character = AuthUtils.add_main_character_2(other, "Example Other", 1000000083, corp_id=2345)
        from allianceauth.authentication.models import CharacterOwnership

        CharacterOwnership.objects.create(
            character=other_character, user=other, owner_hash="hash-events-other",
        )
        self.session(user=other, character=other_character, filename="hidden.txt", feed=[{
            "date": "2026-11-02", "ts": "12:00:00", "kind": "damage_out",
            "amount": "9", "party": "Hidden Rat", "quality": "Hits",
        }])
        PilotSettings.objects.create(user=other, hide_from_live_feed=True, wallet_opt_out=True)

        self.assertEqual(self.get("settings").status_code, 200)
        body = self.get("events").json()
        parties = [row["party"] for row in body["feed"]]
        self.assertIn("Own Rat", parties)
        self.assertNotIn("Hidden Rat", parties)
        self.assertFalse(body["privacy"]["hide_from_live_feed"])
        self.assertFalse(body["privacy"]["wallet_opt_out"])
        self.assertEqual(body["wallet"]["characters"][0]["name"], "Example Pilot")
        self.assertFalse(body["wallet"]["characters"][0]["connected"])
        self.assertTrue(body["wallet"]["connect_path"].endswith("/wallet/connect/"))
        self.assertTrue(body["fleet"]["track_path"].endswith("/fleets/track/"))
        self.assertNotIn("example.com", json.dumps(body["wallet"]))

    def test_privacy_and_wallet_opt_out_touch_only_the_caller(self):
        other = AuthUtils.create_user("desktop_settings_other")
        other_character = AuthUtils.add_main_character_2(other, "Example Other", 1000000082, corp_id=2345)
        from allianceauth.authentication.models import CharacterOwnership

        CharacterOwnership.objects.create(
            character=other_character, user=other, owner_hash="hash-settings-other",
        )
        PilotSettings.objects.create(user=other, hide_from_live_feed=False, wallet_opt_out=False)
        session = self.session(payout=Decimal("2500000.00"))
        PayoutDaily.objects.create(
            character=self.character, day=timezone.now().date(),
            entry_type=Payout.EntryType.BOUNTY_PRIZES, amount=Decimal("2500000.00"),
        )

        hidden = self.put("settings/privacy", {"hide_from_live_feed": True})
        self.assertEqual(hidden.status_code, 200)
        self.assertEqual(hidden["Cache-Control"], "no-store")
        self.assertTrue(hidden.json()["hide_from_live_feed"])
        self.assertFalse(hidden.json()["wallet_data_deleted"])
        self.assertFalse(PilotSettings.objects.get(user=other).hide_from_live_feed)

        opted = self.put("settings/wallet-opt-out", {"wallet_opt_out": True})
        self.assertTrue(opted.json()["wallet_opt_out"])
        self.assertTrue(opted.json()["wallet_data_deleted"])
        self.assertFalse(PayoutDaily.objects.filter(character=self.character).exists())
        session.refresh_from_db()
        self.assertIsNone(session.payout_isk)
        self.assertFalse(PilotSettings.objects.get(user=other).wallet_opt_out)

        self.assertEqual(self.put("settings/privacy", {}).status_code, 422)
        again = self.put("settings/wallet-opt-out", {"wallet_opt_out": True}).json()
        self.assertFalse(again["wallet_data_deleted"])


class DesktopDeleteTests(DesktopApiTestCase):
    def test_delete_is_limited_to_the_callers_own_upload(self):
        mine = self.session(filename="mine.txt")
        other = AuthUtils.create_user("desktop_delete_other")
        AuthUtils.add_permissions_to_user_by_name(["pilotstats.basic_access"], other)
        other_character = AuthUtils.add_main_character_2(other, "Example Other", 1000000081, corp_id=2345)
        from allianceauth.authentication.models import CharacterOwnership

        CharacterOwnership.objects.create(
            character=other_character, user=other, owner_hash="hash-delete-other",
        )
        theirs = self.session(user=other, character=other_character, filename="theirs.txt")

        denied = self.api.delete(
            f"{BASE}/uploads/{mine.pk}",
            HTTP_AUTHORIZATION=f"Bearer {self.read_token()}",
        )
        self.assertEqual(denied.status_code, 403)

        missing_permission = self.token(
            user=self.member_without_upload_permission()[0],
            scope=f"desktop.core {SCOPE}",
            value="example-member-upload-token",
        )
        blocked = self.api.delete(
            f"{BASE}/uploads/{mine.pk}",
            HTTP_AUTHORIZATION=f"Bearer {missing_permission}",
        )
        self.assertEqual(blocked.status_code, 403)
        self.assertEqual(blocked.json()["detail"], "permission_denied")

        not_yours = self.api.delete(
            f"{BASE}/uploads/{theirs.pk}",
            HTTP_AUTHORIZATION=f"Bearer {self.token(value='example-owner-upload')}",
        )
        self.assertEqual(not_yours.status_code, 404)
        self.assertTrue(CombatLogUpload.objects.filter(pk=theirs.pk).exists())

        deleted = self.api.delete(
            f"{BASE}/uploads/{mine.pk}",
            HTTP_AUTHORIZATION=f"Bearer {self.token(value='example-owner-upload-2')}",
        )
        self.assertEqual(deleted.status_code, 200)
        self.assertEqual(deleted.json(), {"deleted": True, "id": mine.pk})
        self.assertFalse(CombatLogUpload.objects.filter(pk=mine.pk).exists())
        self.assertTrue(CombatLogUpload.objects.filter(pk=theirs.pk).exists())


class DesktopFleetTests(DesktopApiTestCase):
    def test_fleet_list_and_battle_report(self):
        start = timezone.now() - timedelta(hours=3)
        fleet = TrackedFleet.objects.create(
            fleet_id=555, boss=self.character, started_by=self.user,
        )
        TrackedFleet.objects.filter(pk=fleet.pk).update(started_at=start)
        fleet.refresh_from_db()
        FleetMember.objects.create(
            fleet=fleet, eve_character_id=self.character.character_id, character=self.character,
            ship_type_id=17738, first_seen=start, last_seen=start + timedelta(hours=1),
        )
        session = self.session(damage=800, filename="fleet.txt")
        flown = start + timedelta(minutes=10)
        CombatLogUpload.objects.filter(pk=session.pk).update(
            session_started=flown,
            session_ended=flown + timedelta(minutes=30),
            log_started=flown,
            timeline={
                "start": flown.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "bucket": 60,
                "damage_out": [800],
            },
        )

        listing = self.get("fleets")
        self.assertEqual(listing.status_code, 200)
        row = listing.json()["fleets"][0]
        self.assertEqual(row["id"], fleet.pk)
        self.assertEqual(row["boss"]["name"], "Example Pilot")
        self.assertTrue(row["is_open"])
        self.assertTrue(row["can_stop"])
        self.assertTrue(row["started_by_you"])
        self.assertNotIn("fleet_id", row)
        self.assertEqual(row["pilots"], 1)
        self.assertEqual(row["summary"]["totals"]["damage_out"], 800)
        self.assertEqual(row["summary"]["with_log"], 1)
        self.assertNotIn("pilots", row["summary"])  # per-pilot rows stay on the fleet route
        body = listing.json()
        self.assertEqual((body["range"], body["group"], body["page"], body["pages"]), ("all", "corporation", 1, 1))
        self.assertEqual(body["totals"]["damage_out"], 800)
        self.assertEqual(body["groups"][0]["damage_out"], 800)
        self.assertFalse(body["capped"])
        self.assertEqual(self.get("fleets?range=7d&group=alliance").json()["group"], "alliance")

        detail = self.get(f"fleets/{fleet.pk}").json()
        self.assertEqual(detail["coverage"]["on_auth"], 1)
        self.assertEqual(detail["report"]["totals"]["damage_out"], 800)
        self.assertEqual(detail["report"]["pilots"][0]["character"]["name"], "Example Pilot")
        self.assertEqual(detail["roster"][0]["session_ids"], [CombatLogUpload.objects.get().pk])
        self.assertNotIn("fleet_id", detail)
        self.assertEqual(self.get("fleets/999999").status_code, 404)

        stranger, _character = self.member_without_upload_permission()
        if self.public_reads:
            seen = self.get(
                f"fleets/{fleet.pk}",
                token=self.read_token(stranger, value="example-stranger-fleet"),
            ).json()
            self.assertFalse(seen["can_stop"])
            self.assertFalse(seen["started_by_you"])
