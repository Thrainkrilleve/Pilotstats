"""System checks."""

# Django
from django.conf import settings
from django.core.checks import Error, Warning, register

LEGACY_APP = "aa_pvetracker"


@register()
def legacy_app_not_installed(app_configs, **kwargs):
    """
    Pilot Stats replaces PvE Tracker and takes over its tables on upgrade.
    Running both would leave the old app pointing at tables that no longer
    exist under its name, so refuse to start until it's removed.
    """
    if LEGACY_APP in settings.INSTALLED_APPS:
        return [
            Error(
                "Both Pilot Stats and its predecessor PvE Tracker are installed.",
                hint=(
                    f"Remove '{LEGACY_APP}' from INSTALLED_APPS and run "
                    "'pip uninstall aa-pvetracker'. Pilot Stats keeps PvE Tracker's "
                    "data: its first migration takes the old tables over."
                ),
                id="pilotstats.E001",
            )
        ]
    return []


@register()
def scheduled_tasks_present(app_configs, **kwargs):
    """
    Warn when a Pilot Stats task is missing from CELERYBEAT_SCHEDULE: its
    source silently stops (no payouts, no kills, no fleet rosters, ...).
    Only settings are read here; a task scheduled in the database instead
    shows as scheduled on the Status page, and this warning can be silenced.
    """
    from .status import TASK_MODULE, missing_from, settings_schedule

    missing = missing_from(settings_schedule())
    if not missing:
        return []
    return [
        Warning(
            "Pilot Stats tasks missing from CELERYBEAT_SCHEDULE: " + ", ".join(missing) + ".",
            hint=(
                "Add them as shown in the README's installation steps (tasks in "
                f"'{TASK_MODULE}'). Leaving one out on purpose turns that source off. "
                "If you schedule them in the admin's periodic tasks instead, add "
                "'pilotstats.W002' to SILENCED_SYSTEM_CHECKS."
            ),
            id="pilotstats.W002",
        )
    ]
