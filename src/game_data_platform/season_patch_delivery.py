"""Resumable Discord season delivery; all I/O stays in the existing outbox worker."""
import asyncio
import hashlib
import re

import discord

ROLE = re.compile(r"^(?:탱커|돌격|공격|지원|tank|damage|support)(?:\s|$)", re.I)
SECTION = re.compile(r"^#{1,6}\s+(.+)$")
MAX_DETAILS = 8


def season_details(delivery):
    body = str(delivery.get("korean_content") or "")
    title = " ".join(str(delivery.get(key) or "") for key in ("patch_title", "translated_title"))
    if len(body) < 3600 or not re.search(r"\bseason\b|시즌", title, re.I):
        return []
    role, hero, groups = "시즌 변경", "", {}
    for line in body.splitlines():
        text = line.strip()
        if not text:
            continue
        headline = SECTION.match(text)
        candidate = (headline[1] if headline else text).lstrip("*").rstrip("*:").strip()
        standalone_role = bool(ROLE.match(candidate)) and len(candidate) < 24
        if standalone_role:
            role, hero = candidate, ""
        elif headline or (text.startswith("**") and text.endswith("**") and len(candidate) <= 45):
            hero = candidate
        else:
            groups.setdefault((role, hero), []).append(text)
    details, current = [], ""
    for (role, hero), lines in groups.items():
        title = discord.utils.escape_mentions(discord.utils.escape_markdown(
            f"{role} · {hero}" if hero else role
        ))[:80]
        for line in lines:
            entry = discord.utils.escape_mentions(discord.utils.escape_markdown(line))
            if len(entry) > 1100:
                entry = entry[:1099].rstrip("\\") + "…"
            block = f"**{title}**\n{entry}"
            if current and len(current) + len(block) + 2 > 1250:
                details.append(current)
                current = ""
            if not current:
                current = block
            else:
                current += "\n\n" + block
    if current:
        details.append(current)
    if len(details) > MAX_DETAILS:
        details = details[:MAX_DETAILS]
        details[-1] += "\n\n나머지 변경은 메인 카드의 원문에서 확인해 주세요."
    return details


class UncertainSeasonProgress(ValueError):
    """Stop automatic resending if Discord acknowledgement cannot be reconstructed."""


async def publish_season(client, channel, card, delivery, claim, details, persist):
    job_id, attempt = claim
    channel_id = int(delivery["channel_id"])
    progress = dict(delivery.get("season_delivery_progress") or {})
    if progress.get("channel") not in (None, channel_id):
        raise UncertainSeasonProgress("Season delivery target changed after work began")
    fingerprint = hashlib.sha256("\n".join(details).encode()).hexdigest()
    if progress.get("fingerprint") not in (None, fingerprint):
        raise UncertainSeasonProgress("Season details changed after work began")

    async def save(**updates):
        progress.update(updates)
        progress.update(channel=channel_id, fingerprint=fingerprint)
        if not await asyncio.to_thread(persist, job_id, attempt, dict(progress)):
            raise RuntimeError("Season delivery lease expired before checkpoint")

    allowed = discord.AllowedMentions.none()
    me = getattr(getattr(client, "user", None), "id", None)

    async def find(container, marker, embed=False):
        try:
            async for message in container.history(limit=80):
                if getattr(getattr(message, "author", None), "id", None) != me or me is None:
                    continue
                if embed:
                    if any(getattr(e.footer, "text", None) == marker for e in message.embeds):
                        return message
                elif message.content.endswith(marker):
                    return message
        except discord.Forbidden as exc:
            raise UncertainSeasonProgress("Cannot verify earlier delivery without History permission") from exc
        return None

    main_marker = f"시즌 알림 · ref {job_id}"
    main_id = progress.get("main_id")
    if not main_id:
        if progress.get("main_started"):
            main = await find(channel, main_marker, embed=True)
            if main is None:
                raise UncertainSeasonProgress("Earlier main-card attempt cannot be verified")
        else:
            await save(main_started=True)
            card.set_footer(text=main_marker)
            card.add_field(name="시즌 상세", value="권한이 허용되면 이 글의 스레드에 역할별 변경을 이어서 올려요. 전문은 원문을 확인하세요.", inline=False)
            try:
                main = await channel.send(embed=card, allowed_mentions=allowed, nonce=f"s{job_id}m")
            except discord.Forbidden as exc:
                if exc.code != 50013:
                    raise
                # An explicit permission failure means no embed was created.
                plain = "\n".join(part for part in (card.title, card.description, card.url) if part)
                main = await channel.send(content=plain, allowed_mentions=allowed, nonce=f"s{job_id}f")
                await save(main_id=main.id, outcome="permission_fallback")
                return main.id
        main_id = main.id
        await save(main_id=main_id)

    if progress.get("outcome") == "permission_fallback":
        return main_id

    thread_id = progress.get("thread_id")
    try:
        if thread_id is None:
            # Discord's thread-from-message ID is the parent message ID.
            await save(thread_started=True)
            try:
                thread = await client.fetch_channel(main_id)
            except discord.NotFound:
                thread = await channel.get_partial_message(main_id).create_thread(
                    name="시즌 패치 · 역할별 상세", auto_archive_duration=1440,
                )
            if int(thread.id) != main_id or int(getattr(thread, "parent_id", 0)) != channel_id:
                raise UncertainSeasonProgress("Returned season thread has mismatched parent")
            thread_id = thread.id
            await save(thread_id=thread_id)
        else:
            thread = await client.fetch_channel(thread_id)
            if int(getattr(thread, "parent_id", 0)) != channel_id:
                raise UncertainSeasonProgress("Saved season thread has mismatched parent")

        sent = dict(progress.get("detail_ids", {}))
        for index, text in enumerate(details):
            key = str(index)
            if key in sent:
                continue
            marker = f"-# ref {job_id}/{index+1}"
            if progress.get("detail_started") == index:
                message = await find(thread, marker)
                if message is None:
                    raise UncertainSeasonProgress("Earlier detail attempt cannot be verified")
            else:
                await save(detail_started=index)
                message = await thread.send(f"{text}\n\n{marker}", allowed_mentions=allowed, nonce=f"s{job_id}d{index}")
            sent[key] = message.id
            await save(detail_ids=sent, detail_started=None)
    except discord.Forbidden:
        await save(outcome="permission_fallback")
    return main_id
