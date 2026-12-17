import logging

from celery import shared_task

from django.utils import timezone
from django.contrib.auth import get_user_model

logger = logging.getLogger(__name__)
User = get_user_model()


@shared_task
def purge_deleted_accounts():
    """Daily: anonymize accounts whose 30 days are over."""
    from apps.accounts.deletion import anonymize_account

    ids = list(
        User.objects.filter(
            is_active=False,
            anonymized_at__isnull=True,
            deletion_scheduled_for__lte=timezone.now(),
        ).values_list("pk", flat=True)[:200]
    )
    done = 0
    for user_id in ids:
        try:
            if anonymize_account(user_id):
                done += 1
        except Exception:
            # One bad account must not stop the others. It is retried tomorrow.
            logger.exception("Account purge failed user_id=%s", user_id)
    logger.info("Account purge finished due=%s anonymized=%s", len(ids), done)
    return done


@shared_task
def send_account_deletion_reminders():
    """Daily: remind accounts that are a few days from deletion."""
    from apps.accounts.deletion import queue_due_reminders

    return queue_due_reminders()