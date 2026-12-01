"""PostgreSQL 17 concurrency and crash recovery, using only the opt-in fixture."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from functools import partial
import multiprocessing
import signal
from threading import Barrier
from time import monotonic, sleep
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.orm import sessionmaker

from game_data_platform import discord_patch_notification_worker as patch
from game_data_platform import discord_price_notification_worker as price
from game_data_platform import discord_price_subscription_service as subscriptions
from game_data_platform.models import (
    DiscordPatchChannel, DiscordPatchNotificationOutbox, DiscordPriceNotificationOutbox,
    DiscordPriceSubscription, Game, GamePatch,
)

pytestmark = pytest.mark.integration


@pytest.fixture(params=["patch", "price"])
def queue(request, isolated_postgres, monkeypatch):
    is_patch = request.param == "patch"
    module = patch if is_patch else price
    model = DiscordPatchNotificationOutbox if is_patch else DiscordPriceNotificationOutbox
    monkeypatch.setattr(module, "SessionLocal", isolated_postgres.sessions)
    monkeypatch.setattr(subscriptions, "SessionLocal", isolated_postgres.sessions)
    now = datetime.now(timezone.utc)
    with isolated_postgres.sessions.begin() as s:
        s.add(Game(game_id=1, steam_app_id=730, name="Fixture", created_at=now))
        s.flush()
        if is_patch:
            s.add(DiscordPatchChannel(guild_id=1, channel_id=10))
            for i in range(1, 4):
                s.add(GamePatch(id=i, game_id=1, source_provider="test", source_key=str(i),
                                source_language="ko", title="패치", content_text="본문",
                                source_url="https://example.test/patch"))
            s.flush()
            s.add_all(model(id=i, patch_id=i, guild_id=1) for i in range(1, 4))
        else:
            for i in range(1, 4):
                sub = DiscordPriceSubscription(discord_user_id=i, game_id=1,
                                               target_price=100, is_armed=False)
                s.add(sub)
                s.flush()
                s.add(model(id=i, subscription_id=sub.id, alert_generation=1, target_price=100,
                            final_price=50, discount_percent=50, currency="KRW", price_checked_at=now))
    return SimpleNamespace(
        db=isolated_postgres, module=module, model=model,
        claim=patch.claim_ready_patch_notifications if is_patch else price.claim_ready_price_notifications,
        sent=patch.mark_patch_notification_sent if is_patch else price.mark_price_notification_sent,
        fail=patch.mark_patch_notification_failed if is_patch else price.mark_price_notification_failed,
        cancel=patch.cancel_patch_notification if is_patch else price.cancel_price_notification,
    )


def snapshot(q, model=None, row_id=1):
    model = q.model if model is None else model
    with q.db.sessions() as s:
        return dict(s.execute(select(model.__table__).where(model.id == row_id)).mappings().one())


def reschedule(q, **values):
    with q.db.sessions.begin() as s:
        s.execute(update(q.model).where(q.model.id == 1).values(**values))


def test_simultaneous_claim_and_skip_locked(queue):
    q = queue
    start = Barrier(2, timeout=5)

    def claim_batch():
        start.wait()
        return [job["notification_id"] for job in q.claim(limit=2)]

    with q.db.sessions.begin() as locker:
        locker.get(q.model, 1, with_for_update=True)
        with ThreadPoolExecutor(2) as threads:
            futures = [threads.submit(claim_batch) for _ in range(2)]
            ids = [job for future in futures for job in future.result(timeout=7)]
        assert sorted(ids) == [2, 3]
    assert [row["notification_id"] for row in q.claim(limit=3)] == [1]


def test_reclaim_fences_every_old_result(queue):
    q = queue
    assert q.claim(notification_id=1)[0]["attempt_count"] == 1
    assert q.claim(notification_id=1) == []
    reschedule(q, lease_until=func.clock_timestamp())
    new = q.claim(notification_id=1)[0]
    assert (new["attempt_count"], new["delivery_attempt_count"]) == (2, 2)
    before = snapshot(q)
    if q.module is price:
        sub = snapshot(q, DiscordPriceSubscription, before["subscription_id"])
    assert not q.sent(1, 1)
    assert q.fail(1, 1, "old") == (False if q.module is patch else "stale")
    assert not q.cancel(1, 1, "old")
    if q.module is patch:
        assert not patch.defer_patch_notification(1, 1, "old")
    else:
        assert snapshot(q, DiscordPriceSubscription, before["subscription_id"]) == sub
    assert snapshot(q) == before
    assert q.sent(1, 2)
    assert snapshot(q)["sent_at"] is not None
    if q.module is price:
        assert snapshot(q, DiscordPriceSubscription, sub["id"])["last_notified_at"] == snapshot(q)["sent_at"]
    assert q.claim(notification_id=1) == []


def wait_until(connection, statement):
    deadline = monotonic() + 6
    while monotonic() < deadline:
        if connection.scalar(text(statement)):
            return
        sleep(0.025)
    pytest.fail("PostgreSQL did not reach the expected lock/clock condition")


@pytest.mark.parametrize("transition", ["sent", "fail", "cancel"])
def test_waiting_owner_expires(queue, transition):
    check_lock_expiry(queue, transition)


def check_lock_expiry(q, transition):
    q.claim(notification_id=1)
    reschedule(q, lease_until=func.clock_timestamp() + text("interval '3 seconds'"))
    before = snapshot(q)
    action = {
        "sent": partial(q.sent, 1, 1), "fail": partial(q.fail, 1, 1, "late"),
        "cancel": partial(q.cancel, 1, 1, "late"),
        "defer": partial(patch.defer_patch_notification, 1, 1, "late"),
    }[transition]
    with ThreadPoolExecutor(1) as threads:
        with q.db.engine.begin() as blocker:
            blocker.execute(select(q.model.id).where(q.model.id == 1).with_for_update())
            result = threads.submit(action)
            wait_until(blocker, """
                SELECT EXISTS (SELECT FROM pg_locks l WHERE NOT l.granted
                    AND pg_backend_pid() = ANY(pg_blocking_pids(l.pid)))
            """)
            assert blocker.scalar(select(func.clock_timestamp())) < before["lease_until"]
            deadline = monotonic() + 5
            while blocker.scalar(select(func.clock_timestamp())) < before["lease_until"]:
                assert monotonic() < deadline
                sleep(0.025)
        assert result.result(timeout=5) == ("stale" if q.module is price and transition == "fail" else False)
    assert snapshot(q) == before


@pytest.mark.parametrize("queue", ["patch"], indirect=True)
def test_waiting_defer_expires(queue):
    check_lock_expiry(queue, "defer")


def test_two_workers_claim_same_pending_job(queue):
    gate = Barrier(2, timeout=5)

    def claim_one():
        gate.wait()
        return queue.claim(notification_id=1)

    with ThreadPoolExecutor(2) as threads:
        results = [threads.submit(claim_one) for _ in range(2)]
        assert sorted(len(result.result(timeout=7)) for result in results) == [0, 1]
    assert snapshot(queue)["attempt_count"] == 1


@pytest.mark.parametrize("last_crash", [True, False])
def test_retry_backoff_and_exhaustion(queue, last_crash):
    q = queue
    for attempt in range(1, 6):
        job, = q.claim(notification_id=1)
        assert (job["attempt_count"], job["delivery_attempt_count"]) == (attempt, attempt)
        if attempt == 5 and last_crash:
            assert q.claim(notification_id=1) == []
            reschedule(q, lease_until=func.clock_timestamp())
            break
        with q.db.sessions() as observer:
            before = observer.scalar(select(func.clock_timestamp()))
            result = q.fail(1, attempt, "transient")
            after = observer.scalar(select(func.clock_timestamp()))
        assert result == (True if q.module is patch else ("retry" if attempt < 5 else "failed"))
        state = snapshot(q)
        if attempt < 5:
            delay = 60 * 2 ** (attempt - 1)
            assert state["status"] == "retry"
            assert before.timestamp() + delay <= state["next_attempt_at"].timestamp() <= after.timestamp() + delay
            assert q.claim(notification_id=1) == []
            reschedule(q, next_attempt_at=func.clock_timestamp())
    assert q.claim(notification_id=1) == []
    state = snapshot(q)
    assert (state["status"], state["attempt_count"], state["delivery_attempt_count"]) == ("failed", 5, 5)
    assert state["lease_until"] is None
    assert state["last_error"]
    assert q.claim(notification_id=1) == []


@pytest.mark.parametrize("queue", ["price"], indirect=True)
@pytest.mark.parametrize("change", ["target", "reactivate", "remove"])
def test_generation_change_during_delivery(queue, change):
    q = queue
    q.claim(notification_id=1)
    sub_id = snapshot(q)["subscription_id"]
    if change == "remove":
        assert subscriptions.remove_price_subscription(1, 1)
        assert subscriptions.set_price_subscription(1, 1, 100)
        assert not q.sent(1, 1)
        with q.db.sessions() as s:
            sub = s.scalar(select(DiscordPriceSubscription).where(DiscordPriceSubscription.discord_user_id == 1))
            assert sub.id != sub_id and sub.is_armed and sub.alert_generation == 1
            assert sub.last_notified_at is None and s.get(q.model, 1) is None
        return
    if change == "reactivate":
        with q.db.sessions.begin() as s:
            s.get(DiscordPriceSubscription, sub_id).is_active = False
    assert subscriptions.set_price_subscription(1, 1, 80 if change == "target" else 100)
    before = snapshot(q, DiscordPriceSubscription, sub_id)
    assert before["alert_generation"] == 2 and before["is_armed"] and before["is_active"]
    assert q.sent(1, 1)
    assert snapshot(q)["status"] == "sent"
    assert snapshot(q, DiscordPriceSubscription, sub_id) == before


def _interruptible_worker(q, stage, pipe):
    # Linux fork inherits only the test fixture factory (NullPool, no live sessions).
    if stage == "claimed":
        q.claim(notification_id=1)
        pipe.send("claimed")
        pipe.poll(20)
        return
    with q.db.engine.begin() as connection:
        # Production function flushes/releases its savepoint; outer commit is still pending.
        q.module.SessionLocal = sessionmaker(bind=connection, join_transaction_mode="create_savepoint")
        if stage == "claim_transaction":
            assert q.claim(notification_id=1)
        else:
            assert q.sent(1, 1)
        pipe.send(stage)
        if not pipe.poll(20):
            raise TimeoutError("Parent did not interrupt the fixture worker")


@pytest.mark.parametrize("stage", ["claim_transaction", "claimed", "success_transaction"])
def test_worker_process_death_and_recovery(queue, stage):
    q = queue
    if stage == "success_transaction":
        q.claim(notification_id=1)
    context = multiprocessing.get_context("fork")
    reader, writer = context.Pipe()
    process = context.Process(target=_interruptible_worker, args=(q, stage, writer))
    try:
        process.start()
        writer.close()
        assert reader.poll(8), "Worker did not reach the requested transaction boundary"
        assert reader.recv() == stage
        assert q.claim(notification_id=1) == []
    finally:
        if process.is_alive():
            process.kill()
        process.join(timeout=5)
        reader.close()
        writer.close()
    assert process.exitcode == -signal.SIGKILL
    # Wait for PostgreSQL to release the killed client's transaction locks.
    with q.db.sessions.begin() as observer:
        observer.get(q.model, 1, with_for_update=True)
    state = snapshot(q)
    if stage == "claim_transaction":
        assert (state["status"], state["attempt_count"], state["delivery_attempt_count"]) == ("pending", 0, 0)
        token = 1
    else:
        assert state["status"] == "processing" and state["sent_at"] is None
        if q.module is price:
            assert snapshot(q, DiscordPriceSubscription, state["subscription_id"])["last_notified_at"] is None
        assert q.claim(notification_id=1) == []
        reschedule(q, lease_until=func.clock_timestamp())
        token = 2
    recovered, = q.claim(notification_id=1)
    assert recovered["attempt_count"] == recovered["delivery_attempt_count"] == token
    assert q.sent(1, token)
    assert q.claim(notification_id=1) == []


@pytest.mark.parametrize("terminal", ["cancelled", "failed"])
def test_terminal_job_is_not_claimed_again(queue, terminal):
    q = queue
    q.claim(notification_id=1)
    if terminal == "cancelled":
        assert q.cancel(1, 1, "inactive")
    else:
        result = q.fail(1, 1, "forbidden", retryable=False)
        assert result == (True if q.module is patch else "failed")
    before = snapshot(q)
    assert before["status"] == terminal and before["delivery_attempt_count"] == 1
    assert q.claim(notification_id=1) == []
    assert snapshot(q) == before


@pytest.mark.parametrize("queue", ["patch"], indirect=True)
@pytest.mark.parametrize("minutes", [1, 60])
def test_defer_restores_only_delivery_budget(queue, minutes):
    q = queue
    q.claim(notification_id=1)
    with q.db.sessions() as observer:
        before = observer.scalar(select(func.clock_timestamp()))
        assert patch.defer_patch_notification(1, 1, "not ready", delay_minutes=minutes)
        after = observer.scalar(select(func.clock_timestamp()))
    state = snapshot(q)
    assert (state["status"], state["attempt_count"], state["delivery_attempt_count"]) == ("retry", 1, 0)
    delay = timedelta(minutes=minutes)
    assert before + delay <= state["next_attempt_at"] <= after + delay
    assert q.claim(notification_id=1) == []
    reschedule(q, next_attempt_at=func.clock_timestamp())
    next_job, = q.claim(notification_id=1)
    assert (next_job["attempt_count"], next_job["delivery_attempt_count"]) == (2, 1)
