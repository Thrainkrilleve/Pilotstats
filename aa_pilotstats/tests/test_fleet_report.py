"""
Fleet battle report: members' logs clipped to their own time in fleet,
relogs, sessions without a timeline, the combined chart, and the fleet page.
"""

# Standard Library
import json
import re
from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import Decimal

# Django
from django.test import TestCase
from django.urls import reverse

# Alliance Auth
from allianceauth.tests.auth_utils import AuthUtils

from .. import fleets
from ..models import CombatLogUpload, FleetMember, TrackedFleet, TypeName

T0 = datetime(2026, 11, 20, 20, 0, tzinfo=dt_timezone.utc)


def at(minutes):
    return T0 + timedelta(minutes=minutes)


def timeline(start_minute, per_bucket, bucket=60, kind="damage_out"):
    """A session timeline from ``at(start_minute)`` with *per_bucket* in every bucket."""
    series = {name: [0] * len(per_bucket) for name in fleets.REPORT_SERIES}
    series[kind] = list(per_bucket)
    return {"start": at(start_minute).strftime("%Y-%m-%dT%H:%M:%SZ"), "bucket": bucket, **series}


class FleetReportTestCase(TestCase):
    def setUp(self):
        self.boss_user = AuthUtils.create_user("boss")
        self.boss = AuthUtils.add_main_character_2(self.boss_user, "Example Boss", 1000000601, corp_id=2345)
        self.fleet = TrackedFleet.objects.create(fleet_id=555, boss=self.boss, started_by=self.boss_user)
        TrackedFleet.objects.filter(pk=self.fleet.pk).update(started_at=at(0), ended_at=at(60))
        self.fleet.refresh_from_db()
        self.pilots = {}

    def pilot(self, name, character_id, first, last, hull=17738):
        if name not in self.pilots:
            user = AuthUtils.create_user(name.lower().replace(" ", "_"))
            character = AuthUtils.add_main_character_2(user, name, character_id, corp_id=2345)
            self.pilots[name] = (user, character)
        user, character = self.pilots[name]
        FleetMember.objects.create(
            fleet=self.fleet, eve_character_id=character_id, character=character,
            ship_type_id=hull, first_seen=at(first), last_seen=at(last),
        )
        return user, character

    def session(self, name, start, end, **fields):
        user, character = self.pilots[name]
        values = dict(
            character=character, uploaded_by=user, source_filename="s.txt",
            file_hash=f"h{CombatLogUpload.objects.count()}",
            session_started=at(start), session_ended=at(end),
        )
        values.update(fields)
        return CombatLogUpload.objects.create(**values)


class ClippingTests(FleetReportTestCase):
    def test_only_the_time_in_fleet_counts(self):
        self.pilot("Example Late", 1000000701, first=10, last=20)
        # 30 minutes of 100 damage a minute, 20:00-20:30; the pilot was in fleet 20:10-20:20.
        self.session("Example Late", 0, 30, damage_out=3000, timeline=timeline(0, [100] * 30))
        report = fleets.battle_report(self.fleet)
        pilot = report.pilots[0]
        # Buckets overlapping 20:09-20:21 (a minute of slack either side): 20:09 ... 20:20.
        self.assertEqual(pilot.totals["damage_out"], 1200)
        self.assertEqual(pilot.seconds, 10 * 60)  # logged while in fleet, 20:10-20:20
        self.assertAlmostEqual(pilot.dps, 1200 / 600)
        self.assertFalse(pilot.whole_session)
        self.assertEqual(report.totals["damage_out"], 1200)

    def test_a_relog_counts_both_sessions(self):
        self.pilot("Example Relog", 1000000702, first=0, last=40)
        self.session("Example Relog", 0, 15, damage_out=1500, timeline=timeline(0, [100] * 15))
        self.session("Example Relog", 20, 40, damage_out=4000, timeline=timeline(20, [200] * 20))
        cover = fleets.coverage(self.fleet)
        self.assertEqual(len(cover.rows[0]["sessions"]), 2)
        self.assertEqual(cover.with_log, 1)
        report = fleets.battle_report(self.fleet, cover)
        self.assertEqual(report.pilots[0].totals["damage_out"], 5500)

    def test_a_session_without_a_timeline_counts_whole(self):
        self.pilot("Example Old", 1000000703, first=10, last=20)
        self.session("Example Old", 0, 30, damage_out=3000, damage_in=50, reps_received_total=70, timeline={})
        pilot = fleets.battle_report(self.fleet).pilots[0]
        self.assertTrue(pilot.whole_session)
        self.assertEqual(pilot.totals, {"damage_out": 3000, "damage_in": 50, "remote_rep_in": 70, "remote_rep_out": 0})
        self.assertEqual(pilot.seconds, 30 * 60)

    def test_shares_add_up_and_pilots_sort_by_damage(self):
        self.pilot("Example Small", 1000000704, first=0, last=60)
        self.pilot("Example Big", 1000000705, first=0, last=60)
        self.session("Example Small", 0, 10, damage_out=1000, timeline=timeline(0, [100] * 10))
        self.session("Example Big", 0, 10, damage_out=3000, timeline=timeline(0, [300] * 10))
        report = fleets.battle_report(self.fleet)
        self.assertEqual([p.character.character_name for p in report.pilots], ["Example Big", "Example Small"])
        self.assertEqual([p.share for p in report.pilots], [75.0, 25.0])

    def test_session_isk_per_hour_is_the_session_figure(self):
        self.pilot("Example Ratter", 1000000706, first=10, last=20)
        self.session("Example Ratter", 0, 30, payout_isk=Decimal("15000000"), timeline=timeline(0, [10] * 30))
        self.assertEqual(fleets.battle_report(self.fleet).pilots[0].isk_per_hour, Decimal("30000000"))

    def test_pilots_without_logs_and_not_on_auth_are_left_out(self):
        self.pilot("Example Nolog", 1000000707, first=0, last=60)
        FleetMember.objects.create(fleet=self.fleet, eve_character_id=2000000001, ship_type_id=17738,
                                   first_seen=at(0), last_seen=at(60))
        report = fleets.battle_report(self.fleet)
        self.assertEqual(report.pilots, [])
        self.assertEqual((report.on_auth, report.with_log, report.not_on_auth), (1, 0, 1))
        self.assertEqual(report.chart, {})


class ChartTests(FleetReportTestCase):
    def test_mixed_bucket_sizes_land_on_one_grid_with_the_same_totals(self):
        self.pilot("Example Minute", 1000000711, first=0, last=60)
        self.pilot("Example Twomin", 1000000712, first=0, last=60)
        self.session("Example Minute", 0, 10, damage_out=1000, timeline=timeline(0, [100] * 10))
        self.session("Example Twomin", 0, 10, damage_in=500, timeline=timeline(0, [100] * 5, bucket=120, kind="damage_in"))
        chart = fleets.battle_report(self.fleet).chart
        self.assertEqual(chart["bucket"], 120)
        self.assertEqual(chart["start"], "2026-11-20T20:00:00Z")
        self.assertEqual(sum(chart["damage_out"]), 1000)
        self.assertEqual(sum(chart["damage_in"]), 500)
        self.assertEqual(chart["damage_out"][:6], [200, 200, 200, 200, 200, 0])
        self.assertLessEqual(len(chart["damage_out"]), fleets.TIMELINE_MAX_POINTS)

    def test_the_chart_leaves_out_what_was_clipped(self):
        self.pilot("Example Late", 1000000701, first=10, last=20)
        self.session("Example Late", 0, 30, damage_out=3000, timeline=timeline(0, [100] * 30))
        chart = fleets.battle_report(self.fleet).chart
        self.assertEqual(sum(chart["damage_out"]), 1200)

    def test_slack_past_the_fleet_end_widens_the_chart_instead_of_piling_up(self):
        # Last seen half a minute past the fleet's end, so the clip window
        # (plus a minute of slack) reaches into the 21:01 bucket.
        self.pilot("Example Stayer", 1000000713, first=50, last=60.5)
        self.session("Example Stayer", 50, 62, damage_out=1200, timeline=timeline(50, [100] * 12))
        chart = fleets.battle_report(self.fleet).chart
        self.assertEqual(sum(chart["damage_out"]), 1200)
        self.assertEqual(max(chart["damage_out"]), 100)  # no bucket doubled up at the edge


class FleetPageTests(FleetReportTestCase):
    def test_page_shows_the_report_chart_and_roster_links(self):
        self.pilot("Example Wingman", 1000000721, first=0, last=30)
        self.pilot("Example Old", 1000000722, first=0, last=30)
        first = self.session("Example Wingman", 0, 10, damage_out=1000, timeline=timeline(0, [100] * 10))
        second = self.session("Example Wingman", 12, 20, damage_out=800, timeline=timeline(12, [100] * 8))
        self.session("Example Old", 0, 10, damage_out=400, timeline={})
        TypeName.objects.create(type_id=17738, name="Example Hull")
        self.client.force_login(self.boss_user)
        response = self.client.get(reverse("pilotstats:fleet", args=[self.fleet.pk]))
        self.assertContains(response, "Battle report")
        self.assertContains(response, "From 2 of 2 Auth pilots")
        self.assertContains(response, "2,200")  # fleet damage dealt
        self.assertContains(response, "whole session")
        self.assertContains(response, reverse("pilotstats:session", args=[first.pk]))
        self.assertContains(response, reverse("pilotstats:session", args=[second.pk]))
        self.assertContains(response, "1,800 damage in fleet")
        self.assertContains(response, "pilotstats/js/session_chart.js")
        match = re.search(r'<script id="pstats-timeline-data"[^>]*>(.*?)</script>', response.content.decode(), re.S)
        self.assertEqual(sum(json.loads(match.group(1))["damage_out"]), 1800)

    def test_no_report_without_uploaded_logs(self):
        self.pilot("Example Nolog", 1000000723, first=0, last=30)
        self.client.force_login(self.boss_user)
        response = self.client.get(reverse("pilotstats:fleet", args=[self.fleet.pk]))
        self.assertNotContains(response, "Battle report")
        self.assertContains(response, "no log uploaded")
        self.assertNotContains(response, "session_chart.js")
