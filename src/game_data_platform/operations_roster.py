"""Notification subscriptions as shown on the operations dashboard."""
from datetime import datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
import tempfile

from . import compose_db

PRICE = """
SELECT s.id, s.discord_user_id, s.game_id, s.country_code, g.name AS game,
       g.header_image_url AS image, g.steam_app_id, s.target_price,
       p.final_price, p.currency, p.price_status, p.checked_at
FROM discord_price_subscriptions s
JOIN games g ON g.game_id = s.game_id
LEFT JOIN game_price_current p ON p.game_id = s.game_id
  AND p.country_code = s.country_code AND p.provider = 'steam'
WHERE s.is_active {only}
ORDER BY g.name, s.discord_user_id
"""
PATCH = """
SELECT s.id, s.guild_id, s.game_id, g.name AS game, g.header_image_url AS image, g.steam_app_id, c.channel_id,
       s.start_after_patch_id IS NOT NULL AS ready
FROM discord_patch_game_subscriptions s
JOIN games g ON g.game_id = s.game_id
JOIN discord_patch_channels c ON c.guild_id = s.guild_id
WHERE true {only}
ORDER BY g.name, c.channel_id
"""
# What cancelling affects. Open jobs are re-checked by the bot just before sending.
PRICE_IMPACT = """
SELECT count(*) FILTER (WHERE status IN ('pending', 'retry', 'processing')) AS open,
       count(*) FILTER (WHERE status = 'sent') AS sent
FROM discord_price_notification_outbox WHERE subscription_id = {id}
"""
PATCH_IMPACT = """
SELECT count(*) FILTER (WHERE o.status IN ('pending', 'retry', 'processing')) AS open,
       count(*) FILTER (WHERE o.status = 'sent') AS sent
FROM discord_patch_notification_outbox o
JOIN game_patches p ON p.id = o.patch_id
JOIN discord_patch_game_subscriptions s ON s.guild_id = o.guild_id AND s.game_id = p.game_id
WHERE s.id = {id}
"""
CACHED_PRICE = ("owner", "game", "image", "currency", "target", "current", "gap", "reached", "checked_at")
CACHED_PATCH = ("channel", "game", "image", "ready")
# The only image host allowed by the page's Content-Security-Policy.
IMAGE_HOST = "https://shared.akamai.steamstatic.com"
# Steam's Korean store does not list Overwatch, so no header is ever collected for it.
# The page draws its own emblem instead, recoloured for light and dark.
LOGOS = {2357570: "overwatch"}


def mask(value):
    return "…" + str(value)[-6:]


def money(value, currency):
    if value is None:
        return None
    value = Decimal(value)
    suffix = "원" if currency == "KRW" else (f" {currency}" if currency else "")
    return (f"{value:,.0f}" if value == value.to_integral_value() else f"{value:,.2f}") + suffix


def image(row):
    """The Steam header collected with the game; the page draws a letter without one."""
    url = row.get("image") or ""
    return url if url.startswith(IMAGE_HOST + "/") else LOGOS.get(row.get("steam_app_id"))


def price_row(row):
    # The bot supports KR/KRW targets only; never label another country as won.
    currency = "KRW" if row["country_code"] == "KR" else None
    current = money(row["final_price"], row["currency"])
    if current is None:
        current = {"free": "무료", "unavailable": "판매 정보 없음"}.get(row["price_status"])
    comparable = row["final_price"] is not None and row["currency"] == currency
    gap = Decimal(row["final_price"]) - Decimal(row["target_price"]) if comparable else None
    return {
        "image": image(row),
        "id": row["id"], "user_id": row["discord_user_id"], "game_id": row["game_id"],
        "country_code": row["country_code"], "game": row["game"],
        "owner": mask(row["discord_user_id"]), "owner_full": str(row["discord_user_id"]),
        "currency": currency, "target_value": int(row["target_price"]),
        "target": money(row["target_price"], currency), "current": current,
        "gap": money(gap, currency) if gap is not None and gap > 0 else None,
        "reached": gap is not None and gap <= 0,
        "checked_at": row["checked_at"],
    }


def patch_row(row):
    return {
        "image": image(row),
        "id": row["id"], "guild_id": row["guild_id"], "game_id": row["game_id"],
        "game": row["game"], "ready": row["ready"],
        "channel": mask(row["channel_id"]), "channel_full": str(row["channel_id"]),
        "channel_url": f"https://discord.com/channels/{row['guild_id']}/{row['channel_id']}",
    }


def find(kind: str, subscription_id: int) -> dict | None:
    """One live subscription and what its cancellation would affect."""
    query, impact, convert = {
        "price": (PRICE, PRICE_IMPACT, price_row),
        "patch": (PATCH, PATCH_IMPACT, patch_row),
    }[kind]
    subscription_id = int(subscription_id)
    found = compose_db.read(
        row=query.format(only=f"AND s.id = {subscription_id}"),
        impact=impact.format(id=subscription_id),
    )
    if not found["row"]:
        return None
    return {**convert(found["row"][0]), "impact": found["impact"][0]}


def read_roster(cache_path: Path):
    try:
        rows = compose_db.read(price=PRICE.format(only=""), patch=PATCH.format(only=""))
        roster = {
            "read_at": datetime.now(timezone.utc).isoformat(),
            "price": [price_row(row) for row in rows["price"]],
            "patch": [patch_row(row) for row in rows["patch"]],
        }
    except compose_db.DatabaseUnavailable:
        return _cached(cache_path)
    _save(cache_path, roster)
    return {**roster, "state": "live"}


def _cached(cache_path: Path):
    try:
        if cache_path.is_symlink() or cache_path.stat().st_size > 1_000_000:
            raise ValueError("Invalid local snapshot")
        cached = json.loads(cache_path.read_text(encoding="utf-8"))
        # Only known display fields: a snapshot never carries an actionable id.
        return {
            "state": "cached", "read_at": cached["read_at"],
            "price": [{key: row.get(key) for key in CACHED_PRICE} for row in cached["price"]],
            "patch": [{key: row.get(key) for key in CACHED_PATCH} for row in cached["patch"]],
        }
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {"state": "offline", "price": [], "patch": [], "read_at": None}


def _save(cache_path: Path, roster: dict):
    """Keep masked display values only, readable by this user only."""
    snapshot = {
        "read_at": roster["read_at"],
        "price": [{key: row[key] for key in CACHED_PRICE} for row in roster["price"]],
        "patch": [{key: row[key] for key in CACHED_PATCH} for row in roster["patch"]],
    }
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=cache_path.parent,
                                         prefix=".ops-", delete=False) as handle:
            json.dump(snapshot, handle, ensure_ascii=False)
        tmp = Path(handle.name)
        try:
            tmp.replace(cache_path)
        finally:
            tmp.unlink(missing_ok=True)
    except OSError:
        pass  # A locked-down log folder does not block the live dashboard.
