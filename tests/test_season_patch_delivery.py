import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock
import pytest
import discord

from game_data_platform.discord_bot import bot
from game_data_platform.season_patch_delivery import publish_season, season_details, UncertainSeasonProgress


def test_tree_contains_exactly_four_guild_scoped_commands(monkeypatch):
    expected = {"패치구독", "패치해제", "가격설정", "가격해제"}
    assert {command.name for command in bot.tree.get_commands()} == expected
    assert bot.tree.get_command("패치채널설정") is None
    monkeypatch.setenv("DISCORD_GUILD_ID", "123")
    response = NS(send_message=AsyncMock())
    assert asyncio.run(bot.tree.interaction_check(NS(guild_id=123, response=response)))
    assert asyncio.run(bot.tree.interaction_check(NS(guild_id=999, response=response)))
    assert not asyncio.run(bot.tree.interaction_check(NS(guild_id=None, response=response)))
    assert response.send_message.await_count == 1
    for command in bot.tree.get_commands():
        payload = command.to_dict(bot.tree)
        assert payload["integration_types"] == [0]
        assert payload["dm_permission"] is False
        if "contexts" in payload:
            assert payload["contexts"] == [0]


def test_season_details_detects_large_season_only_and_bounds_messages():
    sections = ["## 돌격", "### 라인하르트", ("기존 스킬 수치 수정 " * 70).strip()] * 12
    body = "\n".join(sections)
    assert not season_details({"patch_title": "작은 패치", "korean_content": body})
    assert not season_details({"patch_title": "시즌 5", "korean_content": "짧음"})
    details = season_details({"patch_title": "시즌 5", "korean_content": body})
    assert 1 < len(details) <= 8
    assert any("돌격 · 라인하르트" in detail for detail in details)
    assert all(len(detail.encode("utf-16-le")) // 2 < 1950 for detail in details)


def test_resumes_known_card_thread_and_details_without_sending_again():
    channel = NS(send=AsyncMock(), get_partial_message=Mock())
    thread = NS(id=99, parent_id=88, send=AsyncMock(return_value=NS(id=103)))
    client = NS(user=NS(id=5), fetch_channel=AsyncMock(return_value=thread))
    progress = {"main_started": True, "main_id": 99, "channel": 88,
                "thread_id": 99, "detail_ids": {"0": 102}, "detail_started": None}
    values = {"channel_id": 88, "season_delivery_progress": progress}
    store = Mock(return_value=True)
    result = asyncio.run(publish_season(client, channel, discord.Embed(), values, (11, 2),
                                       ["first", "second"], store))
    assert result == 99
    channel.send.assert_not_awaited()
    channel.get_partial_message.assert_not_called()
    thread.send.assert_awaited_once()
    assert "second" in thread.send.call_args.args[0]
    assert store.call_args.args[2]["detail_ids"] == {"0": 102, "1": 103}


def test_ambiguous_prior_send_is_not_repeated():
    async def history(**kwargs):
        if False:
            yield
    channel = NS(send=AsyncMock(),history=history)
    client = NS(user=NS(id=5))
    values = {"channel_id": 88, "season_delivery_progress": {"main_started": True}}
    with pytest.raises(UncertainSeasonProgress):
        asyncio.run(publish_season(client, channel, discord.Embed(), values, (11, 2), ["first"],
                                   Mock(return_value=True)))
    channel.send.assert_not_awaited()




def test_first_season_send_creates_one_card_one_thread_and_persists_each_message():
    sent_main = NS(id=99)
    thread = NS(id=99, parent_id=88,
                send=AsyncMock(side_effect=[NS(id=102), NS(id=103)]))
    partial = NS(create_thread=AsyncMock(return_value=thread))
    channel = NS(send=AsyncMock(return_value=sent_main),
                 get_partial_message=Mock(return_value=partial))
    absent = discord.NotFound(NS(status=404, reason="Not Found"), {"code": 10003, "message": "unknown"})
    client = NS(user=NS(id=5), fetch_channel=AsyncMock(side_effect=absent))
    store = Mock(return_value=True)
    result = asyncio.run(publish_season(client, channel, discord.Embed(title="시즌 5"),
                                       {"channel_id": 88}, (11, 1), ["first", "second"], store))
    assert result == 99
    channel.send.assert_awaited_once()
    partial.create_thread.assert_awaited_once()
    assert thread.send.await_count == 2
    assert store.call_args.args[2]["detail_ids"] == {"0": 102, "1": 103}


def test_missing_thread_permission_falls_back_to_main_card_only():
    channel = NS(send=AsyncMock(return_value=NS(id=99)), get_partial_message=Mock())
    no_permission = discord.Forbidden(NS(status=403, reason="Forbidden"),
                                      {"code": 50013, "message": "missing permissions"})
    client = NS(user=NS(id=5), fetch_channel=AsyncMock(side_effect=no_permission))
    store = Mock(return_value=True)
    result = asyncio.run(publish_season(client, channel, discord.Embed(title="시즌 5"),
                                       {"channel_id": 88}, (11, 1), ["details"], store))
    assert result == 99
    channel.send.assert_awaited_once()
    assert store.call_args.args[2]["outcome"] == "permission_fallback"
