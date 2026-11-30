import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import discord
import pytest

from game_data_platform import discord_patch_notification_dispatcher as patch_dispatch
from game_data_platform import discord_patch_notification_worker as patch_worker
from game_data_platform import discord_price_notification_dispatcher as price_dispatch
from game_data_platform import discord_price_notification_sender as price_sender


@pytest.mark.parametrize("transition", ["sent", "retry", "failed", "cancel", "defer"])
@pytest.mark.parametrize("lease_seconds", [-1, 0, 1])
def test_patch_result_checks_clock_after_lock(monkeypatch, transition, lease_seconds):
    now = datetime.now(timezone.utc)
    job = SimpleNamespace(status="processing", attempt_count=2, delivery_attempt_count=2,
                          lease_until=now + timedelta(seconds=lease_seconds), last_error=None,
                          next_attempt_at=now, sent_at=None)
    before = vars(job).copy()
    sessions = MagicMock()
    session = sessions.begin.return_value.__enter__.return_value
    session.scalar.side_effect = [job, now]
    monkeypatch.setattr(patch_worker, "SessionLocal", sessions)
    if transition == "sent":
        result = patch_worker.mark_patch_notification_sent(1, 2)
    elif transition in {"failed", "retry"}:
        result = patch_worker.mark_patch_notification_failed(1, 2, "error", retryable=transition == "retry")
    elif transition == "defer":
        result = patch_worker.defer_patch_notification(1, 2, "new channel", delay_minutes=1)
    else:
        result = patch_worker.cancel_patch_notification(1, 2, "inactive")

    lock, clock = [str(call.args[0]) for call in session.scalar.call_args_list]
    assert "FOR UPDATE" in lock and ".attempt_count =" in lock and ".status =" in lock
    assert "clock_timestamp()" in clock
    if lease_seconds <= 0:
        assert not result and vars(job) == before
    else:
        assert result and job.lease_until is None and job.attempt_count == 2
        assert job.delivery_attempt_count == (1 if transition == "defer" else 2)
        assert job.status == {"cancel": "cancelled", "defer": "retry"}.get(transition, transition)
        if transition == "retry":
            assert job.next_attempt_at == now + timedelta(seconds=120)
        elif transition == "defer":
            assert job.next_attempt_at == now + timedelta(minutes=1)
        elif transition == "sent":
            assert job.sent_at == now


@pytest.fixture(params=["patch", "price"])
def dispatcher(request, monkeypatch):
    kind = request.param
    module = patch_dispatch if kind == "patch" else price_dispatch
    send_name = "send_patch_channel_notification" if kind == "patch" else "send_price_notification"
    claim = Mock(return_value=[{"notification_id": 8, "attempt_count": 2, "delivery_attempt_count": 2}])
    sent, failed, send = Mock(return_value=True), Mock(), AsyncMock(return_value=123)
    monkeypatch.setattr(module, f"claim_ready_{kind}_notifications", claim)
    monkeypatch.setattr(module, f"mark_{kind}_notification_sent", sent)
    monkeypatch.setattr(module, f"mark_{kind}_notification_failed", failed)
    monkeypatch.setattr(module, send_name, send)
    return SimpleNamespace(run=getattr(module, f"dispatch_one_{kind}_notification"),
                           kind=kind, send=send, claim=claim, sent=sent, failed=failed)


@pytest.mark.parametrize("fault", [TimeoutError, ConnectionError, 429, 503, 403, 404])
def test_delivery_failure_classification(dispatcher, fault):
    if isinstance(fault, int):
        error = discord.HTTPException(SimpleNamespace(status=fault, reason="mock"), "mock")
    else:
        error = fault()
    dispatcher.send.side_effect = error
    retryable = fault not in {403, 404}
    status = "retry" if retryable else "failed"
    dispatcher.failed.return_value = True if dispatcher.kind == "patch" else status
    assert asyncio.run(dispatcher.run(None)) == status
    assert dispatcher.failed.call_args.kwargs["retryable"] == retryable
    dispatcher.sent.assert_not_called()


def test_accepted_send_then_result_write_fails(dispatcher):
    dispatcher.sent.side_effect = [RuntimeError("commit unknown"), True]
    with pytest.raises(RuntimeError, match="commit unknown"):
        asyncio.run(dispatcher.run(None))
    dispatcher.failed.assert_not_called()
    # Simulate re-claim after a lost acknowledgement and an uncommitted result.
    dispatcher.claim.return_value = [{"notification_id": 8, "attempt_count": 3, "delivery_attempt_count": 3}]
    assert asyncio.run(dispatcher.run(None)) == "sent"
    assert dispatcher.send.await_count == 2
    dispatcher.sent.assert_called_with(8, 3)


def test_success_with_lost_ownership_is_stale(dispatcher):
    dispatcher.sent.return_value = False
    assert asyncio.run(dispatcher.run(None)) == "stale"
    dispatcher.failed.assert_not_called()


def test_price_dm_snapshot_and_revalidation(monkeypatch):
    data = dict(discord_user_id=1, game_name="Game", steam_app_id=730, currency="KRW",
                initial_price=Decimal(200), final_price=Decimal(80), target_price=Decimal(100),
                discount_percent=60, price_checked_at=datetime.now(timezone.utc))
    load = Mock(return_value=data)
    monkeypatch.setattr(price_sender, "load_price_notification_delivery", load)
    channel = Mock(spec=discord.DMChannel, recipient=SimpleNamespace(id=1))
    channel.send = AsyncMock(return_value=SimpleNamespace(id=3))
    user = SimpleNamespace(id=1, create_dm=AsyncMock(return_value=channel))
    client = Mock(get_user=Mock(return_value=user))
    job = dict(notification_id=1, attempt_count=2)
    assert asyncio.run(price_sender.send_price_notification(client, job)) == 3
    assert load.call_count == 2
    fields = {field.name: field.value for field in channel.send.call_args.kwargs["embed"].fields}
    assert fields["판매 가격"] == "80원" and fields["목표 가격"] == "100원"
    load.side_effect = [data, price_sender.PriceDeliveryNotEligible("changed")]
    with pytest.raises(price_sender.PriceDeliveryNotEligible):
        asyncio.run(price_sender.send_price_notification(client, job))
    channel.send.assert_awaited_once()
