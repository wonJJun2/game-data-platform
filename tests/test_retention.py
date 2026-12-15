"""Retention on disposable data: what is emptied, what stays, what is never resent."""
from datetime import date, datetime, timedelta, timezone
import json
import os
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select, text, update

from game_data_platform import compose_db, retention, storage
from game_data_platform import discord_patch_notification_service as service
from game_data_platform import discord_patch_subscription_service as subscriptions
from game_data_platform.models import (
    DiscordPatchChannel, DiscordPatchGameSubscription, DiscordPatchNotificationOutbox,
    DiscordPriceSubscription, Game, GamePatch, GamePatchProcessing, GamePriceCurrent,
    OverwatchPatchNote, SteamNews, SteamNewsPatchDetection,
)
from game_data_platform.patch_detector import DETECTOR_VERSION
from game_data_platform.patch_llm_processor import needs_processing
from game_data_platform.patch_sync import sync_game_patches
from game_data_platform.text_utils import make_content_hash

NOW = datetime.now(timezone.utc)
OLD = NOW - timedelta(days=45)
BODY = "한국어 패치 본문입니다."
NOTE = {"source_patch_id": "ow-old", "locale": "ko-KR", "source_date": date(2026, 1, 1),
        "label_text": "l", "title": "오버워치 패치", "content_text": BODY, "content_html": "<p>b</p>",
        "detected_language": "ko", "source_url": "https://example.test/ow"}


@pytest.fixture(autouse=True)
def folders(tmp_path, monkeypatch):
    monkeypatch.setattr(retention, "LOGS", tmp_path / "logs")
    monkeypatch.setattr(retention, "BACKUPS", tmp_path / "backups")
    (tmp_path / "logs").mkdir()
    return tmp_path


def log(name, at):
    path = retention.LOGS / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("log", encoding="utf-8")
    os.utime(path, (at.timestamp(), at.timestamp()))
    return path


def test_only_old_collection_logs_are_selected(folders):
    log("collect-once-old.log", OLD)
    log("collect-once-new.log", NOW)
    log("dag_id=patch_collection/run/task/attempt=1.log", OLD)
    log("dag_id=hello/run/1.log", OLD)
    log("operations-roster.json", OLD)
    outside = folders / "outside.log"
    outside.write_text("keep", encoding="utf-8")
    (retention.LOGS / "collect-once-link.log").symlink_to(outside)
    assert [item["path"] for item in retention.expired_logs(retention.default_cutoff())] == [
        "collect-once-old.log", "dag_id=patch_collection/run/task/attempt=1.log"]


def test_cutoff_is_thirty_days_before_kst_midnight():
    now = datetime(2026, 12, 15, 16, 0, tzinfo=timezone.utc)  # 12-16 01:00 KST
    assert retention.default_cutoff(now).isoformat() == "2026-11-16T00:00:00+09:00"


@pytest.fixture
def data(compose_database, monkeypatch):
    for module in (service, subscriptions, storage):
        monkeypatch.setattr(module, "SessionLocal", compose_database.sessions)
    monkeypatch.setattr(storage, "get_connection", compose_database.connect)
    monkeypatch.setattr(retention, "dump_database", lambda path: path.write_bytes(b"dump"))
    monkeypatch.setattr(retention, "verify_dump", lambda path: None)
    with compose_database.sessions.begin() as s:
        s.add_all([Game(game_id=1, steam_app_id=2357570, name="Overwatch", created_at=OLD),
                   Game(game_id=2, steam_app_id=578080, name="PUBG", created_at=OLD)])
        s.add(DiscordPatchChannel(guild_id=9, channel_id=90))
        s.flush()
        s.add(DiscordPatchGameSubscription(guild_id=9, game_id=1, start_after_patch_id=0))
        s.add(DiscordPriceSubscription(discord_user_id=5, game_id=1, target_price=100))
        s.add(GamePriceCurrent(id=1, game_id=1, provider="steam", country_code="KR",
                               price_status="priced", is_free=False, currency="KRW", final_price=50,
                               discount_percent=0, checked_at=OLD, changed_at=OLD))
        s.add(OverwatchPatchNote(**NOTE, collected_at=OLD))
        # A PUBG article only links to the official note, so it has no steam patch of its own.
        for i, (game, contents, at, is_patch) in enumerate([
            (1, BODY, OLD, True), (1, BODY, NOW, True), (1, "일반 소식", OLD, False),
            (2, "https://pubg.com/ko/news/1234", OLD, True), (1, BODY, OLD, True),
        ], start=1):
            s.add(SteamNews(id=i, game_id=game, steam_gid=f"gid{i}", title=f"뉴스 {i}",
                            url="https://example.test/n", is_external_url=False, contents=contents,
                            published_at=at, collected_at=at))
            s.flush()
            s.add(SteamNewsPatchDetection(news_id=i, is_patch=is_patch, detection_reason="t",
                                          detector_version=DETECTOR_VERSION))
    sync_game_patches()
    ids = {}
    with compose_database.sessions.begin() as s:
        for patch in s.scalars(select(GamePatch)):
            ids[patch.source_key] = patch.id
            if patch.source_key != "gid2":
                patch.synced_at = OLD
            if patch.source_key != "gid5":
                s.add(GamePatchProcessing(
                    patch_id=patch.id, target_language="ko", source_content_hash=make_content_hash(BODY),
                    translation_status="skipped", summary_status="completed", summary="* 요약"))
    assert set(ids) == {"gid1", "gid2", "gid5", "ow-old"}
    service.enqueue_pending_patch_notifications()
    with compose_database.sessions.begin() as s:
        s.execute(update(DiscordPatchNotificationOutbox).values(status="sent", sent_at=OLD))
    return SimpleNamespace(db=compose_database, ids=ids)


def rows(data, model):
    with data.db.sessions() as s:
        return {row.id: row for row in s.scalars(select(model))}


def run(plan=None):
    plan = plan or retention.make_plan(retention.default_cutoff())
    return retention.apply(retention.make_backup(plan), plan["id"])


@pytest.mark.integration
def test_plan_and_backup_change_nothing(data, capsys):
    old_log = log("collect-once-old.log", OLD)

    def state():
        with data.db.sessions() as s:
            return [s.execute(text(f"SELECT * FROM {table} ORDER BY 1")).all() for table in retention.TABLES]

    before = state()
    assert retention.main([]) == 0
    output = capsys.readouterr().out
    assert "통합 패치 (원문·번역·요약): 3건" in output and "Steam 패치 뉴스 원문: 3건" in output
    assert "지운 것은 없습니다" in output
    assert retention.main(["backup"]) == 0
    assert state() == before and old_log.exists()


@pytest.mark.integration
def test_old_patch_is_emptied_and_never_resent(data):
    old_log, new_log = log("collect-once-old.log", OLD), log("collect-once-new.log", NOW)
    run_log = log("dag_id=patch_collection/run/1.log", OLD)
    result = run()
    assert result == {"patch": 3, "steam": 3, "overwatch": 1, "pubg": 0, "logs": 2, "logs_kept": []}
    assert not old_log.exists() and not run_log.parent.exists() and new_log.exists()

    def check():
        patches, work = rows(data, GamePatch), rows(data, GamePatchProcessing)
        assert {p.source_key: p.id for p in patches.values()} == data.ids
        by_patch = {row.patch_id: row for row in work.values()}
        for key in ("gid1", "gid5", "ow-old"):
            patch, row = patches[data.ids[key]], by_patch[data.ids[key]]
            assert patch.content_text == "" and patch.title and patch.source_url
            assert (row.translation_status, row.summary_status, row.summary) == ("purged", "purged", None)
            assert row.source_content_hash == make_content_hash(BODY)
        assert patches[data.ids["gid2"]].content_text == BODY
        assert by_patch[data.ids["gid2"]].summary == "* 요약"
        assert rows(data, SteamNews)[3].contents == "일반 소식"
        assert [n.content_html for n in rows(data, OverwatchPatchNote).values()] == [""]
        assert len(rows(data, DiscordPatchNotificationOutbox)) == 3
        assert len(rows(data, DiscordPriceSubscription)) == len(rows(data, GamePriceCurrent)) == 1

    check()
    # The sources still list the old patches: collect, sync and register them again.
    assert storage.save_overwatch_patch_note({**NOTE, "content_text": BODY + " 수정"}) is False
    storage.save_steam_news_batch(2357570, [{
        "steam_gid": "gid1", "title": "뉴스 1", "url": "https://example.test/n", "is_external_url": False,
        "contents": BODY, "published_at": OLD, "collected_at": NOW}])
    assert storage.get_undetected_steam_news("next-version")
    assert 1 not in {news["id"] for news in storage.get_undetected_steam_news("next-version")}
    assert sync_game_patches()["total_synced"] == 0
    assert not any(needs_processing(p) for p in storage.get_game_patches_for_processing()
                   if p["patch_id"] != data.ids["gid2"])
    assert service.enqueue_pending_patch_notifications()["created"] == 0
    check()
    assert run()["patch"] == 0  # Nothing left to do.

    # Even another server's fresh subscription does not receive them.
    subscriptions.set_patch_channel(10, 100)
    subscriptions.subscribe_patch_game(10, 1)
    assert service.enqueue_pending_patch_notifications()["created"] == 0


@pytest.mark.integration
def test_unfinished_delivery_keeps_its_text(data):
    with data.db.sessions.begin() as s:
        s.execute(update(DiscordPatchNotificationOutbox)
                  .where(DiscordPatchNotificationOutbox.patch_id == data.ids["gid1"])
                  .values(status="retry"))
    run()
    assert rows(data, GamePatch)[data.ids["gid1"]].content_text == BODY
    sync_game_patches()  # The steam original must have been kept as well.
    assert rows(data, GamePatch)[data.ids["gid1"]].content_text == BODY


@pytest.mark.integration
def test_apply_refuses_wrong_id_damaged_backup_and_changed_targets(data):
    old_log = log("collect-once-old.log", OLD)
    plan = retention.make_plan(retention.default_cutoff())
    folder = retention.make_backup(plan)
    with pytest.raises(SystemExit, match="계획 ID"):
        retention.apply(folder, "wrong")
    manifest = folder / "manifest.json"
    original = manifest.read_text(encoding="utf-8")
    (folder / "database.dump").write_bytes(b"damaged")
    with pytest.raises(SystemExit, match="손상"):
        retention.apply(folder, plan["id"])
    (folder / "database.dump").write_bytes(b"dump")
    assert json.loads(original)["plan"]["id"] == plan["id"]

    with data.db.sessions.begin() as s:  # Reprocessed after the backup.
        s.execute(update(GamePatchProcessing).where(GamePatchProcessing.patch_id == data.ids["gid1"])
                  .values(summary="* 새 요약", updated_at=func.now()))
    with pytest.raises(SystemExit, match="대상이 바뀌었습니다"):
        retention.apply(folder, plan["id"])
    # The transaction itself repeats the check, in case of a change after it.
    with pytest.raises(compose_db.DatabaseUnavailable):
        compose_db.run_script(retention.purge_script(plan))
    assert all(p.content_text for p in rows(data, GamePatch).values()) and old_log.exists()
