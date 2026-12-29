"""The operation is the durable job. Celery only carries a disposable wake-up."""
from datetime import timedelta
import logging
import time

from celery import shared_task
from django.conf import settings
from django.utils import timezone

from .access import publishable
from .models import Operation, Diagnostic

logger = logging.getLogger(__name__)


def publish_group(keys):
    """Post-commit wake-ups. Keep broker calls outside database transactions."""
    if not settings.FLOW_MAIL_SEND_ENABLED or not settings.FLOW_MAIL_API_ENABLED:
        return
    published = []
    try:
        queued = publishable(
            Operation.objects.filter(
                operation_id__in=keys, state="queued", start_by__gt=timezone.now()
            )
        )
        available = set(map(str, queued.values_list("operation_id", flat=True)))
        # A delayed broker should not incur 100 sequential waits. The minute
        # recovery scan prioritizes operations that have never been published.
        deadline = time.monotonic() + 2
        for key in keys:
            if str(key) not in available:
                continue
            if time.monotonic() >= deadline:
                logger.warning("Flow Mail publication deferred operation=%s", key)
                break
            try:
                dispatch.apply_async(args=(str(key),), queue="flow_mail", retry=False)
            except Exception:
                logger.warning("Flow Mail broker unavailable operation=%s", key)
                break
            published.append(key)
        if published:
            queued.filter(operation_id__in=published).update(
                published_at=timezone.now()
            )
    except Exception:
        # Never forward the database or broker exception to Django's on_commit
        # error handler. A lost acknowledgement is safe to recover by UUID.
        logger.warning("Flow Mail publication state unavailable")


@shared_task(ignore_result=True, max_retries=0, rate_limit="30/m", queue="flow_mail")
def dispatch(operation_id):
    from .worker import process

    try:
        process(operation_id)
    except Exception:
        # Recovery distinguishes an untouched queued row from a lost worker.
        logger.warning("Flow Mail dispatch interrupted")


@shared_task(ignore_result=True, max_retries=0, queue="flow_mail")
def recover():
    if not settings.FLOW_MAIL_API_ENABLED:
        return
    from .worker import recover_jobs
    from .files import purge

    now = timezone.now()
    try:
        recover_jobs(now)
    except Exception:
        logger.warning("Flow Mail recovery interrupted")
    try:
        purge(now)
        Diagnostic.objects.filter(created_at__lte=now - timedelta(days=30)).delete()
    except Exception:
        logger.warning("Flow Mail cleanup interrupted")
