from __future__ import annotations

from datetime import timedelta

from django.db import router
from django.db.models import Exists, OuterRef
from django.utils import timezone
from django_domain_events import DeliveryStatus
from django_domain_events.models.delivery_record import DeliveryRecord

from django_outbound_webhooks.delivery.deliver_due import RECEIVER_KEY
from django_outbound_webhooks.models.delivery_attempt import DeliveryAttempt

__all__ = ["BATCH_SIZE", "prune_attempts"]

#: Under 999, the most variables one statement may bind on an older SQLite.
BATCH_SIZE = 500

_OWED = (DeliveryStatus.PENDING, DeliveryStatus.CLAIMED, DeliveryStatus.FAILED)


def prune_attempts(
    older_than: timedelta, *, batch_size: int = BATCH_SIZE, dry_run: bool = False
) -> int:
    """Delete the attempts older than this whose delivery is not still owed, and count them."""
    if older_than < timedelta(0):
        raise ValueError("The age must not be negative: it would reach attempts not made yet.")
    if batch_size < 1:
        raise ValueError(f"The batch size must be at least 1, not {batch_size}.")

    still_owed = DeliveryRecord.objects.filter(
        event=OuterRef("source_event_id"),
        receiver_key=RECEIVER_KEY,
        status__in=_OWED,
        target__contains=OuterRef("message_id"),
    )
    attempts = DeliveryAttempt.objects.using(router.db_for_write(DeliveryAttempt))
    due = attempts.filter(~Exists(still_owed), created_at__lt=timezone.now() - older_than)
    if dry_run:
        return due.count()

    deleted = 0
    while batch := list(due.order_by("created_at").values_list("pk", flat=True)[:batch_size]):
        _, per_model = due.filter(pk__in=batch).delete()
        deleted += per_model.get(DeliveryAttempt._meta.label, 0)
    return deleted
