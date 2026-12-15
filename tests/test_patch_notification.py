import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import discord
import pytest
from sqlalchemy import func, update
from sqlalchemy.dialects import postgresql

from game_data_platform import discord_bot
from game_data_platform import discord_patch_notification_dispatcher as dispatcher
from game_data_platform import discord_patch_notification_sender as sender
from game_data_platform import discord_patch_notification_service as service
from game_data_platform import discord_patch_notification_worker as worker
from game_data_platform.models import (
    DiscordPatchChannel,
    DiscordPatchGameSubscription,
    DiscordPatchNotificationOutbox,
    Game,
    GamePatch,
    GamePatchProcessing,
)
from game_data_platform.text_utils import make_content_hash


JOB = {"notification_id": 1, "attempt_count": 3, "delivery_attempt_count": 1}


@pytest.fixture
def inline_threads(monkeypatch):
    async def to_thread(function, *args, **kwargs):
        return function(*args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", to_thread)


@pytest.fixture
def eligible_patch():
    return {
        "patch_id": 2,
        "guild_id": 3,
        "channel_id": 4,
        "game_name": "Example",
        "patch_title": "Original patch title",
        "content_text": "Original patch body",
        "source_language": "en",
        "source_content_hash": make_content_hash("Original patch body"),
        "source_url": "https://example.test/patch",
        "translation_status": "completed",
        "translated_content": "한국어 번역 전문",
        "summary_status": "failed",
    }


@pytest.fixture
def delivery_db(monkeypatch, eligible_patch):
    sessions = MagicMock()
    session = sessions.return_value.__enter__.return_value
    row = session.execute.return_value.mappings.return_value.one_or_none
    row.return_value = eligible_patch
    monkeypatch.setattr(sender, "SessionLocal", sessions)
    return sessions, session, row


@pytest.fixture
def discord_channel():
    channel = SimpleNamespace(guild=SimpleNamespace(id=3))
    channel.send = AsyncMock(return_value=SimpleNamespace(id=42))
    client = Mock(get_channel=Mock(return_value=None), fetch_channel=AsyncMock(return_value=channel))
    return client, channel


@pytest.mark.parametrize("use_attachment", [False, True])
def test_send_uses_revalidated_content(
    inline_threads, eligible_patch, delivery_db, discord_channel, use_attachment,
):
    sessions, session, row = delivery_db
    client, channel = discord_channel
    new_body = ("최신 본문\n" * 400) if use_attachment else "최신 본문"
    new_source = "New source version"

    async def fetch(channel_id):
        sessions.return_value.__exit__.assert_called_once()
        row.return_value = {
            **eligible_patch,
            "content_text": new_source,
            "source_content_hash": make_content_hash(new_source),
            "translated_content": new_body,
        }
        return channel

    async def send(**kwargs):
        assert sessions.return_value.__exit__.call_count == 2
        assert "file" not in kwargs and "content" not in kwargs
        assert "최신 본문" in kwargs["embed"].description
        return SimpleNamespace(id=42)

    client.fetch_channel.side_effect = fetch
    channel.send.side_effect = send
    assert asyncio.run(sender.send_patch_channel_notification(client, JOB)) == 42
    assert session.execute.call_count == 2
    client.fetch_channel.assert_awaited_once_with(4)
    channel.send.assert_awaited_once()
    message = channel.send.call_args.kwargs
    assert eligible_patch["patch_title"] in message["embed"].title
    assert eligible_patch["source_url"] == message["embed"].url
    assert eligible_patch["translated_content"] not in message["embed"].description
    assert message["allowed_mentions"].to_dict() == {"parse": []}
    sql = str(session.execute.call_args.args[0].compile(
        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True},
    ))
    assert "discord_patch_notification_outbox.status = 'processing'" in sql
    assert "discord_patch_notification_outbox.attempt_count = 3" in sql
    assert "discord_patch_notification_outbox.lease_until > clock_timestamp()" in sql
    assert "game_patches.id > discord_patch_game_subscriptions.start_after_patch_id" in sql
    assert "discord_patch_channels.channel_id" in sql
    assert "summary_status" not in sql.split("WHERE", 1)[1]


@pytest.mark.parametrize(("change", "expected", "delay"), [
    ("unsubscribed", "cancelled", None),
    ("expired", "stale", None),
    ("reclaimed", "stale", None),
    ("channel", "deferred", 1),
    ("channel-and-old-channel-404", "deferred", 1),
    ("source", "deferred", 60),
    ("translation", "deferred", 60),
    ("missing-body", "deferred", 60),
    ("permission-403", "failed", None),
])
def test_no_send_when_state_changes_during_lookup(
    inline_threads, discord_channel, delivery_db, eligible_patch, monkeypatch, change, expected, delay,
):
    _, session, row = delivery_db
    client, channel = discord_channel
    cancellation = Mock(return_value=change not in {"expired", "reclaimed"})
    deferred = Mock(return_value=True)
    failed = Mock(return_value=True)
    monkeypatch.setattr(dispatcher, "claim_ready_patch_notifications", Mock(return_value=[JOB]))
    monkeypatch.setattr(dispatcher, "cancel_patch_notification", cancellation)
    monkeypatch.setattr(dispatcher, "defer_patch_notification", deferred)
    monkeypatch.setattr(dispatcher, "mark_patch_notification_failed", failed)

    async def fetch(channel_id):
        if change in {"unsubscribed", "expired", "reclaimed"}:
            row.return_value = None
        elif change.startswith("channel"):
            row.return_value = {**eligible_patch, "channel_id": 5}
        elif change == "source":
            row.return_value = {**eligible_patch, "content_text": "Untranslated updated source"}
        elif change == "translation":
            row.return_value = {**eligible_patch, "translation_status": "pending"}
        elif change == "missing-body":
            row.return_value = {**eligible_patch, "translated_content": "  "}
        if change == "channel-and-old-channel-404":
            raise discord.NotFound(SimpleNamespace(status=404, reason="Missing"), "old channel")
        if change == "permission-403":
            raise discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "no access")
        return channel

    client.fetch_channel.side_effect = fetch
    assert asyncio.run(dispatcher.dispatch_one_patch_notification(client)) == expected
    assert session.execute.call_count == 2
    channel.send.assert_not_awaited()
    if delay is not None:
        deferred.assert_called_once_with(1, 3, deferred.call_args.args[2], delay_minutes=delay)
        cancellation.assert_not_called()
        failed.assert_not_called()
    elif expected == "failed":
        failed.assert_called_once_with(1, 3, failed.call_args.args[2], retryable=False)
        deferred.assert_not_called()
        cancellation.assert_not_called()
    else:
        cancellation.assert_called_once()
        deferred.assert_not_called()
        failed.assert_not_called()


@pytest.mark.parametrize(("changes", "ready"), [
    ({}, True),
    ({"summary_status": "pending"}, True),
    ({"summary_status": "completed"}, True),
    ({"translation_status": "failed"}, False),
    ({"translated_content": None}, False),
    ({"source_content_hash": "different"}, False),
    ({
        "source_language": "ko",
        "content_text": "[p]한국어 원문[/p]",
        "source_content_hash": make_content_hash("한국어 원문"),
        "translation_status": "skipped",
        "translated_content": None,
    }, True),
])
def test_outbox_registration_preserves_readiness(eligible_patch, monkeypatch, changes, ready):
    monkeypatch.setattr(service, "get_game_patch_for_processing", Mock(return_value={**eligible_patch, **changes}))
    sessions = MagicMock()
    session = sessions.begin.return_value.__enter__.return_value
    session.execute.return_value.scalars.return_value.all.return_value = [1]
    monkeypatch.setattr(service, "SessionLocal", sessions)
    assert service.create_patch_notification_outbox(2) == int(ready)
    if ready:
        statement = session.execute.call_args.args[0]
        sql = str(statement.compile(dialect=postgresql.dialect()))
        assert "ON CONFLICT ON CONSTRAINT uq_discord_patch_notification_outbox_patch_guild DO NOTHING" in sql
        assert "summary_status" not in sql
    else:
        session.execute.assert_not_called()


@pytest.mark.parametrize(("view", "send", "attach", "manage", "error"), [
    (False, True, True, True, "채널 보기"),
    (True, False, True, True, "메시지 전송"),
    (True, True, False, True, None),
    (True, True, True, False, "서버 관리 권한"),
    (True, True, True, True, None),
])
def test_patch_channel_command_checks_permissions(
    inline_threads, monkeypatch, view, send, attach, manage, error,
):
    response = SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock())
    interaction = SimpleNamespace(
        guild=SimpleNamespace(me=object()), guild_id=3,
        user=Mock(spec=discord.Member, guild_permissions=discord.Permissions(manage_guild=manage)),
        response=response, followup=SimpleNamespace(send=AsyncMock()),
    )
    channel = SimpleNamespace(
        id=4, mention="#notifications",
        permissions_for=Mock(return_value=discord.Permissions(
            view_channel=view, send_messages=send, attach_files=attach,
        )),
    )
    set_channel = Mock(return_value=True)
    monkeypatch.setattr(discord_bot, "set_patch_channel", set_channel)
    asyncio.run(discord_bot.patch_channel(interaction, channel))
    if error is None:
        response.defer.assert_awaited_once()
        set_channel.assert_called_once_with(3, 4)
        interaction.followup.send.assert_awaited_once()
    else:
        assert error in response.send_message.call_args.args[0]
        response.defer.assert_not_awaited()
        set_channel.assert_not_called()


@pytest.mark.integration
def test_channel_change_releases_claim_and_sends_on_next_attempt(
    isolated_postgres, eligible_patch, discord_channel, monkeypatch,
):
    for module in (worker, sender):
        monkeypatch.setattr(module, "SessionLocal", isolated_postgres.sessions)
    with isolated_postgres.sessions.begin() as session:
        session.add(Game(
            game_id=1, steam_app_id=730, name="Test game",
            created_at=datetime.now(timezone.utc),
        ))
        session.add(DiscordPatchChannel(guild_id=3, channel_id=4))
        session.flush()
        session.add(GamePatch(
            id=2, game_id=1, source_provider="test", source_key="patch",
            source_language="en", title=eligible_patch["patch_title"],
            content_text=eligible_patch["content_text"], source_url=eligible_patch["source_url"],
        ))
        session.add(DiscordPatchGameSubscription(guild_id=3, game_id=1, start_after_patch_id=0))
        session.flush()
        session.add(GamePatchProcessing(
            patch_id=2, target_language="ko", source_content_hash=eligible_patch["source_content_hash"],
            translation_status="completed", translated_content=eligible_patch["translated_content"],
            summary_status="failed",
        ))
        session.add(DiscordPatchNotificationOutbox(id=1, patch_id=2, guild_id=3))

    client, old_channel = discord_channel
    new_channel = SimpleNamespace(
        guild=old_channel.guild, send=AsyncMock(return_value=SimpleNamespace(id=43)),
    )

    async def fetch(channel_id):
        if channel_id == 4:
            with isolated_postgres.sessions.begin() as session:
                session.get(DiscordPatchChannel, 3).channel_id = 5
            return old_channel
        assert channel_id == 5
        return new_channel

    client.fetch_channel.side_effect = fetch
    assert asyncio.run(dispatcher.dispatch_one_patch_notification(client, 1)) == "deferred"
    old_channel.send.assert_not_awaited()

    with isolated_postgres.sessions.begin() as session:
        job = session.get(DiscordPatchNotificationOutbox, 1)
        assert job.status == "retry"
        assert job.lease_until is None
        assert (job.attempt_count, job.delivery_attempt_count) == (1, 0)
        session.execute(
            update(DiscordPatchNotificationOutbox).where(DiscordPatchNotificationOutbox.id == 1)
            .values(next_attempt_at=func.now())
        )

    assert asyncio.run(dispatcher.dispatch_one_patch_notification(client, 1)) == "sent"
    new_channel.send.assert_awaited_once()
    with isolated_postgres.sessions() as session:
        job = session.get(DiscordPatchNotificationOutbox, 1)
        assert job.status == "sent"
        assert job.sent_at is not None
        assert (job.attempt_count, job.delivery_attempt_count) == (2, 1)


def test_summary_card_limits_and_invalid_link():
    card = sender.format_patch_embed({
        "game_name": "Example", "patch_title": "Patch 2.0",
        "source_url": "https://example.test/patch_(2)",
        "summary": "* Map update\n* Fixed @everyone\n* Performance\n* Omitted",
    })
    assert card.title == "Example · Patch 2.0"
    assert card.url == "https://example.test/patch_(2)"
    assert card.fields[0].value == "[전체 패치노트 보기](https://example.test/patch_%282%29)"
    assert len(card.description.splitlines()) == 4
    assert "@everyone" not in card.description and "Omitted" not in card.description
    unsafe = sender.format_patch_embed({"source_url": "javascript:alert(1)"})
    assert unsafe.url is None and not unsafe.fields


def test_card_uses_translated_title_without_repeating_the_game():
    card = sender.format_patch_embed({
        "game_name": "Overwatch", "patch_title": "Overwatch Retail Patch Notes - December 9",
        "translated_title": "오버워치 패치 노트 - 12월 9일", "summary": "* 변경",
    })
    assert card.title == "Overwatch 패치 노트 - 12월 9일"


def test_card_without_summary_quotes_body_or_leaves_only_the_link():
    quoted = sender.format_patch_embed({
        "source_url": "https://example.test/p", "korean_content": "첫 줄\n\n둘째 줄\n셋째 줄\n넷째 줄",
    })
    assert quoted.description == "**본문 일부**\n• 첫 줄\n• 둘째 줄\n• 셋째 줄"
    link_only = sender.format_patch_embed({"source_url": "https://example.test/p"})
    assert link_only.description is None
    assert "https://example.test/p" in link_only.fields[0].value


def test_completed_summary_survives_markup_in_the_source(delivery_db, eligible_patch):
    _, _, row = delivery_db
    ready = {**eligible_patch, "content_text": "[p]Original patch body[/p]",
             "summary_status": "completed", "summary": "* 요약"}
    row.return_value = ready
    assert sender.load_patch_notification_delivery(1, 3)["summary"] == "* 요약"
    row.return_value = {**ready, "summary_status": "failed"}
    assert sender.load_patch_notification_delivery(1, 3)["summary"] is None


@pytest.mark.integration
def test_same_patch_two_runs_send_only_once(isolated_postgres, discord_channel, monkeypatch):
    from game_data_platform import storage
    monkeypatch.setattr(storage, "get_connection", isolated_postgres.connect)
    for module in (worker, sender, service):
        monkeypatch.setattr(module, "SessionLocal", isolated_postgres.sessions)
    with isolated_postgres.sessions.begin() as session:
        session.add(Game(game_id=1, steam_app_id=730, name="Fixture", created_at=datetime.now(timezone.utc)))
        session.add(DiscordPatchChannel(guild_id=3, channel_id=4))
        session.flush()
        session.add(GamePatch(
            id=2, game_id=1, source_provider="test", source_key="patch",
            source_language="ko", title="패치 2.0", content_text="한국어 패치 본문",
            source_url="https://example.test/patch",
        ))
        session.add(DiscordPatchGameSubscription(guild_id=3, game_id=1, start_after_patch_id=0))
        session.flush()
        session.add(GamePatchProcessing(
            patch_id=2, target_language="ko",
            source_content_hash=make_content_hash("한국어 패치 본문"),
            translation_status="skipped", summary_status="completed",
            summary="- 밸런스 조정",
        ))
    client, channel = discord_channel
    for index in range(2):
        assert service.enqueue_pending_patch_notifications()["created"] == (1 - index)
        assert asyncio.run(dispatcher.dispatch_one_patch_notification(client)) == ("sent" if not index else "empty")
    channel.send.assert_awaited_once()
