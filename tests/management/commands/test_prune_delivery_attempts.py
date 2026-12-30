from __future__ import annotations

from datetime import timedelta
from io import StringIO

import pytest
from django.core.management import CommandError, call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from django_outbound_webhooks.models.delivery_attempt import DeliveryAttempt

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def three_old_and_one_new() -> None:
    for number in range(1, 5):
        attempt = DeliveryAttempt.objects.create(
            message_id=f"message-{number}",
            url="https://example.test/hooks",
            source_event_id=number,
            format_name="envelope",
            format_version=1,
            outer_attempt=1,
            inner_attempt=1,
            request_body_sha256="0" * 64,
            request_body_bytes=2,
            duration_ms=5,
            verdict="succeeded",
        )
        age = timedelta(days=8 if number < 4 else 6)
        DeliveryAttempt.objects.filter(pk=attempt.pk).update(created_at=timezone.now() - age)


def _run(*arguments: str) -> str:
    output = StringIO()
    call_command("prune_delivery_attempts", *arguments, stdout=output)
    return output.getvalue()


def test_it_deletes_what_is_older_and_prints_how_many() -> None:
    assert _run("--days", "7") == "deleted: 3\n"
    assert DeliveryAttempt.objects.get().message_id == "message-4"


def test_a_dry_run_prints_the_same_count_and_deletes_nothing() -> None:
    assert _run("--days", "7", "--dry-run") == "would delete: 3\n"
    assert DeliveryAttempt.objects.count() == 4


def test_the_batch_size_reaches_the_delete() -> None:
    with CaptureQueriesContext(connection) as queries:
        _run("--days", "7", "--batch-size", "2")
    assert sum(query["sql"].startswith("DELETE") for query in queries) == 2


def test_the_age_has_no_default() -> None:
    with pytest.raises(CommandError, match="--days"):
        _run()
    assert DeliveryAttempt.objects.count() == 4


@pytest.mark.parametrize(
    "arguments",
    [
        ["--days", "-1"],
        ["--days", "7", "--batch-size", "0"],
        ["--days", "999999999"],
        ["--days", "9999999999"],
    ],
)
def test_a_value_it_cannot_use_is_a_command_error(arguments: list[str]) -> None:
    with pytest.raises(CommandError):
        _run(*arguments)
    assert DeliveryAttempt.objects.count() == 4
