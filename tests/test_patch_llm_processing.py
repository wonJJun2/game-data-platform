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
    ("mark_patch_translation_failed", ("error", None), "translation_status", True),
    ("mark_patch_translation_skipped", (), "translation_status", False),
    ("start_patch_summary", (None,), "summary_status", True),
    ("save_patch_summary", ("요약", "provider", "model", "v1", None), "summary_status", False),
    ("mark_patch_summary_failed", ("error", None, None), "summary_status", True),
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


@pytest.mark.parametrize("response", [
    "<TITLE> </TITLE><CONTENT>본문</CONTENT>", "<TITLE>제목</TITLE><CONTENT>\n</CONTENT>",
    "TITLE:   \nCONTENT: 본문", "TITLE: 제목\nCONTENT:   ",
])
@pytest.mark.parametrize("rerun", [False, True])
def test_empty_translation_fails_before_summary(patch_snapshot, processor_writes, monkeypatch, response, rerun):
    from game_data_platform.patch_prompts import parse_translation_response

    monkeypatch.setattr(processor, "parse_translation_response", parse_translation_response)
    if rerun:
        patch_snapshot.update(translation_status="completed", translated_title="제목", translated_content="기존")
    client = Mock()
    client.generate.return_value = response
    assert processor._process_patch_result(patch_snapshot, client, force=rerun) == "failed"
    client.generate.assert_called_once()
    processor_writes["mark_patch_translation_failed"].assert_called_once()
    processor_writes["save_patch_translation"].assert_not_called()
    processor_writes["start_patch_summary"].assert_not_called()


@pytest.mark.parametrize("reply, outcome", [(" \n", "failed"), (" 새 요약 ", "succeeded")])
def test_completed_blank_summary_is_selected_and_actually_retried(patch_snapshot, processor_writes, reply, outcome):
    patch_snapshot.update(source_language="ko", translation_status="skipped", summary=" \t",
                          summary_status="completed", summary_prompt_version=processor.SUMMARY_PROMPT_VERSION)
    client = Mock()
    client.generate.return_value = reply
    assert processor.needs_processing(patch_snapshot)
    assert processor._process_patch_result(patch_snapshot, client) == outcome
    client.generate.assert_called_once()
    if outcome == "failed":
        processor_writes["mark_patch_summary_failed"].assert_called_once()
        processor_writes["save_patch_summary"].assert_not_called()
    else:
        assert processor_writes["save_patch_summary"].call_args.kwargs["summary"] == "새 요약"


@pytest.mark.parametrize("code, failures, attempts, succeeds", [
    (429, 1, 2, True), (429, 3, 3, False), (400, 1, 1, False),
])
def test_gemini_quota_uses_sdk_error_and_single_retry_budget(monkeypatch, code, failures, attempts, succeeds):
    from google.genai.errors import ClientError
    from game_data_platform.llm import gemini

    monkeypatch.setenv("GEMINI_API_KEY", "test")
    monkeypatch.setenv("LLM_MODEL", "test")
    monkeypatch.setenv("LLM_MIN_REQUEST_INTERVAL_SECONDS", "0")
    sdk = Mock()
    monkeypatch.setattr(gemini.genai, "Client", sdk)
    sleep = Mock()
    monkeypatch.setattr(gemini.time, "sleep", sleep)
    client = gemini.GeminiClient()
    assert 429 not in sdk.call_args.kwargs["http_options"].retry_options.http_status_codes
    error = ClientError(code, {"error": {"message": "Please retry in 2s"}})
    generate = sdk.return_value.models.generate_content
    generate.side_effect = [error] * failures + [SimpleNamespace(text="성공")]
    if succeeds:
        assert client.generate("test") == "성공"
    else:
        with pytest.raises(processor.LLM_REQUEST_ERRORS) as raised:
            client.generate("test")
        assert raised.value is error
    assert generate.call_count == attempts
    assert [c.args for c in sleep.call_args_list] == [(3.0,)] * (attempts - 1)


@pytest.mark.parametrize("operation", ["start", "save", "fail"])
def test_summary_writes_match_actual_translation_input(processing_session, operation):
    translation = ("현재 제목", "현재 번역")
    if operation == "start":
        storage.start_patch_summary(7, SOURCE_HASH, translation)
    elif operation == "save":
        storage.save_patch_summary(7, SOURCE_HASH, "요약", "test", "test", "v1", translation)
    else:
        storage.mark_patch_summary_failed(7, SOURCE_HASH, "timeout", None, translation)
    sql = str(processing_session.execute.call_args.args[0].compile(
        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True},
    ))
    where = sql.split(" WHERE ")[1]
    assert "translation_status = 'completed'" in where
    assert "translated_title = '현재 제목'" in where
    assert "translated_content = '현재 번역'" in where


def test_quota_exhaustion_is_counted_as_current_request_failure(patch_snapshot, processor_writes, monkeypatch):
    from google.genai.errors import ClientError

    client = Mock()
    client.generate.side_effect = ClientError(429, {"error": {"message": "quota"}})
    monkeypatch.setattr(processor, "create_llm_client", lambda: client)
    monkeypatch.setattr(processor, "get_game_patches_for_processing", Mock(return_value=[patch_snapshot]))
    assert processor.run_patch_llm_processing(process_limit=6) == {
        "processed": 1, "succeeded": 0, "failed": 1, "superseded": 0,
    }
    assert processor_writes["mark_patch_translation_failed"].call_args.args[2] == "ClientError"
    processor_writes["start_patch_summary"].assert_not_called()


def test_bounded_scan_finishes_selection_before_moving_retries(monkeypatch):
    # Emulate ordered pages. Processing an item moves its last-attempt time
    # to the back, so interleaving OFFSET reads with writes would skip work.
    waiting = list(range(7, 0, -1))
    attempted = []

    def page(*, limit, offset, prioritize_waiting):
        assert prioritize_waiting
        return [{"patch_id": i} for i in waiting[offset:offset + limit]]

    def attempt(patch, client):
        patch_id = patch["patch_id"]
        attempted.append(patch_id)
        waiting.remove(patch_id)
        if patch_id == 1:
            return "succeeded"
        waiting.append(patch_id)
        return "failed"

    monkeypatch.setattr(processor, "get_game_patches_for_processing", page)
    monkeypatch.setattr(processor, "needs_processing", lambda patch: True)
    monkeypatch.setattr(processor, "_process_patch_result", attempt)
    monkeypatch.setattr(processor, "create_llm_client", Mock())
    assert processor.run_patch_llm_processing(6, 2)["failed"] == 6
    assert processor.run_patch_llm_processing(6, 2)["succeeded"] == 1
    assert attempted == [7, 6, 5, 4, 3, 2, 1, 7, 6, 5, 4, 3]


@pytest.mark.parametrize("operation, args", [
    (storage.save_patch_translation, (7, SOURCE_HASH, " ", "본문", "p", "m", "v1")),
    (storage.save_patch_translation, (7, SOURCE_HASH, "제목", "\n", "p", "m", "v1")),
    (storage.save_patch_summary, (7, SOURCE_HASH, "\t", "p", "m", "v1", None)),
])
def test_storage_rejects_empty_llm_success_before_transaction(operation, args):
    with pytest.raises(ValueError, match="Empty"):
        operation(*args)
