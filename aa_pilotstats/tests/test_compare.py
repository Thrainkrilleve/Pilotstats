"""
Compare sessions: reading the ids, the rows and best values, the chart data,
the page itself, and the My Uploads / session page entry points.
"""

# Standard Library
import json
import re
from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import Decimal

# Django
from django.http import QueryDict
from django.test import TestCase
from django.urls import reverse

# Alliance Auth
from allianceauth.authentication.models import CharacterOwnership
from allianceauth.tests.auth_utils import AuthUtils

from .. import compare
from ..models import CombatLogUpload
from ..parsing import PARSE_VERSION

START = datetime(2026, 11, 20, 18, 0, tzinfo=dt_timezone.utc)


class CompareTestCase(TestCase):
    def setUp(self):
        self.user = AuthUtils.create_user("pilot")
        AuthUtils.add_permissions_to_user_by_name(["pilotstats.basic_access"], self.user)
        self.character = AuthUtils.add_main_character_2(self.user, "Example Pilot", 1000000099, corp_id=2345)
        CharacterOwnership.objects.create(character=self.character, user=self.user, owner_hash="hash-99")
        self.client.force_login(self.user)

    def session(self, user=None, character=None, minutes=60, **fields):
        values = dict(
            character=character or self.character, uploaded_by=user or self.user,
            source_filename="s.txt", file_hash=f"h{CombatLogUpload.objects.count()}",
            session_started=START, session_ended=START + timedelta(minutes=minutes),
            parse_version=PARSE_VERSION,
        )
        values.update(fields)
        return CombatLogUpload.objects.create(**values)


class SessionIdsTests(TestCase):
    def test_reads_commas_and_repeats_in_order_without_duplicates(self):
        query = QueryDict("ids=5,3&ids=3&ids=x&ids=0&ids=-2&ids=9")
        self.assertEqual(compare.session_ids(query), [5, 3, 9])

    def test_nothing_given(self):
        self.assertEqual(compare.session_ids(QueryDict("")), [])


class TableTests(CompareTestCase):
    def row(self, rows, label):
        return next(row for row in rows if str(row.label) == label)

    def test_best_values_are_marked_and_ties_share_it(self):
        a = self.session(damage_out=36000, reps_given_total=0, shots_out=10, quality_out=[["Hits", 8], ["Misses", 2]])
        b = self.session(damage_out=72000, reps_given_total=0, shots_out=10, quality_out=[["Hits", 8], ["Misses", 2]])
        rows = compare.table([a, b])
        self.assertEqual(self.row(rows, "Damage dealt").best, {1})
        self.assertEqual(self.row(rows, "DPS").values, [10.0, 20.0])
        self.assertEqual(self.row(rows, "Hit rate").values, [80.0, 80.0])
        self.assertEqual(self.row(rows, "Hit rate").best, {0, 1})
        self.assertEqual(self.row(rows, "Reps given").best, set())  # all zero: nothing to praise

    def test_isk_per_hour_best_ignores_sessions_without_a_wallet(self):
        a = self.session(payout_isk=Decimal("10000000"))
        b = self.session()
        c = self.session(payout_isk=Decimal("20000000"))
        row = self.row(compare.table([a, b, c]), "ISK per hour")
        self.assertIsNone(row.values[1])
        self.assertEqual(row.best, {2})

    def test_quality_rows_only_for_qualities_seen(self):
        a = self.session(shots_out=4, quality_out=[["Wrecks", 1], ["Hits", 3]])
        b = self.session(shots_out=0)
        rows = compare.table([a, b])
        labels = [str(row.label) for row in rows]
        self.assertIn("Wrecks", labels)
        self.assertNotIn("Grazes", labels)
        self.assertEqual(self.row(rows, "Hits").values, [75.0, None])

    def test_top_weapon_row_only_when_a_session_has_weapons(self):
        weapon = {"weapon": "Mega Pulse Laser II", "damage": 1, "hits": 1, "misses": 0, "max_hit": 1, "quality": []}
        plain = [self.session(), self.session()]
        self.assertNotIn("Top weapon", [str(row.label) for row in compare.table(plain)])
        rows = compare.table([self.session(weapons_out=[weapon]), self.session(parse_version=1)])
        self.assertEqual(self.row(rows, "Top weapon").values, ["Mega Pulse Laser II", ""])


class ChartTests(CompareTestCase):
    def test_lines_per_second_with_their_column_and_no_line_without_a_timeline(self):
        timeline = {"start": "2026-11-20T18:00:00Z", "bucket": 120, "damage_out": [240, 0, 1200],
                    "damage_in": [0, 0, 0], "remote_rep_in": [0, 0, 0], "remote_rep_out": [0, 0, 0]}
        old = self.session(timeline={})
        new = self.session(timeline=timeline)
        lines = compare.chart([old, new])
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["series"], 2)
        self.assertEqual(lines[0]["bucket"], 120)
        self.assertEqual(lines[0]["dps"], [2.0, 0.0, 10.0])
        self.assertIn("Example Pilot", lines[0]["label"])


class ComparePageTests(CompareTestCase):
    def url(self, *ids):
        return reverse("pilotstats:compare_sessions") + "?ids=" + ",".join(str(pk) for pk in ids)

    def test_page_shows_each_session_and_marks_the_best(self):
        a = self.session(damage_out=1000)
        b = self.session(damage_out=5000)
        response = self.client.get(self.url(a.pk, b.pk))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, reverse("pilotstats:session", args=[a.pk]))
        self.assertContains(response, reverse("pilotstats:session", args=[b.pk]))
        self.assertContains(response, "pstats-best", count=2)  # damage and DPS of session 2
        self.assertContains(response, "None of these sessions has chart data.")
        self.assertNotContains(response, "compare_chart.js")

    def test_chart_data_and_script_when_a_session_has_a_timeline(self):
        timeline = {"start": "2026-11-20T18:00:00Z", "bucket": 60, "damage_out": [600],
                    "damage_in": [0], "remote_rep_in": [0], "remote_rep_out": [0]}
        a = self.session(timeline=timeline)
        b = self.session(timeline={})
        response = self.client.get(self.url(a.pk, b.pk))
        self.assertContains(response, "pilotstats/js/compare_chart.js")
        self.assertContains(response, "drawn. Upload the same log file again")
        match = re.search(r'<script id="pstats-compare-data"[^>]*>(.*?)</script>', response.content.decode(), re.S)
        self.assertEqual(json.loads(match.group(1))[0]["dps"], [10.0])

    def test_unknown_ids_are_dropped_and_too_few_redirects(self):
        a = self.session()
        response = self.client.get(self.url(a.pk, 99999))
        self.assertRedirects(response, reverse("pilotstats:my_uploads"))

    def test_without_upload_permission_too_few_goes_to_the_leaderboard(self):
        viewer = AuthUtils.create_user("viewer")
        AuthUtils.add_main_character_2(viewer, "Example Viewer", 1000000097, corp_id=2345)
        self.client.force_login(viewer)
        response = self.client.get(self.url(self.session().pk))
        self.assertRedirects(response, reverse("pilotstats:leaderboard"))

    def test_more_than_four_shows_the_first_four(self):
        sessions = [self.session() for _ in range(5)]
        response = self.client.get(self.url(*(s.pk for s in sessions)))
        self.assertEqual(len(response.context["sessions"]), 4)
        self.assertNotContains(response, reverse("pilotstats:session", args=[sessions[4].pk]) + '"')

    def test_another_pilots_session_can_be_compared(self):
        other = AuthUtils.create_user("other")
        other_character = AuthUtils.add_main_character_2(other, "Example Other", 1000000098, corp_id=2345)
        theirs = self.session(user=other, character=other_character)
        response = self.client.get(self.url(self.session().pk, theirs.pk))
        self.assertContains(response, "Example Other")

    def test_login_required(self):
        self.client.logout()
        response = self.client.get(self.url(1, 2))
        self.assertEqual(response.status_code, 302)
        self.assertIn("login", response["Location"])


class EntryPointTests(CompareTestCase):
    def test_my_uploads_has_the_compare_form(self):
        session = self.session()
        response = self.client.get(reverse("pilotstats:my_uploads"))
        self.assertContains(response, reverse("pilotstats:compare_sessions"))
        self.assertContains(response, f'name="ids" value="{session.pk}"')
        self.assertContains(response, "compare_select.js")

    def test_compare_with_ticks_your_own_session(self):
        session = self.session()
        response = self.client.get(reverse("pilotstats:my_uploads") + f"?compare={session.pk}")
        self.assertRegex(response.content.decode(), rf'value="{session.pk}"\s+aria-label="[^"]*"\s+checked')
        self.assertNotContains(response, "data-compare-fixed")

    def test_compare_with_carries_another_pilots_session(self):
        other = AuthUtils.create_user("other")
        other_character = AuthUtils.add_main_character_2(other, "Example Other", 1000000098, corp_id=2345)
        theirs = self.session(user=other, character=other_character)
        response = self.client.get(reverse("pilotstats:my_uploads") + f"?compare={theirs.pk}")
        self.assertContains(response, f'<input type="hidden" name="ids" value="{theirs.pk}" data-compare-fixed>', html=False)
        self.assertContains(response, "Comparing with Example Other")

    def test_compare_with_ignores_junk(self):
        response = self.client.get(reverse("pilotstats:my_uploads") + "?compare=abc")
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Comparing with")

    def test_session_page_links_to_compare(self):
        session = self.session()
        response = self.client.get(reverse("pilotstats:session", args=[session.pk]))
        self.assertContains(response, reverse("pilotstats:my_uploads") + f"?compare={session.pk}")
