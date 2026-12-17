from ast import literal_eval
from datetime import date, datetime, timezone
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import httpx
import psycopg
import pytest
from google.auth.exceptions import DefaultCredentialsError, RefreshError
from requests.exceptions import Timeout as RequestsTimeout
from sqlalchemy import func, select

from game_data_platform import (
    discord_patch_notification_service as outbox,
    news_collector as steam,
    overwatch_collector as overwatch,
    patch_llm_processor as llm,
    patch_pipeline as pipeline,
    pubg_collector as pubg,
    storage,
)
from game_data_platform.models import (
    DiscordPatchChannel, DiscordPatchGameSubscription, DiscordPatchNotificationOutbox,
    Game, GamePatch, SteamNews, SteamNewsPatchDetection,
)
from game_data_platform.patch_detector import detect_patch


@pytest.mark.parametrize(("status", "exit_code"), [
    ("success", 0),
    ("partial", 1),
    ("failed", 1),
])
def test_patch_cli_prints_result_and_returns_exit_code(monkeypatch, capsys, status, exit_code):
    result = {"status": status, "collection_failures": {"steam": int(status != "success")}}
    run = Mock(return_value=result)
    monkeypatch.setattr(pipeline, "run_patch_pipeline", run)

    assert pipeline.main() == exit_code
    assert literal_eval(capsys.readouterr().out) == result
    run.assert_called_once_with()


@pytest.mark.parametrize(("failed_stage", "unreached"), [
    ("get_subscribed_patch_games", ["collect_news", "process_patch_detection", "sync_game_patches"]),
    ("collect_news", ["process_patch_detection", "sync_game_patches"]),
    ("process_patch_detection", ["collect_pubg_patch_notes", "sync_game_patches"]),
    ("sync_game_patches", ["run_patch_llm_processing"]),
    ("run_patch_llm_processing", []),
])
def test_required_stage_errors_propagate(monkeypatch, failed_stage, unreached):
    for stage in ("get_subscribed_patch_games", "collect_news", "process_patch_detection", "collect_pubg_patch_notes",
                  "collect_overwatch_patch_notes", "sync_game_patches", "run_patch_llm_processing"):
        monkeypatch.setattr(pipeline, stage, Mock())
    pipeline.get_subscribed_patch_games.return_value = [{"steam_app_id": 578080}, {"steam_app_id": 2357570}]
    getattr(pipeline, failed_stage).side_effect = psycopg.OperationalError("private DB message")
    with pytest.raises(RuntimeError, match=r"database failure at .* \(OperationalError\)") as err:
        pipeline.run_patch_pipeline()
    assert "private DB message" not in str(err.value)
    for stage in unreached:
        getattr(pipeline, stage).assert_not_called()


@pytest.mark.parametrize(("steam_results", "pubg_ok", "ow_ok", "expected"), [
    (["success", "success"], True, (True, True), "success"),
    (["failed", "success"], True, (True, True), "partial"),
    (["failed", "failed"], True, (True, True), "partial"),
    (["success"], False, (True, True), "partial"),
    (["success"], True, (False, False), "partial"),
    (["success"], True, (False, True), "partial"),
    (["success"], True, (True, False), "partial"),
    (["failed"], False, (False, False), "failed"),
])
def test_external_failures_do_not_skip_backlog_stages(monkeypatch, steam_results, pubg_ok, ow_ok, expected):
    if len(steam_results) == 1:
        steam_results = steam_results * 2
    monkeypatch.setattr(pipeline, "get_subscribed_patch_games", Mock(return_value=[
        {"steam_app_id": 578080}, {"steam_app_id": 2357570},
    ]))
    monkeypatch.setattr(pipeline, "collect_news", Mock(return_value=[
        {"status": status, "inserted": 0} for status in steam_results
    ]))
    monkeypatch.setattr(pipeline, "process_patch_detection", Mock(return_value={"total": 1}))
    monkeypatch.setattr(pipeline, "collect_pubg_patch_notes", Mock(return_value={"candidates": 1, "failed": int(not pubg_ok)}))
    monkeypatch.setattr(pipeline, "collect_overwatch_patch_notes", Mock(return_value={
        "locales": list(ow_ok), "failed": ow_ok.count(False), "fetched": 0,
    }))
    monkeypatch.setattr(pipeline, "sync_game_patches", Mock(return_value={"total_synced": 1}))
    monkeypatch.setattr(pipeline, "run_patch_llm_processing", Mock(return_value={"processed": 1, "failed": 0}))

    result = pipeline.run_patch_pipeline(llm_process_limit=6)
    assert result["status"] == expected
    assert result["collection_targets"] == {"steam": len(steam_results), "pubg": 1, "overwatch": 2}
    assert result["collection_failures"] == {
        "steam": steam_results.count("failed"), "pubg": int(not pubg_ok), "overwatch": ow_ok.count(False),
    }
    pipeline.process_patch_detection.assert_called_once_with()
    pipeline.sync_game_patches.assert_called_once_with()
    pipeline.run_patch_llm_processing.assert_called_once_with(process_limit=6)


@pytest.mark.parametrize("locale", ["ko-KR", "en-US"])
def test_overwatch_locale_fetch_isolated_from_other_locale(monkeypatch, locale):
    def fetch(requested):
        if requested == locale:
            raise httpx.ReadTimeout("private response")
        return [{"locale": requested, "content_text": "본문"}]

    monkeypatch.setattr(overwatch, "get_patch_notes", fetch)
    save = Mock(return_value=True)
    monkeypatch.setattr(overwatch, "save_overwatch_patch_note", save)
    result = overwatch.collect_overwatch_patch_notes()
    assert result["failed"] == result["inserted"] == 1
    failed, = [item for item in result["locales"] if item["status"] == "failed"]
    assert failed["locale"] == locale and failed["error"] == "ReadTimeout"
    assert save.call_args.args[0]["locale"] != locale


@pytest.mark.parametrize("collector,fetch,save,call", [
    (overwatch, "get_patch_notes", "save_overwatch_patch_note", overwatch.collect_overwatch_patch_notes),
    (pubg, "fetch_pubg_patch", "save_pubg_patch_note", pubg.collect_pubg_patch_notes),
])
def test_official_storage_failures_are_not_fetch_failures(monkeypatch, collector, fetch, save, call):
    if collector is pubg:
        monkeypatch.setattr(pubg, "get_detected_steam_patches", Mock(return_value=[
            {"steam_app_id": pubg.PUBG_STEAM_APP_ID, "steam_gid": "1", "url": "", "contents": ""},
        ]))
        monkeypatch.setattr(pubg, "find_pubg_news_url", Mock(return_value="https://example.test"))
        monkeypatch.setattr(pubg, "is_pubg_patch_title", Mock(return_value=True))
    monkeypatch.setattr(collector, fetch, Mock(return_value={"title": "patch"} if collector is pubg else [{"content_text": "본문"}]))
    monkeypatch.setattr(collector, save, Mock(side_effect=psycopg.OperationalError("write failed")))
    with pytest.raises(psycopg.OperationalError):
        call()


def test_detection_handles_nullable_steam_news_metadata():
    assert detect_patch({"title": "External article", "contents": None, "feed_name": None, "tags": None}) == {
        "is_patch": False, "reason": "non-official feed: ",
    }


@pytest.mark.parametrize("error_type", [TimeoutError, httpx.InvalidURL, RefreshError, RequestsTimeout])
def test_llm_counts_individual_error_and_continues(monkeypatch, error_type):
    one = {"patch_id": 1, "source_language": "ko", "content_text": "본문", "title": "제목",
           "game_name": "game", "source_content_hash": None, "translation_status": None}
    monkeypatch.setattr(llm, "get_game_patches_for_processing", Mock(side_effect=[[one, {**one, "patch_id": 2}], []]))
    for name in ("ensure_game_patch_processing", "mark_patch_translation_skipped", "start_patch_summary",
                 "mark_patch_summary_failed", "save_patch_summary"):
        monkeypatch.setattr(llm, name, Mock(return_value=True))
    client = SimpleNamespace(generate=Mock(side_effect=[error_type("private client input"), "요약"]),
                             provider="test", model="test")
    monkeypatch.setattr(llm, "create_llm_client", Mock(return_value=client))
    assert llm.run_patch_llm_processing(process_limit=2) == {
        "processed": 2, "succeeded": 1, "failed": 1, "superseded": 0,
    }
    assert llm.mark_patch_summary_failed.call_args.args[2] == error_type.__name__
    assert llm.save_patch_summary.call_args.kwargs["patch_id"] == 2


@pytest.mark.parametrize(("has_backlog", "error_type"), [
    (False, KeyError),
    (True, KeyError),
    (True, FileNotFoundError),
    (True, DefaultCredentialsError),
    (True, httpx.InvalidURL),
])
def test_llm_client_unavailability_reports_failure_only_when_needed(monkeypatch, has_backlog, error_type):
    monkeypatch.setattr(llm, "get_game_patches_for_processing", Mock(return_value=[{}] if has_backlog else []))
    monkeypatch.setattr(llm, "needs_processing", Mock(return_value=True))
    factory = Mock(side_effect=error_type("private field"))
    monkeypatch.setattr(llm, "create_llm_client", factory)
    result = llm.run_patch_llm_processing()
    assert result["processed"] == 0
    assert result.get("client_error") == (error_type.__name__ if has_backlog else None)
    assert factory.call_count == int(has_backlog)


@pytest.fixture
def dag_tasks(monkeypatch):
    tasks = {}

    class Task:
        def __init__(self, func, options):
            self.func = func
            self.options = options
            self.upstream = set()

        def __rshift__(self, next_task):
            next_task.upstream.add(self.func.__name__)
            return next_task

    def task(**options):
        def register(func):
            node = Task(func, options)
            tasks[func.__name__] = node

            def invoke(*dependencies):
                node.upstream.update(dep.func.__name__ for dep in dependencies)
                return node

            return invoke

        return register

    sdk = ModuleType("airflow.sdk")
    sdk.dag = lambda **options: lambda func: func
    sdk.task = task
    monkeypatch.setitem(sys.modules, "airflow.sdk", sdk)
    pendulum = ModuleType("pendulum")
    pendulum.datetime = Mock()
    monkeypatch.setitem(sys.modules, "pendulum", pendulum)
    spec = spec_from_file_location("patch_collection_test", Path(__file__).resolve().parents[1] / "dags/patch_collection.py")
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module, tasks


@pytest.mark.parametrize("scenario", ["ok", "partial", "all_sources_failed", "llm_down", "llm_patch_failed",
                                     "enqueue_failed", "required_failed"])
def test_dag_keeps_registration_before_final_failure(dag_tasks, monkeypatch, scenario):
    module, tasks = dag_tasks
    collect = tasks["collect_patches"]
    enqueue = tasks["enqueue_patch_notifications"]
    health = tasks["check_patch_pipeline_health"]
    assert enqueue.upstream == {"collect_patches"}
    assert health.upstream == {"collect_patches", "enqueue_patch_notifications"}
    assert enqueue.options["retries"] == 2 and health.options["retries"] == 0
    assert all("trigger_rule" not in task.options for task in tasks.values())
    collection = Mock(return_value={
        "status": "failed" if scenario == "all_sources_failed" else (
            "partial" if scenario in {"partial", "llm_down", "llm_patch_failed"} else "success"
        ),
        "collection_failures": {"steam": 1 if scenario in {"partial", "all_sources_failed"} else 0},
        "llm_processing": {"failed": int(scenario == "llm_patch_failed"),
                           "client_error": "KeyError" if scenario == "llm_down" else None},
    })
    registration = Mock(return_value={"created": 1})
    monkeypatch.setattr(module, "run_patch_pipeline", collection)
    monkeypatch.setattr(module, "enqueue_pending_patch_notifications", registration)
    monkeypatch.delenv("PATCH_LLM_PROCESS_LIMIT", raising=False)

    if scenario == "required_failed":
        collection.side_effect = RuntimeError("sync failed")
        with pytest.raises(RuntimeError, match="sync failed"):
            collect.func()
        registration.assert_not_called()
        return

    result = collect.func()
    collection.assert_called_once_with(llm_process_limit=6)
    if scenario == "enqueue_failed":
        registration.side_effect = psycopg.OperationalError("private DB message")
        with pytest.raises(RuntimeError, match="Patch Outbox database failure"):
            enqueue.func()
        return

    assert enqueue.func() == {"created": 1}
    if result["status"] == "success":
        health.func(result)
    else:
        with pytest.raises(RuntimeError, match="degraded after Outbox registration"):
            health.func(result)


@pytest.mark.integration
def test_partial_pipeline_recovers_backlog_and_is_idempotent(isolated_postgres, monkeypatch):
    db = isolated_postgres
    monkeypatch.setattr(storage, "get_connection", db.connect)
    monkeypatch.setattr(storage, "SessionLocal", db.sessions)
    monkeypatch.setattr(outbox, "SessionLocal", db.sessions)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    with db.sessions.begin() as session:
        session.add_all([
            Game(game_id=1, steam_app_id=2357570, name="Overwatch", created_at=now),
            Game(game_id=2, steam_app_id=578080, name="PUBG", created_at=now),
            DiscordPatchChannel(guild_id=1, channel_id=2),
        ])
        session.flush()
        session.add_all([
            DiscordPatchGameSubscription(guild_id=1, game_id=1, start_after_patch_id=0),
            DiscordPatchGameSubscription(guild_id=1, game_id=2, start_after_patch_id=0),
        ])

    assert storage.save_steam_news({
        "app_id": 2357570, "steam_gid": "10", "title": "News",
        "url": "https://example.test/news", "is_external_url": False, "contents": None,
        "published_at": now, "collected_at": now,
    })
    assert storage.save_overwatch_patch_note({
        "source_patch_id": "patch-2026-01-01", "locale": "ko-KR", "source_date": date(2026, 1, 1),
        "label_text": "패치", "title": "제목", "content_text": "한국어 패치 본문",
        "content_html": "<p>한국어 패치 본문</p>", "detected_language": "ko",
        "source_url": "https://example.test/patch",
    })

    def fetch(app_id, count):
        if app_id == 578080:
            raise httpx.ReadTimeout("mock Steam outage")
        return [{"gid": "10", "title": "News", "date": int(now.timestamp()), "url": "https://example.test/news"}]

    monkeypatch.setattr(steam, "get_news_for_app", fetch)
    monkeypatch.setattr(overwatch, "get_patch_notes", Mock(return_value=[]))
    client = SimpleNamespace(generate=Mock(return_value="요약"), provider="test", model="test")
    monkeypatch.setattr(llm, "create_llm_client", Mock(return_value=client))

    first = pipeline.run_patch_pipeline(llm_process_limit=6)
    assert first["status"] == "partial"
    assert first["steam_detection"]["total"] == 1
    assert first["steam_collection"][0]["inserted"] == 0
    assert first["patch_sync"]["overwatch_synced"] == 1
    assert first["llm_processing"]["succeeded"] == 1
    assert outbox.enqueue_pending_patch_notifications()["created"] == 1

    second = pipeline.run_patch_pipeline(llm_process_limit=6)
    assert second["steam_detection"]["total"] == second["patch_sync"]["total_synced"] == 0
    assert outbox.enqueue_pending_patch_notifications()["created"] == 0
    with db.sessions() as session:
        for table in (SteamNews, SteamNewsPatchDetection, GamePatch, DiscordPatchNotificationOutbox):
            assert session.scalar(select(func.count()).select_from(table)) == 1


def _overwatch_html(first_body, second_body):
    def article(day, body):
        section = "" if body is None else f'<section class="PatchNotes-section">{body}</section>'
        return (f'<div class="PatchNotes-patch"><a class="anchor" id="patch-2026-01-0{day}"></a>'
                f'<h2 class="PatchNotes-patchTitle">제목</h2><p class="PatchNotes-labels">패치</p>'
                f'{section}</div>')
    return article(1, first_body) + article(2, second_body)


@pytest.mark.parametrize("bad_body", [None, "   "])
def test_overwatch_partial_html_skips_only_invalid_patch(monkeypatch, bad_body):
    from game_data_platform import overwatch as parser

    response = Mock(text=_overwatch_html(bad_body, "정상 본문"))
    monkeypatch.setattr(parser.httpx, "get", Mock(return_value=response))
    save = Mock(return_value=True)
    monkeypatch.setattr(overwatch, "save_overwatch_patch_note", save)
    result = overwatch.collect_overwatch_patch_notes()
    assert result["failed"] == 2 and result["inserted"] == 2
    assert all(r["status"] == "partial" and r["invalid"] == 1 for r in result["locales"])
    assert [c.args[0]["content_text"] for c in save.call_args_list] == ["정상 본문"] * 2


@pytest.mark.integration
def test_overwatch_invalid_rescrape_preserves_existing_rows(isolated_postgres, monkeypatch):
    from game_data_platform import overwatch as parser
    from game_data_platform.models import OverwatchPatchNote

    monkeypatch.setattr(storage, "get_connection", isolated_postgres.connect)
    response = Mock(text=_overwatch_html("기존 정상 본문", "이전 본문"))
    monkeypatch.setattr(parser.httpx, "get", Mock(return_value=response))
    assert overwatch.collect_overwatch_patch_notes()["inserted"] == 4
    response.text = _overwatch_html(None, "갱신된 본문")
    result = overwatch.collect_overwatch_patch_notes()
    assert result["inserted"] == result["failed"] == 2
    with isolated_postgres.sessions() as session:
        rows = session.scalars(select(OverwatchPatchNote)).all()
        assert len(rows) == 4
        assert all(r.content_text == ("기존 정상 본문" if r.source_patch_id.endswith("01")
                                      else "갱신된 본문") for r in rows)


def test_partial_overwatch_locale_counts_as_collected_during_other_outages(monkeypatch):
    monkeypatch.setattr(pipeline, "get_subscribed_patch_games", Mock(return_value=[
        {"steam_app_id": 578080}, {"steam_app_id": 2357570},
    ]))
    monkeypatch.setattr(pipeline, "collect_news", Mock(return_value=[{"status": "failed"}]))
    monkeypatch.setattr(pipeline, "process_patch_detection", Mock())
    monkeypatch.setattr(pipeline, "collect_pubg_patch_notes", Mock(return_value={"failed": 1, "candidates": 1}))
    monkeypatch.setattr(pipeline, "collect_overwatch_patch_notes", Mock(return_value={
        "locales": [{"status": "partial"}, {"status": "failed"}], "fetched": 1, "failed": 2,
    }))
    monkeypatch.setattr(pipeline, "sync_game_patches", Mock())
    monkeypatch.setattr(pipeline, "run_patch_llm_processing", Mock(return_value={"failed": 0}))
    result = pipeline.run_patch_pipeline(llm_process_limit=6)
    assert result["status"] == result["collection_status"] == "partial"
    assert result["collection_failures"]["overwatch"] == 2


def test_storage_rejects_blank_overwatch_body_before_upsert():
    with pytest.raises(ValueError, match="Empty Overwatch patch body"):
        storage.save_overwatch_patch_note({"content_text": " \n\t"})


@pytest.mark.parametrize("app_ids", [[], [730], [578080], [2357570], [578080, 2357570]])
def test_patch_collectors_only_run_for_subscribed_games(monkeypatch, app_ids):
    games = [{"steam_app_id": app_id} for app_id in app_ids]
    monkeypatch.setattr(pipeline, "get_subscribed_patch_games", Mock(return_value=games))
    steam_fetch = Mock(return_value=[{"status": "success"} for _ in games])
    pubg_fetch = Mock(return_value={"candidates": 1, "failed": 0})
    overwatch_fetch = Mock(return_value={"locales": [{}, {}], "failed": 0})
    monkeypatch.setattr(pipeline, "collect_news", steam_fetch)
    monkeypatch.setattr(pipeline, "collect_pubg_patch_notes", pubg_fetch)
    monkeypatch.setattr(pipeline, "collect_overwatch_patch_notes", overwatch_fetch)
    monkeypatch.setattr(pipeline, "process_patch_detection", Mock())
    monkeypatch.setattr(pipeline, "sync_game_patches", Mock())
    monkeypatch.setattr(pipeline, "run_patch_llm_processing", Mock(return_value={"failed": 0}))

    result = pipeline.run_patch_pipeline()
    assert result["status"] == "success"
    assert result["collection_targets"] == {
        "steam": len(games), "pubg": int(578080 in app_ids), "overwatch": 2 * (2357570 in app_ids)
    }
    if games:
        steam_fetch.assert_called_once_with(games, count=20)
    else:
        steam_fetch.assert_not_called()
        pipeline.run_patch_llm_processing.assert_not_called()
    assert pubg_fetch.call_count == int(578080 in app_ids)
    assert overwatch_fetch.call_count == int(2357570 in app_ids)


def test_subscribed_patch_game_query_deduplicates_and_excludes_unsubscribed(monkeypatch):
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import sessionmaker

    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.execute(text(
            "CREATE TABLE games (game_id INTEGER, steam_app_id INTEGER, "
            "name TEXT, created_at DATETIME, genre TEXT, header_image_url TEXT)"
        ))
        connection.execute(text(
            "CREATE TABLE discord_patch_game_subscriptions (id INTEGER, game_id INTEGER)"
        ))
        connection.execute(text(
            "INSERT INTO games VALUES (1, 2357570, 'Overwatch', NULL, NULL, NULL), "
            "(2, 578080, 'PUBG', NULL, NULL, NULL)"
        ))
        connection.execute(text(
            "INSERT INTO discord_patch_game_subscriptions VALUES (1, 1), (2, 1)"
        ))
    monkeypatch.setattr(storage, "SessionLocal", sessionmaker(bind=engine))
    assert [g["game_id"] for g in storage.get_subscribed_patch_games()] == [1]
    with engine.begin() as connection:
        connection.execute(text("DELETE FROM discord_patch_game_subscriptions"))
    assert storage.get_subscribed_patch_games() == []
