import asyncio
import re
from urllib.parse import urlsplit

import discord

from sqlalchemy import and_, func, select

from game_data_platform.database import SessionLocal
from game_data_platform.models import (
    Game,
    GamePatch,
    GamePatchProcessing,
    DiscordPatchChannel,
    DiscordPatchGameSubscription,
    DiscordPatchNotificationOutbox,
)
from game_data_platform.discord_patch_notification_service import (
    get_ready_korean_content,
)
from game_data_platform.discord_patch_notification_worker import save_season_delivery_progress
from game_data_platform.season_patch_delivery import publish_season, season_details
from game_data_platform.web.presentation import normalize_patch_title

def format_patch_embed(notification: dict) -> discord.Embed:
    """Game, version and up to three Korean change lines, readable without opening a file.

    Shows the stored summary. Without one it quotes the start of the Korean
    body, or leaves only the original link; nothing is generated here.
    """
    def safe(value, limit):
        value = " ".join(str(value).split())
        escaped = discord.utils.escape_mentions(discord.utils.escape_markdown(value))
        if len(escaped) <= limit:
            return escaped
        return escaped[:limit - 1].rstrip("\\") + "…"

    raw_url = str(notification.get("source_url") or "").strip()
    try:
        u = urlsplit(raw_url)
        valid = (u.scheme in ("https", "http") and u.hostname
                 and not u.username and not u.password and len(raw_url) <= 500
                 and not any(c.isspace() or c in "<>`" for c in raw_url))
    except ValueError:
        valid = False
    url = raw_url if valid else None

    game = str(notification.get("game_name") or "알 수 없는 게임")
    title = normalize_patch_title(
        game, notification.get("translated_title"),
        str(notification.get("patch_title") or "새 패치노트"),
    )
    heading = safe(title, 170)
    if game.casefold() not in title.casefold():
        heading = f"{safe(game, 70)} · {heading}"
    embed = discord.Embed(title=heading, url=url, colour=0x1F5FAE)

    summary = str(notification.get("summary") or "").strip()
    points = []
    for line in (summary or str(notification.get("korean_content") or "")).splitlines():
        text = re.sub(r"^\s*(?:[-*•]|\d+[.)])\s+", "", line).strip()
        if text:
            points.append(f"• {safe(text, 320)}")
        if len(points) == 3:
            break
    if points:
        label = "핵심 변경" if summary else "본문 일부"
        embed.description = "\n".join([f"**{label}**", *points])
    elif url is None:
        embed.description = "표시할 본문과 원문 링크가 없습니다."
    if url:
        link = url.replace("(", "%28").replace(")", "%29")
        embed.add_field(name="원문", value=f"[전체 패치노트 보기]({link})", inline=False)
    return embed


class PatchDeliveryNotEligible(Exception):
    """구독 해제, 채널 설정 삭제 등으로 발송 대상이 아님."""


class PatchContentNotReady(Exception):
    """최신 한국어 패치 본문이 준비되지 않음."""


class PatchDeliveryChannelChanged(Exception):
    """채널 조회 중 설정이 변경되어 새 채널에서 재시도해야 함."""


def load_patch_notification_delivery(
    notification_id: int,
    attempt_count: int,
) -> dict:
    """발송 직전 최신 DB 상태를 확인하고 메시지 데이터를 조회한다."""

    statement = (
        select(
            DiscordPatchNotificationOutbox.id.label("notification_id"),
            DiscordPatchNotificationOutbox.patch_id,
            DiscordPatchNotificationOutbox.season_delivery_progress,
            DiscordPatchNotificationOutbox.guild_id,
            DiscordPatchChannel.channel_id,
            Game.name.label("game_name"),
            GamePatch.title.label("patch_title"),
            GamePatch.source_url,
            GamePatch.content_text,
            GamePatch.source_language,
            GamePatchProcessing.source_content_hash,
            GamePatchProcessing.translation_status,
            GamePatchProcessing.summary_status,
            GamePatchProcessing.summary,
            GamePatchProcessing.translated_title,
            GamePatchProcessing.translated_content,
        )
        .select_from(DiscordPatchNotificationOutbox)
        .join(
            GamePatch,
            GamePatch.id == DiscordPatchNotificationOutbox.patch_id,
        )
        .join(
            Game,
            Game.game_id == GamePatch.game_id,
        )
        .join(
            DiscordPatchChannel,
            DiscordPatchChannel.guild_id
            == DiscordPatchNotificationOutbox.guild_id,
        )
        .join(
            DiscordPatchGameSubscription,
            and_(
                DiscordPatchGameSubscription.guild_id
                == DiscordPatchNotificationOutbox.guild_id,
                DiscordPatchGameSubscription.game_id
                == GamePatch.game_id,
                DiscordPatchGameSubscription.start_after_patch_id
                .is_not(None),
                GamePatch.id
                > DiscordPatchGameSubscription.start_after_patch_id,
            ),
        )
        .outerjoin(
            GamePatchProcessing,
            and_(
                GamePatchProcessing.patch_id == GamePatch.id,
                GamePatchProcessing.target_language == "ko",
            ),
        )
        .where(
            DiscordPatchNotificationOutbox.id == notification_id,
            DiscordPatchNotificationOutbox.status == "processing",
            DiscordPatchNotificationOutbox.attempt_count == attempt_count,
            DiscordPatchNotificationOutbox.lease_until > func.clock_timestamp(),
        )
    )

    with SessionLocal() as session:
        row = session.execute(statement).mappings().one_or_none()

    if row is None:
        raise PatchDeliveryNotEligible(
            "Outbox lease, subscription or channel is no longer valid"
        )

    delivery = dict(row)

    korean_content = get_ready_korean_content(delivery)

    if korean_content is None:
        raise PatchContentNotReady(
            "Current Korean patch content is not ready"
        )

    # get_ready_korean_content already matched the stored hash to the current source.
    if delivery.get("summary_status") != "completed":
        delivery["summary"] = None
    delivery["korean_content"] = korean_content
    return delivery


async def send_patch_channel_notification(
    client: discord.Client,
    notification: dict,
) -> int:
    """현재 구독 채널로 한국어 패치 카드를 발송한다."""

    claim = (
        int(notification["notification_id"]),
        int(notification["attempt_count"]),
    )
    delivery = await asyncio.to_thread(load_patch_notification_delivery, *claim)
    channel_id = int(delivery["channel_id"])

    channel = None
    lookup_error = None
    try:
        channel = client.get_channel(channel_id)
        if channel is None:
            channel = await client.fetch_channel(channel_id)
    except discord.HTTPException as exc:
        # The old channel may have been deleted during a settings change.
        lookup_error = exc

    delivery = await asyncio.to_thread(load_patch_notification_delivery, *claim)
    if int(delivery["channel_id"]) != channel_id:
        raise PatchDeliveryChannelChanged("Patch notification channel changed during lookup")
    if lookup_error is not None:
        raise lookup_error

    # 다른 서버나 메시지 전송 불가능한 채널로 발송 방지
    if (
        getattr(getattr(channel, "guild", None), "id", None)
        != int(delivery["guild_id"])
        or not callable(getattr(channel, "send", None))
    ):
        raise PatchDeliveryNotEligible(
            "Configured channel is not a sendable channel in the guild"
        )

    card = format_patch_embed(delivery)
    details = season_details(delivery)
    if details or delivery.get("season_delivery_progress"):
        return await publish_season(client, channel, card, delivery, claim, details, save_season_delivery_progress)

    allowed_mentions = discord.AllowedMentions.none()
    try:
        sent_message = await channel.send(embed=card, allowed_mentions=allowed_mentions)
    except discord.Forbidden as exc:
        if exc.code != 50013:
            raise
        # Retry only an explicit permission rejection, never an uncertain send.
        parts = (card.title, card.description, card.url)
        sent_message = await channel.send(
            content="\n".join(part for part in parts if part),
            allowed_mentions=allowed_mentions,
        )
    return sent_message.id
