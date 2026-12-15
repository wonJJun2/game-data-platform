import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from game_data_platform import discord_bot as gateway


def interaction(member, channel=None, *, guild_id=200, allowed=True):
    return NS(
        guild_id=guild_id, user=member, channel=channel,
        app_permissions=NS(view_channel=allowed, send_messages=allowed),
        response=NS(send_message=AsyncMock(), defer=AsyncMock()),
        followup=NS(send=AsyncMock()),
    )


def test_patch_subscribe_explicit_channel_and_admin(monkeypatch):
    monkeypatch.setattr(gateway, "get_games", Mock(return_value=[
        {"game_id": 2, "steam_app_id": 2357570, "name": "Overwatch"}
    ]))
    write = Mock(return_value=(True, 300))
    monkeypatch.setattr(gateway, "subscribe_patch_game_in_channel", write)
    member = Mock(spec=discord.Member)
    member.guild_permissions = NS(manage_guild=True, administrator=False)
    channel = Mock(spec=discord.TextChannel)
    channel.id = 300
    game = gateway.app_commands.Choice(name="Overwatch", value=2357570)
    for request in (
        interaction(member, channel, guild_id=None),
        interaction(NS(guild_permissions=NS(manage_guild=False)), channel),
        interaction(member, NS(id=300)),
        interaction(member, channel, allowed=False),
    ):
        asyncio.run(gateway.patch_subscribe.callback(request, game))
        request.response.send_message.assert_awaited_once()
    write.assert_not_called()
    request = interaction(member, channel)
    asyncio.run(gateway.patch_subscribe.callback(request, game))
    write.assert_called_once_with(200, 300, 2)
    assert "다음 수집" in request.followup.send.call_args.args[0]
    write.return_value = False, 301
    request = interaction(member, channel)
    asyncio.run(gateway.patch_subscribe.callback(request, game))
    assert "<#301>" in request.followup.send.call_args.args[0]


def test_both_price_commands_use_only_requesting_user(monkeypatch):
    games = [{"game_id": 14, "steam_app_id": 122, "name": "Fixture"}]
    lookup = Mock(return_value=games)
    write = Mock(return_value=True)
    get_subs = Mock(return_value=[{"game_id": 14, "game_name": "Fixture"}])
    remove = Mock(return_value=True)
    monkeypatch.setattr(gateway, "get_games", lookup)
    monkeypatch.setattr(gateway, "set_price_subscription", write)
    monkeypatch.setattr(gateway, "get_price_subscriptions", get_subs)
    monkeypatch.setattr(gateway, "remove_price_subscription", remove)
    request = interaction(NS(id=456), guild_id=200)
    asyncio.run(gateway.price_set.callback(request, "Fixture", 1000))
    write.assert_called_once()
    assert write.call_args.args[0] == 456
    asyncio.run(gateway.price_remove.callback(request, "Fixture"))
    get_subs.assert_called_once_with(456)
    assert remove.call_args.args[0] == 456
