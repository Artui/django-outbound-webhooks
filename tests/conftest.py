from __future__ import annotations

from collections.abc import Iterator

import httpx2
import pytest

from django_outbound_webhooks.formats.format_registry import formats
from django_outbound_webhooks.types.format_id import FormatId
from django_outbound_webhooks.types.rendered_body import RenderedBody


@pytest.fixture(autouse=True)
def no_real_network(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[httpx2.Request]]:
    """Stub the network for every test, and yield the requests it would have made."""
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(200)

    def factory() -> httpx2.Client:
        return httpx2.Client(transport=httpx2.MockTransport(handler))

    monkeypatch.setattr("django_outbound_webhooks.delivery.deliver_due.webhook_client", factory)
    yield seen


@pytest.fixture
def second_format() -> Iterator[object]:
    """A second format: with only one, a hardcoded literal would pass."""

    class _Terse:
        name = "terse"
        version = 3

        def render(self, **kwargs: object) -> RenderedBody:
            return RenderedBody(body=b'{"terse":true}', content_type="application/json")

    formats.register(_Terse())
    identity = FormatId(name="terse", version=3)
    try:
        yield identity
    finally:
        formats._formats.pop(identity, None)
