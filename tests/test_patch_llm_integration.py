from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import Event
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from game_data_platform import patch_llm_processor as processor, storage
from game_data_platform.models import Game, GamePatchProcessing
from game_data_platform.text_utils import make_content_hash


@pytest.mark.integration
@pytest.mark.parametrize(("stage", "outcome", "reset"), [
    ("translation", "success", True),
    ("translation", "success", False),
    ("translation", "failure", True),
    ("summary", "success", True),
    ("summary", "success", False),
    ("summary", "failure", True),
    ("translation", "failure", None),
    ("summary", "failure", None),
    ("summary", "success", None),
])
def test_late_llm_result_does_not_overwrite_current_state(
    isolated_postgres, monkeypatch, stage, outcome, reset,
):
    monkeypatch.setattr(storage, "SessionLocal", isolated_postgres.sessions)
    monkeypatch.setattr(storage, "get_connection", isolated_postgres.connect)
    with isolated_postgres.sessions.begin() as session:
        session.add(Game(
            game_id=1, steam_app_id=730, name="Test game",
            created_at=datetime.now(timezone.utc),
        ))
    source = {
        "game_id": 1, "source_provider": "test", "source_key": "patch",
        "source_language": "en", "title": "Original title",
        "content_text": "Old source body", "source_url": "https://example.test/patch",
    }
    assert storage.save_game_patch(source)
    patch = storage.get_game_patches_for_processing(limit=1, offset=0)[0]
    patch_id = patch["patch_id"]

    def read_processing():
        with isolated_postgres.sessions() as session:
            return dict(session.execute(select(GamePatchProcessing.__table__)).mappings().one())

    started = Event()
    release = Event()
    old_calls = []

    def old_generate(prompt, *, system_instruction):
        old_calls.append(system_instruction)
        if stage == "summary" and len(old_calls) == 1:
            return "<TITLE>이전 제목</TITLE><CONTENT>이전 번역</CONTENT>"
        started.set()
        assert release.wait(20), "Timed out waiting for the independent transaction"
        if outcome == "failure":
            raise ValueError("Old LLM failure")
        if stage == "translation":
            return "<TITLE>늦은 제목</TITLE><CONTENT>늦은 번역</CONTENT>"
        return "늦은 요약"

    old_client = SimpleNamespace(generate=old_generate, provider="old", model="old")
    with ThreadPoolExecutor(max_workers=1) as threads:
        old_job = threads.submit(processor.process_patch, patch, old_client)
        try:
            assert started.wait(10), "Timed out waiting for old LLM request"
            if reset is not None:
                assert storage.save_game_patch({**source, "content_text": "New source body"})
            if reset is not False:
                current = storage.get_game_patch_for_processing(patch_id)
                new_results = iter(["<TITLE>최신 제목</TITLE><CONTENT>최신 번역</CONTENT>", "최신 요약"])
                new_client = SimpleNamespace(
                    generate=lambda *args, **kwargs: next(new_results), provider="new", model="new",
                )
                assert processor.process_patch(current, new_client, force=True)
            baseline = read_processing()
        finally:
            release.set()
        assert old_job.result(timeout=12) is False

    assert read_processing() == baseline
    assert len(old_calls) == (1 if stage == "translation" else 2)
    if reset is True:
        assert baseline["source_content_hash"] == make_content_hash("New source body")
        assert baseline["translated_content"] == "최신 번역"
        assert baseline["summary"] == "최신 요약"


@pytest.fixture
def current_patch(isolated_postgres, monkeypatch):
    db = isolated_postgres
    monkeypatch.setattr(storage, "get_connection", db.connect)
    monkeypatch.setattr(storage, "SessionLocal", db.sessions)
    with db.sessions.begin() as session:
        session.add(Game(game_id=1, steam_app_id=1, name="Test", created_at=datetime.now(timezone.utc)))
    source = dict(game_id=1, source_provider="test", source_key="original", title="Patch",
                  content_text="Source", source_language="en", source_url="https://example.test")
    assert storage.save_game_patch(source)
    patch_id = storage.get_game_patches_for_processing(limit=1)[0]["patch_id"]
    return source, lambda: storage.get_game_patch_for_processing(patch_id)


def process(snapshot, *responses, force=False):
    calls = iter(responses)

    def generate(*args, **kwargs):
        result = next(calls)
        if isinstance(result, Exception):
            raise result
        return result

    client = SimpleNamespace(generate=generate, model="fixture", provider="fixture")
    outcome = processor._process_patch_result(snapshot, client, force)
    assert list(calls) == []
    return outcome


TRANSLATION = "<TITLE>제목</TITLE><CONTENT>원래 번역</CONTENT>"


@pytest.mark.integration
@pytest.mark.parametrize("change_source", [False, True])
def test_invalid_translation_preserves_only_current_source_success(current_patch, change_source):
    source, read = current_patch
    assert process(read(), TRANSLATION, "기존 요약") == "succeeded"
    if change_source:
        assert storage.save_game_patch({**source, "content_text": "Changed"})
    assert process(read(), "TITLE: 제목\nCONTENT:  ", force=True) == "failed"
    result = read()
    if change_source:
        assert result["source_content_hash"] == make_content_hash("Changed")
        assert result["translation_status"] == "failed" and result["translated_content"] is None
        assert result["summary_status"] == "pending" and result["summary"] is None
    else:
        assert result["translation_status"] == "completed" and result["translated_content"] == "원래 번역"
        assert result["summary_status"] == "completed" and result["summary"] == "기존 요약"


@pytest.mark.integration
@pytest.mark.parametrize("translated", [TRANSLATION, TRANSLATION.replace("제목", "새 제목"),
                                         TRANSLATION.replace("원래 번역", "새 번역")])
def test_summary_failure_preserves_only_matching_translation(current_patch, translated):
    _, read = current_patch
    assert process(read(), TRANSLATION, "기존 요약") == "succeeded"
    assert process(read(), translated, "  ", force=True) == "failed"
    result = read()
    if translated == TRANSLATION:
        assert result["summary_status"] == "completed" and result["summary"] == "기존 요약"
    else:
        assert result["summary_status"] == "failed" and result["summary"] is None
        assert processor.needs_processing(result)
        assert process(result, "최신 요약") == "succeeded"
        assert read()["summary"] == "최신 요약"


@pytest.mark.integration
def test_bounded_llm_batch_serves_untried_patches_and_retries(isolated_postgres, current_patch, monkeypatch):
    from game_data_platform.models import GamePatch

    source, read = current_patch
    now = datetime.now(timezone.utc)
    with isolated_postgres.sessions.begin() as session:
        # Equal arrival times, newest ID first: the six deterministic failures
        # get all six slots on the first run.
        original = session.get(GamePatch, read()["patch_id"])
        original.synced_at = now
        for index in range(6):
            session.add(GamePatch(**{**source, "source_key": str(index), "source_language": "unknown"},
                                  synced_at=now))
    responses = iter([TRANSLATION, "요약"])
    client = SimpleNamespace(generate=lambda *a, **kw: next(responses), model="fixture", provider="fixture")
    monkeypatch.setattr(processor, "create_llm_client", lambda: client)
    first = processor.run_patch_llm_processing(process_limit=6, scan_page_size=2)
    second = processor.run_patch_llm_processing(process_limit=6, scan_page_size=2)
    assert first["failed"] == first["processed"] == 6
    assert second == {"processed": 6, "succeeded": 1, "failed": 5, "superseded": 0}
    assert not processor.needs_processing(read())
