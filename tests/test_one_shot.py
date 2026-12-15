import asyncio
from unittest.mock import AsyncMock, patch

from game_data_platform import one_shot


def test_run_keeps_independent_work_when_patch_fails(monkeypatch):
    monkeypatch.setenv("ONE_SHOT_PATCH_LLM_PROCESS_LIMIT", "")
    with (
        patch.object(one_shot, "run_patch_pipeline", side_effect=RuntimeError("private")) as collect,
        patch.object(one_shot, "enqueue_pending_patch_notifications", return_value={}) as enqueue,
        patch.object(one_shot, "collect_game_prices", return_value={"failed": 0}) as price,
        patch.object(one_shot, "deliver", new_callable=AsyncMock) as delivery,
    ):
        assert asyncio.run(one_shot.run()) == 1
        collect.assert_called_once_with(llm_process_limit=6)
        assert enqueue.call_count == price.call_count == delivery.await_count == 1


def test_dispatch_stops_when_no_alerts_remain():
    dispatch = AsyncMock(side_effect=["sent", "empty"])
    assert asyncio.run(one_shot.drain(dispatch, object())) == {"sent": 1}
    assert dispatch.await_count == 2
