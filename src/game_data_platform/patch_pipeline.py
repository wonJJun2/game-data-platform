import logging

import psycopg
from sqlalchemy.exc import SQLAlchemyError

from game_data_platform.storage import get_subscribed_patch_games
from game_data_platform.news_collector import collect_news
from game_data_platform.overwatch_collector import collect_overwatch_patch_notes
from game_data_platform.pubg_collector import collect_pubg_patch_notes
from game_data_platform.patch_processor import process_patch_detection
from game_data_platform.patch_sync import OVERWATCH_STEAM_APP_ID, PUBG_STEAM_APP_ID, sync_game_patches
from game_data_platform.patch_llm_processor import run_patch_llm_processing

logger = logging.getLogger(__name__)


def _run_stage(name, operation, *args, **kwargs):
    logger.info("Patch pipeline stage: %s", name)
    try:
        return operation(*args, **kwargs)
    except (psycopg.Error, SQLAlchemyError) as exc:
        raise RuntimeError(f"Patch pipeline database failure at {name} ({type(exc).__name__})") from None


def run_patch_pipeline(llm_process_limit: int = 0) -> dict:
    games = _run_stage("subscribed_games", get_subscribed_patch_games)
    app_ids = {game["steam_app_id"] for game in games}
    steam = _run_stage("steam_collection", collect_news, games, count=20) if games else []
    detection = _run_stage("steam_detection", process_patch_detection) if games else {"total": 0}
    pubg = (
        _run_stage("pubg_collection", collect_pubg_patch_notes)
        if PUBG_STEAM_APP_ID in app_ids
        else {"candidates": 0, "collected": 0, "unchanged": 0, "failed": 0, "skipped": 0}
    )
    overwatch = (
        _run_stage("overwatch_collection", collect_overwatch_patch_notes)
        if OVERWATCH_STEAM_APP_ID in app_ids
        else {"locales": [], "fetched": 0, "inserted": 0, "failed": 0}
    )
    synced = _run_stage("patch_sync", sync_game_patches) if games else {"total_synced": 0}
    llm = (
        _run_stage("llm_processing", run_patch_llm_processing, process_limit=llm_process_limit)
        if games
        else {"processed": 0, "succeeded": 0, "failed": 0, "superseded": 0}
    )

    failures = {
        "steam": sum(game["status"] != "success" for game in steam),
        "pubg": pubg["failed"],
        "overwatch": overwatch["failed"],
    }
    targets = {"steam": len(games), "pubg": pubg["candidates"], "overwatch": len(overwatch["locales"])}
    collected = (
        any(game["status"] != "failed" for game in steam)
        or pubg["candidates"] > pubg["failed"]
        or targets["overwatch"] > overwatch["failed"]
        or overwatch["fetched"] > 0
    )
    collection_status = "success"
    if any(failures.values()):
        collection_status = "partial" if collected else "failed"

    status = collection_status
    if status == "success" and (llm["failed"] or llm.get("client_error")):
        status = "partial"

    result = {
        "status": status,
        "collection_status": collection_status,
        "collection_targets": targets,
        "collection_failures": failures,
        "steam_collection": steam,
        "steam_detection": detection,
        "pubg_collection": pubg,
        "overwatch_collection": overwatch,
        "patch_sync": synced,
        "llm_processing": llm,
    }
    logger.info("Patch pipeline result: %s", result)
    return result


def main() -> int:
    result = run_patch_pipeline()
    print(result)
    return 0 if result["status"] == "success" else 1
