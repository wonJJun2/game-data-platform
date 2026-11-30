from datetime import datetime, timezone
from unittest.mock import Mock, call

import httpx
import psycopg
import pytest

from game_data_platform import news_collector as news, steam


GAME = {"game_id": 7, "steam_app_id": 70, "name": "Fixture game"}


def item(index, *, published=None):
    return {
        "gid": str(index), "date": index if published is None else published,
        "title": "News item", "url": "https://example.test/news",
    }


@pytest.fixture
def collector(monkeypatch):
    anchor = Mock(return_value=(datetime.fromtimestamp(100, tz=timezone.utc), {"100"}))
    fetch = Mock()
    save = Mock(side_effect=lambda record: int(record["steam_gid"]) > 100)
    monkeypatch.setattr(news, "get_steam_news_anchor", anchor)
    monkeypatch.setattr(news, "get_news_for_app", fetch)
    monkeypatch.setattr(news, "save_steam_news", save)
    return anchor, fetch, save


@pytest.mark.parametrize("new", [0, 1, 19, 20, 43])
def test_widens_only_if_a_full_response_cannot_show_continuity(collector, new):
    _, fetch, save = collector
    fetch.side_effect = lambda app_id, count: [
        item(i) for i in range(100 + new, 100 + new - count, -1)
    ]
    result = news.collect_news_for_game(GAME)
    expected = [20] if new < 19 else ([20, 40] if new < 40 else [20, 40, 80])
    assert result["request_counts"] == expected
    assert result["gap_detected"] is (new >= 19)
    assert result["continuity"] == "overlap"
    assert result["inserted"] == new
    gids = [entry.args[0]["steam_gid"] for entry in save.call_args_list]
    assert len(gids) == len(set(gids))


def test_unresolved_after_capped_expansion(collector):
    _, fetch, _ = collector
    fetch.side_effect = lambda app_id, count: [item(i) for i in range(300, 300 - count, -1)]
    result = news.collect_news_for_game(GAME)
    assert result["request_counts"] == [20, 40, 80, 100]
    assert result["inserted"] == 100
    assert result["gap_detected"] and result["continuity"] == "unresolved"
    assert result["gap_reason"] == "request_limit"
    assert result["status"] == "partial"


def test_repeat_or_server_cap_stops_without_assuming_short_response_is_complete(collector):
    _, fetch, _ = collector
    fetch.return_value = [item(101), item(102)]
    result = news.collect_news_for_game(GAME)
    assert result["request_counts"] == [20, 40]
    assert result["continuity"] == "unresolved"
    assert result["inserted"] == 2
    assert result["gap_reason"] == "repeated_response"


def test_repeated_full_initial_window_with_anchor_at_tied_boundary_is_still_unresolved(collector):
    _, fetch, _ = collector
    fetch.return_value = [item(i, published=100) for i in range(119, 99, -1)]
    result = news.collect_news_for_game(GAME)
    assert result["request_counts"] == [20, 40]
    assert result["continuity"] == "unresolved"


def test_unordered_duplicates_and_distinct_ids_with_same_timestamp(collector):
    _, fetch, save = collector
    fetch.return_value = [item(100), item(102, published=100), item(99), item(101, published=100), item(101, published=100)]
    result = news.collect_news_for_game(GAME)
    assert result["request_counts"] == [20]
    assert result["fetched"] == 4
    assert result["inserted"] == 2
    assert [entry.args[0]["steam_gid"] for entry in save.call_args_list] == ["100", "102", "99", "101"]


@pytest.mark.parametrize("initial", [False, True])
@pytest.mark.parametrize("empty", [False, True])
def test_bootstrap_and_empty_response(collector, initial, empty):
    anchor, fetch, _ = collector
    if initial:
        anchor.return_value = None
    if not initial and not empty:
        fetch.return_value = [item(100)]
    else:
        fetch.return_value = [] if empty else [item(i) for i in range(130, 110, -1)]
    result = news.collect_news_for_game(GAME)
    assert result["request_counts"] == [20]
    assert result["continuity"] == ("initial" if initial else "unresolved" if empty else "overlap")
    assert result["fetched"] == len(fetch.return_value)


def test_wider_request_failure_preserves_available_data_and_other_games(collector):
    _, fetch, save = collector
    other = {"game_id": 8, "steam_app_id": 80, "name": "Other game"}
    fetch.side_effect = [[item(101)], httpx.ReadTimeout("sensitive input"), [item(100)]]
    first, second = news.collect_news([GAME, other])
    assert first["status"] == "partial" and first["inserted"] == 1
    assert first["error"] == "ReadTimeout" and first["continuity"] == "unresolved"
    assert first["gap_reason"] == "wider_request_failed"
    assert second["status"] == "success"
    assert fetch.call_args_list == [call(app_id=70, count=20), call(app_id=70, count=40), call(app_id=80, count=20)]
    assert save.call_count == 2


def test_failed_initial_fetch_does_not_abort_other_games(collector):
    _, fetch, _ = collector
    fetch.side_effect = [httpx.ReadTimeout("failure"), [item(100)]]
    assert [game["status"] for game in news.collect_news([GAME, {**GAME, "steam_app_id": 80}])] == ["failed", "success"]


def test_storage_error_is_fatal(collector):
    _, fetch, save = collector
    fetch.return_value = [item(100)]
    save.side_effect = psycopg.OperationalError("db unavailable")
    with pytest.raises(psycopg.OperationalError):
        news.collect_news([GAME, GAME])
    fetch.assert_called_once()


def test_http_client_only_uses_existing_parameters(monkeypatch):
    response = Mock()
    response.json.return_value = {"appnews": {"newsitems": [item(100)]}}
    get = Mock(return_value=response)
    monkeypatch.setattr(steam.httpx, "get", get)
    assert steam.get_news_for_app(70, count=40) == [item(100)]
    assert get.call_args.kwargs["params"] == {"appid": 70, "count": 40, "maxlength": 0}
    response.json.return_value = {"appnews": {}}
    assert steam.get_news_for_app(70) == []
    response.json.return_value = {"appnews": {"newsitems": None}}
    with pytest.raises(ValueError, match="invalid newsitems"):
        steam.get_news_for_app(70)
