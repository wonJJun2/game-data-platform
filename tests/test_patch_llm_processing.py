from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest
from sqlalchemy.dialects import postgresql

from game_data_platform import patch_llm_processor as processor
from game_data_platform import patch_pipeline, storage
from game_data_platform.text_utils import make_content_hash
from game_data_platform.web import routes


SOURCE = "Original patch body."
SOURCE_HASH = make_content_hash(SOURCE)


@pytest.fixture
def processing_session(monkeypatch):
    sessions = MagicMock()
    session = sessions.begin.return_value.__enter__.return_value
    session.scalar.return_value = SOURCE
    session.execute.return_value.scalar_one_or_none.return_value = 7
    monkeypatch.setattr(storage, "SessionLocal", sessions)
    return session


@pytest.mark.parametrize(("name", "args", "state", "keep_success"), [
    ("start_patch_translation", (), "translation_status", True),
    ("save_patch_translation", ("제목", "번역", "provider", "model", "v1"), "translation_status", False),
    ("mark_patch_translation_failed", ("error",), "translation_status", True),
    ("mark_patch_translation_skipped", (), "translation_status", False),
    ("start_patch_summary", (), "summary_status", True),
    ("save_patch_summary", ("요약", "provider", "model", "v1"), "summary_status", False),
    ("mark_patch_summary_failed", ("error",), "summary_status", True),
])
def test_processing_writes_require_both_hashes(
    processing_session, name, args, state, keep_success,
):
    write = getattr(storage, name)
    assert write(7, SOURCE_HASH, *args)
    source = processing_session.scalar.call_args.args[0]
    assert "FOR UPDATE" in str(source.compile(dialect=postgresql.dialect()))
    statement = processing_session.execute.call_args.args[0]
    sql = str(statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
    assert f"game_patch_processing.source_content_hash = '{SOURCE_HASH}'" in sql
    assert "game_patch_processing.patch_id = 7" in sql
    assert "game_patch_processing.target_language = 'ko'" in sql
    assert "RETURNING game_patch_processing.id" in sql
    assert "source_content_hash =" not in sql.split("WHERE")[0]
    if keep_success and name.startswith("start"):
        assert f"CASE WHEN (game_patch_processing.{state} = 'completed')" in sql
    if keep_success and name.endswith("failed"):
        assert f"game_patch_processing.{state} != 'completed'" in sql

    processing_session.execute.return_value.scalar_one_or_none.return_value = None
    assert not write(7, SOURCE_HASH, *args)

    processing_session.execute.reset_mock()
    processing_session.scalar.return_value = "Changed source before the processing row reset."
    assert not write(7, SOURCE_HASH, *args)
    processing_session.execute.assert_not_called()


def test_stale_snapshot_cannot_reset_processing(processing_session):
    assert storage.ensure_game_patch_processing(7, "ko", SOURCE_HASH, "pending")
    query = processing_session.execute.call_args.args[0]
    sql = str(query.compile(dialect=postgresql.dialect()))
    assert "ON CONFLICT (patch_id, target_language)" in sql
    assert "source_content_hash IS DISTINCT FROM excluded.source_content_hash" in sql
    assert "translation_error =" in sql and "summary_error =" in sql
    processing_session.execute.reset_mock()
    processing_session.scalar.return_value = "New source"
    assert not storage.ensure_game_patch_processing(7, "ko", SOURCE_HASH, "pending")
    processing_session.execute.assert_not_called()


@pytest.fixture
def patch_snapshot():
    return {
        "patch_id": 7,
        "game_name": "Example game",
        "title": "Patch title",
        "source_language": "en",
        "content_text": f"[p]{SOURCE}[/p]",
        "source_content_hash": SOURCE_HASH,
        "translation_status": "pending",
        "translation_prompt_version": None,
        "translated_title": None,
        "translated_content": None,
        "summary_status": "pending",
        "summary_prompt_version": None,
        "summary": None,
    }


@pytest.fixture
def processor_writes(monkeypatch):
    writes = {}
    for name in (
        "ensure_game_patch_processing",
        "start_patch_translation",
        "save_patch_translation",
        "mark_patch_translation_failed",
        "mark_patch_translation_skipped",
        "start_patch_summary",
        "save_patch_summary",
        "mark_patch_summary_failed",
    ):
        writes[name] = Mock(return_value=True)
        monkeypatch.setattr(processor, name, writes[name])
    monkeypatch.setattr(processor, "parse_translation_response", Mock(return_value=("제목", "번역 전문")))
    return writes


@pytest.mark.parametrize(("rejected_write", "llm_failure", "calls"), [
    (None, None, 2),
    ("ensure_game_patch_processing", None, 0),
    ("start_patch_translation", None, 0),
    ("save_patch_translation", None, 1),
    ("start_patch_summary", None, 1),
    ("save_patch_summary", None, 2),
    (None, "translation", 1),
    ("mark_patch_translation_failed", "translation", 1),
    (None, "summary", 2),
    ("mark_patch_summary_failed", "summary", 2),
])
def test_processor_propagates_hash_and_stops_stale_work(
    patch_snapshot, processor_writes, rejected_write, llm_failure, calls, caplog,
):
    if rejected_write:
        processor_writes[rejected_write].return_value = False
    results = ["translation", "요약"]
    if llm_failure:
        results[0 if llm_failure == "translation" else 1] = ValueError("LLM failure")
    client = SimpleNamespace(generate=Mock(side_effect=results), provider="p", model="m")

    assert processor.process_patch(patch_snapshot, client) == (rejected_write is None)
    assert client.generate.call_count == calls
    for write in processor_writes.values():
        if write.called:
            args, kwargs = write.call_args
            if kwargs:
                assert kwargs["expected_source_content_hash"] == SOURCE_HASH
            else:
                assert SOURCE_HASH in args
    if calls < 2:
        processor_writes["save_patch_summary"].assert_not_called()
    if llm_failure:
        assert (f"{llm_failure} failed (ValueError)" in caplog.text) == (rejected_write is None)
        assert "LLM failure" not in caplog.text


def test_korean_source_keeps_skip_policy(patch_snapshot, processor_writes):
    patch_snapshot.update(
        source_language="ko",
        content_text="[p]한국어 원문[/p]",
        source_content_hash=None,
    )
    client = SimpleNamespace(generate=Mock(return_value="요약"), provider="p", model="m")
    assert processor.process_patch(patch_snapshot, client)
    expected = make_content_hash("한국어 원문")
    processor_writes["ensure_game_patch_processing"].assert_called_once_with(7, "ko", expected, "skipped")
    processor_writes["mark_patch_translation_skipped"].assert_called_once_with(7, expected)
    processor_writes["save_patch_translation"].assert_not_called()
    assert "한국어 원문" in client.generate.call_args.args[0]


def test_web_background_and_automatic_pipeline_use_guarded_processor(
    patch_snapshot, processor_writes, monkeypatch,
):
    background = routes.BackgroundTasks()
    monkeypatch.setattr(routes, "get_patch_viewer_detail", Mock(return_value=patch_snapshot))
    response = routes.process_patch_from_web(7, background, force=True)
    assert response.status_code == 303
    task, = background.tasks
    assert task.func is processor.process_patch_by_id
    assert task.args == (7, True)

    client = SimpleNamespace(generate=Mock(side_effect=["translation", "요약"]), provider="p", model="m")
    monkeypatch.setattr(processor, "create_llm_client", Mock(return_value=client))
    monkeypatch.setattr(processor, "get_game_patch_for_processing", Mock(return_value=patch_snapshot))
    assert task.func(*task.args)["status"] == "processed"
    processor_writes["save_patch_summary"].assert_called_once()

    processor_writes["ensure_game_patch_processing"].return_value = False
    assert task.func(*task.args)["status"] == "superseded"
    assert patch_pipeline.run_patch_llm_processing is processor.run_patch_llm_processing
    monkeypatch.setattr(processor, "get_game_patches_for_processing", Mock(return_value=[patch_snapshot]))
    assert patch_pipeline.run_patch_llm_processing(process_limit=1) == {
        "processed": 1, "succeeded": 0, "failed": 0, "superseded": 1,
    }
    assert client.generate.call_count == 2
