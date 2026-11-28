"""Pilot Stats' health checks in a terminal (the Status page's checks)."""

# Django
from django.core.management.base import BaseCommand

from ... import status

MARKS = {"ok": "OK  ", "info": "INFO", "warning": "WARN", "error": "FAIL"}


class Command(BaseCommand):
    help = (
        "Show whether Pilot Stats' scheduled tasks run and its data sources move. "
        "Exits with status 1 when a check fails, 2 with --strict when one warns."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--strict", action="store_true",
            help="Also exit non-zero (2) on warnings, for monitoring.",
        )

    def handle(self, *args, **options):
        checks = status.checks()
        styles = {"ok": self.style.SUCCESS, "warning": self.style.WARNING, "error": self.style.ERROR}
        for check in checks:
            mark = styles.get(check.level, str)(MARKS[check.level])
            self.stdout.write(f"{mark}  {check.title}: {check.summary}")
            if check.detail:
                self.stdout.write(f"        {check.detail}")
        overall = status.worst(checks)
        if overall == "error":
            raise SystemExit(1)
        if overall == "warning" and options["strict"]:
            raise SystemExit(2)
