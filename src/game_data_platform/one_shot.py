"""Run the existing collectors and notification outboxes once, without Airflow."""
import asyncio
import json
import os
from collections import Counter
from datetime import datetime, timezone

import discord

from .discord_patch_notification_dispatcher import dispatch_one_patch_notification
from .discord_patch_notification_service import enqueue_pending_patch_notifications
from .discord_price_notification_dispatcher import dispatch_one_price_notification
from .patch_pipeline import run_patch_pipeline
from .price_collector import collect_game_prices


async def drain(dispatch, client, limit=100):
    counts = Counter()
    for _ in range(limit):
        outcome = await dispatch(client)
        if outcome == "empty":
            return dict(counts)
        counts[outcome] += 1
    counts["limit_reached"] = 1
    return dict(counts)


async def deliver(record):
    token = os.environ.get("DISCORD_BOT_TOKEN")
    if not token:
        raise ValueError("DISCORD_BOT_TOKEN not configured")
    # The existing senders fall back to REST for channel/user lookups.
    async with discord.Client(intents=discord.Intents.none()) as client:
        await client.login(token)
        for kind, dispatcher in (
            ("patch_delivery", dispatch_one_patch_notification),
            ("price_delivery", dispatch_one_price_notification),
        ):
            await record(kind, dispatcher, client)


async def run():
    report = {}

    async def capture(name, fn, *args):
        try:
            report[name] = await asyncio.to_thread(fn, *args)
        except Exception as exc:
            report[name] = {"error": type(exc).__name__}

    async def record(name, fn, client):
        try:
            report[name] = await drain(fn, client)
        except Exception as exc:
            report[name] = {"error": type(exc).__name__}

    def patches():
        limit = int(os.environ.get("ONE_SHOT_PATCH_LLM_PROCESS_LIMIT", "").strip() or "6")
        if limit < 1:
            raise ValueError("ONE_SHOT_PATCH_LLM_PROCESS_LIMIT must be positive")
        result = run_patch_pipeline(llm_process_limit=limit)
        return {key: result[key] for key in ("status", "collection_failures")}

    await capture("patch", patches)
    await capture("patch_outbox", enqueue_pending_patch_notifications)
    await capture("price", collect_game_prices)
    price_checked_at = (datetime.now(timezone.utc).isoformat()
                        if report["price"].get("success") else None)
    try:
        await deliver(record)
    except Exception as exc:
        report["discord"] = {"error": type(exc).__name__}
    failure = (
        report["patch"].get("status") != "success"
        or report["price"].get("failed", 0)
        or any(
            any(value.get(key) for key in ("error", "failed", "retry", "stale", "limit_reached"))
            for value in report.values()
        )
    )
    print(json.dumps({"status": "needs_attention" if failure else "success", "price_checked_at": price_checked_at,
                      "finished_at": datetime.now(timezone.utc).isoformat(), **report}))
    return int(bool(failure))


if __name__ == "__main__":
    raise SystemExit(asyncio.run(run()))
