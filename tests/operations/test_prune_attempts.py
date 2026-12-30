from __future__ import annotations

import base64
import copy
import sqlite3
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import httpx2
import pytest
from django.db import connection, transaction
from django.db.models import QuerySet
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from django_domain_events import DeliveryStatus, drain_outbox, fire
from django_domain_events.models.delivery_record import DeliveryRecord
from django_domain_events.models.event_record import EventRecord

from django_outbound_webhooks.delivery.deliver_due import RECEIVER_KEY
from django_outbound_webhooks.endpoints.register_endpoint import register_endpoint
from django_outbound_webhooks.models.delivery_attempt import DeliveryAttempt
from django_outbound_webhooks.operations.prune_attempts import prune_attempts
from django_outbound_webhooks.operations.replay_delivery import ReplayRefused, replay_delivery
from django_outbound_webhooks.types.delivery_target import DeliveryTarget
from tests.testapp.events import OrderPlaced

pytestmark = pytest.mark.django_db

MONTH = timedelta(days=30)


@pytest.fixture
def two_deliveries(monkeypatch: pytest.MonkeyPatch) -> list[DeliveryRecord]:
    """One event delivered to two endpoints, by the real receiver, each refused once."""
    monkeypatch.setattr(
        "django_outbound_webhooks.delivery.deliver_due.webhook_client",
        lambda: httpx2.Client(transport=httpx2.MockTransport(lambda _: httpx2.Response(410))),
    )
    for name in ("first", "second"):
        register_endpoint(
            name=name,
            url=f"https://{name}.example.test/hooks",
            secret=base64.b64encode(b"a-signing-secret-of-some-length").decode(),
            event_names=["testapp.OrderPlaced"],
        )
    with transaction.atomic():
        fire(OrderPlaced(order_id=7, total_cents=2500))
    drain_outbox()
    deliveries = list(DeliveryRecord.objects.filter(receiver_key=RECEIVER_KEY).order_by("pk"))
    assert [row.status for row in deliveries] == [DeliveryStatus.DEAD] * 2, (
        "one drain should spend the whole budget"
    )
    _age(days=31)
    return deliveries


def _age(*, days: int) -> None:
    DeliveryAttempt.objects.update(created_at=timezone.now() - timedelta(days=days))


def _message_id(delivery: DeliveryRecord) -> str:
    return DeliveryTarget.decode(delivery.target).message_id


def _set_status(delivery: DeliveryRecord, status: DeliveryStatus) -> None:
    DeliveryRecord.objects.filter(pk=delivery.pk).update(status=status)


def _logged() -> set[str]:
    return set(DeliveryAttempt.objects.order_by().values_list("message_id", flat=True))


def test_only_attempts_past_the_age_go(two_deliveries: list[DeliveryRecord]) -> None:
    recent = DeliveryAttempt.objects.filter(message_id=_message_id(two_deliveries[0]))
    recent.update(created_at=timezone.now() - timedelta(days=29))
    old = DeliveryAttempt.objects.filter(message_id=_message_id(two_deliveries[1])).count()

    assert prune_attempts(MONTH) == old
    assert _logged() == {_message_id(two_deliveries[0])}


@pytest.mark.parametrize(
    "owed", [DeliveryStatus.PENDING, DeliveryStatus.CLAIMED, DeliveryStatus.FAILED]
)
def test_a_delivery_still_being_retried_keeps_its_attempts_and_its_sibling_does_not(
    two_deliveries: list[DeliveryRecord], owed: DeliveryStatus
) -> None:
    retried, finished = two_deliveries
    kept = DeliveryAttempt.objects.filter(message_id=_message_id(retried)).count()
    _set_status(retried, owed)

    prune_attempts(MONTH)

    assert _logged() == {_message_id(retried)}
    assert _message_id(finished) not in _logged()
    assert DeliveryAttempt.objects.count() == kept, "every attempt of it stays, not the last one"


@pytest.mark.parametrize(
    "finished",
    [status for status in DeliveryStatus if status not in ("pending", "claimed", "failed")],
)
def test_the_attempts_of_a_finished_delivery_go(
    two_deliveries: list[DeliveryRecord], finished: DeliveryStatus
) -> None:
    for delivery in two_deliveries:
        _set_status(delivery, finished)

    prune_attempts(MONTH)

    assert _logged() == set()


def test_an_attempt_whose_event_was_pruned_goes_by_age(
    two_deliveries: list[DeliveryRecord],
) -> None:
    EventRecord.objects.all().delete()
    young = DeliveryAttempt.objects.filter(message_id=_message_id(two_deliveries[0]))
    young.update(created_at=timezone.now())

    prune_attempts(MONTH)

    assert _logged() == {_message_id(two_deliveries[0])}


def test_another_receivers_owed_delivery_of_the_event_keeps_nothing(
    two_deliveries: list[DeliveryRecord],
) -> None:
    DeliveryRecord.objects.filter(pk=two_deliveries[0].pk).update(
        receiver_key="acme.audit", status=DeliveryStatus.PENDING
    )

    prune_attempts(MONTH)

    assert _logged() == set()


def test_an_owed_delivery_of_another_event_keeps_nothing(
    two_deliveries: list[DeliveryRecord],
) -> None:
    _set_status(two_deliveries[0], DeliveryStatus.PENDING)
    DeliveryAttempt.objects.update(source_event_id=two_deliveries[0].event_id + 1)

    prune_attempts(MONTH)

    assert _logged() == set()


def test_the_attempts_go_in_batches(two_deliveries: list[DeliveryRecord]) -> None:
    total = DeliveryAttempt.objects.count()
    assert total == 10

    with CaptureQueriesContext(
        connection,
    ) as queries:
        assert prune_attempts(MONTH, batch_size=4) == total

    deletes = [query for query in queries if query["sql"].startswith("DELETE")]
    assert len(deletes) == 3
    assert DeliveryAttempt.objects.count() == 0


def test_the_oldest_attempts_go_first(two_deliveries: list[DeliveryRecord]) -> None:
    oldest = DeliveryAttempt.objects.order_by("-pk")[:1].get()
    DeliveryAttempt.objects.filter(pk=oldest.pk).update(
        created_at=timezone.now() - timedelta(days=90)
    )
    with CaptureQueriesContext(connection) as queries:
        prune_attempts(MONTH, batch_size=1)

    first = next(query["sql"] for query in queries if query["sql"].startswith("DELETE"))
    assert f"IN ({oldest.pk})" in first


def test_a_delivery_requeued_between_the_select_and_the_delete_is_kept(
    two_deliveries: list[DeliveryRecord],
) -> None:
    requeued = []

    def requeue(execute: Callable[..., Any], sql: str, *args: Any) -> Any:
        if sql.startswith("DELETE") and not requeued:
            requeued.append(two_deliveries[0])
            _set_status(two_deliveries[0], DeliveryStatus.PENDING)
        return execute(sql, *args)

    with connection.execute_wrapper(requeue):
        prune_attempts(MONTH)

    assert requeued, "the delete never ran"
    assert _logged() == {_message_id(two_deliveries[0])}


def test_a_dry_run_counts_what_would_go_and_deletes_nothing(
    two_deliveries: list[DeliveryRecord],
) -> None:
    _set_status(two_deliveries[0], DeliveryStatus.FAILED)
    before = DeliveryAttempt.objects.count()

    counted = prune_attempts(MONTH, dry_run=True)

    assert DeliveryAttempt.objects.count() == before
    assert 0 < counted < before
    assert prune_attempts(MONTH) == counted


def test_an_age_of_nothing_is_allowed_and_a_negative_one_is_not(
    two_deliveries: list[DeliveryRecord],
) -> None:
    with pytest.raises(ValueError, match="must not be negative"):
        prune_attempts(timedelta(days=-1))
    assert prune_attempts(timedelta(0)) == 10


@pytest.mark.parametrize("batch_size", [0, -1])
def test_a_batch_that_would_never_finish_is_refused(batch_size: int) -> None:
    with pytest.raises(ValueError, match="at least 1"):
        prune_attempts(MONTH, batch_size=batch_size)


class _ReadsFromAReplica:
    """A replica that is not there, so a read sent to it is an error."""

    def db_for_read(self, model: type, **hints: object) -> str:
        return "replica"

    def db_for_write(self, model: type, **hints: object) -> str:
        return "default"


def test_a_lagging_replica_is_never_asked_what_is_left(
    two_deliveries: list[DeliveryRecord], settings: Any
) -> None:
    settings.DATABASE_ROUTERS = [_ReadsFromAReplica()]
    assert prune_attempts(MONTH, dry_run=True) == 10
    assert prune_attempts(MONTH) == 10


def test_rows_that_cascade_are_not_counted_as_attempts(
    two_deliveries: list[DeliveryRecord], monkeypatch: pytest.MonkeyPatch
) -> None:
    really_delete = QuerySet.delete

    def with_a_cascade(queryset: QuerySet) -> tuple[int, dict[str, int]]:
        """What Django returns when a project's model cascades from the attempt."""
        total, per_model = really_delete(queryset)
        return total * 2, {**per_model, "shop.AttemptNote": total}

    monkeypatch.setattr(QuerySet, "delete", with_a_cascade)
    assert prune_attempts(MONTH, dry_run=True) == 10
    assert prune_attempts(MONTH) == 10


@pytest.mark.django_db(transaction=True)
def test_an_interrupted_run_keeps_the_batches_it_finished(
    two_deliveries: list[DeliveryRecord],
) -> None:
    deletes = []

    def interrupt(execute: Callable[..., Any], sql: str, *args: Any) -> Any:
        if sql.startswith("DELETE"):
            deletes.append(sql)
            if len(deletes) == 2:
                raise KeyboardInterrupt
        return execute(sql, *args)

    with connection.execute_wrapper(interrupt), pytest.raises(KeyboardInterrupt):
        prune_attempts(MONTH, batch_size=4)

    assert DeliveryAttempt.objects.count() == 6


@pytest.mark.skipif(connection.vendor != "sqlite", reason="The limit is SQLite's.")
def test_the_default_batch_fits_an_older_sqlite(two_deliveries: list[DeliveryRecord]) -> None:
    attempt = DeliveryAttempt.objects.order_by("pk")[:1].get()
    copies = []
    for _ in range(1100):
        attempt.pk = None
        copies.append(copy.copy(attempt))
    DeliveryAttempt.objects.bulk_create(copies)
    _age(days=31)

    before = connection.connection.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 999)
    try:
        assert prune_attempts(MONTH) == 1110
    finally:
        connection.connection.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, before)


def test_a_pruned_delivery_is_refused_a_replay_that_says_so(
    two_deliveries: list[DeliveryRecord],
) -> None:
    prune_attempts(MONTH)
    with pytest.raises(ReplayRefused, match="whose attempts have been pruned"):
        replay_delivery(message_id=_message_id(two_deliveries[0]))


def test_a_batch_that_is_all_requeued_before_its_delete_counts_nothing(
    two_deliveries: list[DeliveryRecord],
) -> None:
    def requeue(execute: Callable[..., Any], sql: str, *args: Any) -> Any:
        if sql.startswith("DELETE"):
            for delivery in two_deliveries:
                _set_status(delivery, DeliveryStatus.PENDING)
        return execute(sql, *args)

    with connection.execute_wrapper(requeue):
        assert prune_attempts(MONTH) == 0
    assert DeliveryAttempt.objects.count() == 10
