from datetime import datetime, timezone
import logging

import httpx

from game_data_platform.steam import get_news_for_app
from game_data_platform.storage import get_games, get_steam_news_anchor, save_steam_news


logger = logging.getLogger(__name__)
MAX_NEWS_REQUEST_COUNT = 100


def _news_record(app_id: int, item: dict, collected_at: datetime) -> dict:
    if not isinstance(item, dict):
        raise ValueError("Invalid Steam news item")
    if not all(isinstance(item.get(key), str) and item[key] for key in ("gid", "title", "url")):
        raise ValueError("Invalid Steam news ID, title or URL")
    if type(item.get("date")) is not int:
        raise ValueError("Invalid Steam news timestamp")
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
        "published_at": datetime.fromtimestamp(item["date"], tz=timezone.utc),
        "tags": item.get("tags", []),
        "collected_at": collected_at,
    }


def collect_news_for_game(game: dict, count: int = 20) -> dict:
    if not 1 <= count <= MAX_NEWS_REQUEST_COUNT:
        raise ValueError("Steam news count must be between 1 and 100")

    app_id = game["steam_app_id"]
    anchor = get_steam_news_anchor(game["game_id"])
    collected_at = datetime.now(timezone.utc)
    records = {}
    request_counts = []
    gap_detected = False
    gap_reason = None
    continuity = "initial" if anchor is None else "overlap"
    error = None

    while True:
        request_counts.append(count)
        try:
            items = get_news_for_app(app_id=app_id, count=count)
            batch = [_news_record(app_id, item, collected_at) for item in items]
        except httpx.HTTPStatusError as exc:
            error = f"HTTP {exc.response.status_code}"
            break
        except (httpx.RequestError, ValueError, OverflowError, OSError) as exc:
            error = type(exc).__name__
            break

        new_ids = False
        for record in batch:
            gid = record["steam_gid"]
            if gid not in records:
                records[gid] = record
                new_ids = True

        if anchor is None:
            break

        anchor_date, anchor_ids = anchor
        overlaps = any(record["steam_gid"] in anchor_ids for record in batch)
        # A full response ending at the anchor timestamp may split tied items.
        covers_boundary = (not gap_detected and len(batch) < count) or any(
            record["published_at"] < anchor_date for record in batch
        )
        if overlaps and covers_boundary:
            continuity = "overlap"
            break

        gap_detected = True
        continuity = "unresolved"
        if not batch:
            gap_reason = "empty_response"
            break
        if not new_ids:
            gap_reason = "repeated_response"
            break
        if count == MAX_NEWS_REQUEST_COUNT:
            gap_reason = "request_limit"
            break
        count = min(count * 2, MAX_NEWS_REQUEST_COUNT)

    # Keep fetched data even when a wider request failed. Storage errors propagate.
    inserted = sum(save_steam_news(record) for record in records.values())
    if error:
        status = "partial" if records else "failed"
        continuity = "unresolved" if gap_detected else "unknown"
        if gap_detected:
            gap_reason = "wider_request_failed"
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
    }
    log = logger.info if status == "success" else logger.warning
    log("Steam news collection: %s", result)
    return result


def collect_news(games: list[dict], count: int = 20) -> list[dict]:
    return [collect_news_for_game(game, count=count) for game in games]


def main() -> None:
    collect_news(get_games())
