"""
Bookkeeping for the scheduled tasks, shown on the Status page.

``record_run`` wraps a task: it stamps the start, then the success or the
error. A task that catches a failure itself (and returns normally) can still
report it with ``note_error``; the run then doesn't count as a success.
Errors are stored as the exception's class and message, cut to 255
characters, with any URL reduced to its scheme and host, so a webhook or
signed URL never lands in the database.
"""

# Standard Library
import functools
import logging
import re

# Django
from django.utils import timezone

logger = logging.getLogger(__name__)

_URL_RE = re.compile(r"(https?://[^/\s'\"]+)[^\s'\"]*")
MAX_ERROR = 255


def describe(error) -> str:
    """``Class: message`` for an exception (or plain text), safe to store."""
    if isinstance(error, BaseException):
        text = f"{type(error).__name__}: {error}"
    else:
        text = str(error)
    text = _URL_RE.sub(r"\1/…", text)
    return text if len(text) <= MAX_ERROR else text[: MAX_ERROR - 1] + "…"


def _save(name: str, **fields) -> None:
    # Imported here: tasks.py imports this module while the app registry loads.
    from .models import TaskRun

    try:
        TaskRun.objects.update_or_create(name=name, defaults=fields)
    except Exception:  # bookkeeping must never break the task itself
        logger.warning("Couldn't record a run of %s", name, exc_info=True)


def note_error(name: str, error) -> None:
    """Record a failure the task handled itself."""
    _save(name, last_error=describe(error), error_at=timezone.now())


def record_run(func):
    """Stamp start, success or error for the wrapped task (named after the function)."""
    name = func.__name__

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        from .models import TaskRun

        started = timezone.now()
        _save(name, last_started=started)
        try:
            result = func(*args, **kwargs)
        except Exception as exc:
            note_error(name, exc)
            raise
        run = TaskRun.objects.filter(name=name).only("error_at").first()
        if run is None or not run.error_at or run.error_at < started:
            _save(name, last_success=timezone.now())
        return result

    return wrapper
