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
