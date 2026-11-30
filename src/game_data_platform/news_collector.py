from collections import Counter
from datetime import datetime, timezone
import logging
import re

import httpx

from game_data_platform.steam import get_news_for_app
from game_data_platform.storage import get_games, get_steam_news_anchor, save_steam_news_batch


logger = logging.getLogger(__name__)
MAX_NEWS_REQUEST_COUNT = 100
MAX_NEWS_REQUESTS = 4
# Neither PostgreSQL text nor JSONB can store NUL or an unpaired surrogate.
INVALID_TEXT = re.compile(r"[\x00\ud800-\udfff]")


def _news_record(app_id: int, item: dict, collected_at: datetime) -> dict:
    if not isinstance(item, dict):
        raise ValueError("invalid_item")
    for key in ("gid", "title", "url"):
        if not isinstance(item.get(key), str) or not item[key].strip():
            raise ValueError(f"invalid_{key}")
    for key in ("author", "contents", "feedlabel", "feedname"):
        if item.get(key) is not None and not isinstance(item[key], str):
            raise ValueError(f"invalid_{key}")
    if not isinstance(item.get("is_external_url", False), bool):
        raise ValueError("invalid_is_external_url")
    feed_type = item.get("feed_type")
    if feed_type is not None and (type(feed_type) is not int or not -(2**31) <= feed_type < 2**31):
        raise ValueError("invalid_feed_type")
    tags = item.get("tags")
    if tags is not None and (not isinstance(tags, list) or not all(isinstance(t, str) for t in tags)):
        raise ValueError("invalid_tags")
    fields = ("gid", "title", "url", "author", "contents", "feedlabel", "feedname")
    strings = [item[key] for key in fields if item.get(key) is not None]
    if any(INVALID_TEXT.search(value) for value in strings + (tags or [])):
        raise ValueError("invalid_text")
    if type(item.get("date")) is not int:
        raise ValueError("invalid_date")
    try:
        published_at = datetime.fromtimestamp(item["date"], tz=timezone.utc)
    except (ValueError, OverflowError, OSError):
        raise ValueError("invalid_date") from None
    return {
        "app_id": app_id,
        "steam_gid": item["gid"],
        "title": item["title"],
        "url": item["url"],
        "is_external_url": item.get("is_external_url", False),
        "author": item.get("author"),
        "contents": item.get("contents"),
        "feed_label": item.get("feedlabel"),
        "feed_name": item.get("feedname"),
        "feed_type": item.get("feed_type"),
        "published_at": published_at,
        "tags": item.get("tags", []),
        "collected_at": collected_at,
    }


def collect_news_for_game(game: dict, count: int = 20) -> dict:
    """Save valid articles. Once the anchor advances, rejected articles may fall outside later windows."""
    if not 1 <= count <= MAX_NEWS_REQUEST_COUNT:
        raise ValueError("Steam news count must be between 1 and 100")

    app_id = game["steam_app_id"]
    anchor = get_steam_news_anchor(game["game_id"])
    collected_at = datetime.now(timezone.utc)
    records = {}
    invalid_items = Counter()
    components = []
    request_counts = []
    gap_detected = False
    gap_reason = None
    continuity = "initial" if anchor is None else "overlap"
    error = None

    while True:
        request_counts.append(count)
        try:
            items = get_news_for_app(app_id=app_id, count=count)
        except httpx.HTTPStatusError as exc:
            error = f"HTTP {exc.response.status_code}"
            break
        except (httpx.RequestError, ValueError, OverflowError, OSError) as exc:
            error = type(exc).__name__
            break

        batch_ids = set()
        previous_size = len(records)
        for item in items:
            try:
                record = _news_record(app_id, item, collected_at)
            except ValueError as exc:
                invalid_items[str(exc)] += 1
                continue
            gid = record["steam_gid"]
            batch_ids.add(gid)
            records.setdefault(gid, record)

        if anchor is None:
            break

        anchor_date, anchor_ids = anchor
        # Each response is a window. A later window may bridge two earlier,
        # disjoint windows even if every GID in the bridge was already fetched.
        previous_components = len(components)
        connected = batch_ids.copy()
        separate = []
        for component in components:
            if component.isdisjoint(batch_ids):
                separate.append(component)
            else:
                connected.update(component)
        components = separate + [connected] if connected else separate
        overlaps = not anchor_ids.isdisjoint(records)
        # A full response ending at the anchor timestamp may split tied items.
        covers_boundary = (not gap_detected and len(items) < count) or any(
            record["published_at"] < anchor_date for record in records.values()
        )
        if len(components) == 1 and overlaps and covers_boundary:
            continuity = "overlap"
            break

        gap_detected = True
        continuity = "unresolved"
        if not batch_ids:
            gap_reason = "invalid_response" if items else "empty_response"
            break
        if len(records) == previous_size and len(components) >= previous_components:
            gap_reason = "repeated_response"
            break
        if count == MAX_NEWS_REQUEST_COUNT or len(request_counts) == MAX_NEWS_REQUESTS:
            gap_reason = "request_limit"
            break
        count = min(count * 2, MAX_NEWS_REQUEST_COUNT)

    # Keep fetched data even when a wider request failed. Storage errors propagate.
    inserted = save_steam_news_batch(app_id, list(records.values()))
    if error:
        status = "partial" if records else "failed"
        continuity = "unresolved" if gap_detected else "unknown"
        if gap_detected:
            gap_reason = "wider_request_failed"
    elif invalid_items:
        status = "partial" if records else "failed"
    else:
        status = "partial" if continuity == "unresolved" else "success"

    result = {
        "steam_app_id": app_id,
        "name": game["name"],
        "status": status,
        "fetched": len(records),
        "inserted": inserted,
        "request_counts": request_counts,
        "gap_detected": gap_detected,
        "gap_reason": gap_reason,
        "continuity": continuity,
        "error": error,
        "invalid_items": invalid_items.total(),
        "invalid_item_errors": dict(invalid_items),
    }
    log = logger.info if status == "success" else logger.warning
    log("Steam news collection: %s", result)
    return result


def collect_news(games: list[dict], count: int = 20) -> list[dict]:
    return [collect_news_for_game(game, count=count) for game in games]


def main() -> None:
    collect_news(get_games())
