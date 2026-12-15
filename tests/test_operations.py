"""Dashboard access control, offline behaviour and real subscription changes."""
import asyncio
from datetime import datetime, timezone
import json
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import func, select

from game_data_platform import compose_db, operations, operations_auth, operations_roster
from game_data_platform import discord_patch_notification_dispatcher as dispatcher
from game_data_platform import discord_patch_notification_sender as sender
from game_data_platform import discord_patch_notification_service as patch_service
from game_data_platform import discord_patch_notification_worker as patch_worker
from game_data_platform import discord_patch_subscription_service as patch_subscriptions
from game_data_platform import discord_price_notification_service as price_service
from game_data_platform import discord_price_subscription_service as price_subscriptions
from game_data_platform import storage
from game_data_platform.models import (
    DiscordPatchChannel, DiscordPatchGameSubscription, DiscordPatchNotificationOutbox,
    DiscordPriceNotificationOutbox, DiscordPriceSubscription, Game, GamePatch,
    GamePatchProcessing, GamePriceCurrent,
)
from game_data_platform.text_utils import make_content_hash

LOCAL = "http://localhost:8089"
PASSWORD = "correct horse battery"
USER, GUILD, CHANNEL = 123456789012345678, 222222222222222222, 4444444444123456
CHANGES = ("/price/1/cancel", "/price/1/target", "/patch/1/cancel")
PRICE_ROW = {
    "id": 1, "discord_user_id": USER, "game_id": 1, "country_code": "KR", "game": "Fixture Game",
    "target_price": 17000, "final_price": 19000, "currency": "KRW", "price_status": "priced",
    "checked_at": "2026-12-15T09:00:00+00:00",
}
PATCH_ROW = {"id": 1, "guild_id": GUILD, "game_id": 2, "game": "Fixture Patch",
             "channel_id": CHANNEL, "ready": True}


@pytest.fixture(autouse=True)
def isolated_files(tmp_path, monkeypatch):
    monkeypatch.setattr(operations, "LOGS", tmp_path / "logs")
    (tmp_path / "logs").mkdir()
    monkeypatch.setenv("DASHBOARD_OWNER_FILE", str(tmp_path / "owner.json"))
    monkeypatch.delenv("DASHBOARD_REMOTE_HOST", raising=False)
    monkeypatch.setitem(operations_auth.SCRYPT, "n", 2)
    operations_auth._sessions.clear()
    operations_auth._failures.clear()
    return tmp_path


def browser(base=LOCAL, origin=None):
    return TestClient(operations.app, base_url=base, follow_redirects=False,
                      headers={"Origin": origin or base})


@pytest.fixture
def owner():
    operations_auth.set_password(PASSWORD)
    client = browser()
    assert client.post("/login", data={"password": PASSWORD}).status_code == 303
    return client


@pytest.fixture
def fake_rows(monkeypatch):
    rows = {"price": [PRICE_ROW], "patch": [PATCH_ROW], "row": [PRICE_ROW],
            "impact": [{"open": 0, "sent": 0}]}

    def read(**queries):
        if "discord_patch_channels" in queries.get("row", ""):
            return {"row": [PATCH_ROW], "impact": rows["impact"]}
        return {name: rows[name] for name in queries}

    monkeypatch.setattr(compose_db, "read", read)
    write = Mock(return_value=[1])
    monkeypatch.setattr(compose_db, "write", write)
    return SimpleNamespace(rows=rows, write=write)


def csrf(client):
    return re.search(r'name="csrf" value="([^"]+)"', client.get("/").text)[1]


def submit(client, path, **data):
    return client.post(path, data={"csrf": csrf(client), **data})


# --- Reading -----------------------------------------------------------------

def test_empty_dashboard_without_password_is_read_only():
    response = browser().get("/")
    assert response.status_code == 200
    assert "성공 기록 없음" in response.text and "저장본도 없습니다" in response.text
    assert response.headers["cache-control"] == "no-store"
    assert browser().post("/").status_code == 405


def test_dashboard_distinguishes_last_success_from_current_failure():
    (operations.LOGS / "collect-once-20261215T095108Z-abcdef.log").write_text(
        '{"status":"success","patch":{"status":"success"},"price":{"success":1}}\n'
        'Finished with exit code 0\n', encoding="utf-8",
    )
    (operations.LOGS / "collect-once-20261215T100108Z-abcdef.log").write_text(
        '{"status":"needs_attention","patch":{"error":"fixture secret"},'
        '"price":{"failed":1}}\nFinished with exit code 1\n', encoding="utf-8",
    )
    body = browser().get("/").text
    assert "2026-12-15 18:51 KST" in body and "2026-12-15 19:01 KST" in body
    assert "패치 수집 실패" in body and "가격 수집 실패" in body
    assert "fixture secret" not in body
    # Subscriptions come first, collection results last.
    assert body.index("가격 알림") < body.index("패치노트") < body.index("수동 수집 결과")


def test_live_list_then_offline_snapshot_is_masked_and_disabled(fake_rows, owner, monkeypatch):
    body = owner.get("/").text
    assert all(text in body for text in (
        "Fixture Game", "17,000원", "19,000원", "2026-12-15 18:00 KST", "Fixture Patch",
        str(USER), str(CHANNEL), 'href="/price/1/cancel"', 'href="/patch/1/cancel"',
    ))
    snapshot = (operations.LOGS / "operations-roster.json").read_text(encoding="utf-8")
    assert not any(str(secret) in snapshot for secret in (USER, GUILD, CHANNEL))

    monkeypatch.setattr(compose_db, "read", Mock(side_effect=compose_db.DatabaseUnavailable))
    body = owner.get("/").text
    read_at = datetime.fromisoformat(json.loads(snapshot)["read_at"])
    assert "마지막 저장본" in body and operations.clock(read_at) in body
    assert "Fixture Game" in body and str(USER) not in body
    assert "/cancel" not in body and "/target" not in body
    assert body.count("disabled>") == 3


def test_game_image_is_limited_to_the_steam_host(fake_rows, owner):
    steam = operations_roster.IMAGE_HOST + "/a/header.jpg"
    fake_rows.rows["price"] = [{**PRICE_ROW, "image": steam}]
    response = owner.get("/")
    assert f'src="{steam}"' in response.text and "2,000원 높음" in response.text
    assert operations_roster.IMAGE_HOST in response.headers["content-security-policy"]
    fake_rows.rows["price"] = [{**PRICE_ROW, "image": "https://shared.akamai.steamstatic.com.evil.test/x"}]
    assert "evil.test" not in owner.get("/").text
    assert owner.get("/pretendard.woff2").headers["cache-control"].startswith("public")


def test_theme_follows_the_device_until_chosen():
    client = browser()
    assert "data-theme=\"" not in client.get("/").text
    response = client.post("/theme", data={"theme": "dark"}, headers={"Referer": LOCAL + "/setup"})
    assert response.status_code == 303 and response.headers["location"] == "/setup"
    assert '<html lang="ko" data-theme="dark">' in client.get("/").text
    evil = client.post("/theme", data={"theme": "light"}, headers={"Referer": LOCAL + "//evil.test"})
    assert evil.headers["location"] == "/"
    assert client.post("/theme", data={"theme": "x"}).status_code == 422
    client.cookies.set("gdp_theme", '"><script>')
    assert "<script>" not in client.get("/").text


def test_overwatch_uses_the_bundled_logo(fake_rows, owner):
    fake_rows.rows["price"] = [{**PRICE_ROW, "image": None, "steam_app_id": 2357570}]
    for path in ("/", "/price/1/target"):
        fake_rows.rows["row"] = fake_rows.rows["price"]
        body = owner.get(path).text
        assert 'logo" aria-hidden="true"' in body and "currentColor" in body and "{#" not in body


def test_snapshot_from_an_earlier_version_still_renders():
    (operations.LOGS / "operations-roster.json").write_text(json.dumps({
        "read_at": "2026-12-15T10:14:47+00:00",
        "price": [{"owner": "… 151882", "game": "Raft", "target": "10,000원",
                   "current": "21,000원", "checked_at": None}],
        "patch": [{"game": "Overwatch", "channel": "… 705180", "ready": True}],
    }), encoding="utf-8")
    body = browser().get("/").text
    assert "Raft" in body and "통화 미상" not in body and "확인 기록 없음" in body


# --- Access control ----------------------------------------------------------

@pytest.mark.parametrize("path", CHANGES)
@pytest.mark.parametrize("has_password", [False, True])
def test_changes_without_sign_in_are_refused(fake_rows, path, has_password):
    if has_password:
        operations_auth.set_password(PASSWORD)
    client = browser()
    for response in (client.get(path), client.post(path, data={"target": "1", "csrf": ""})):
        assert response.status_code == 401
    client.cookies.set(operations_auth.COOKIE, "forged")
    assert client.post(path, data={"target": "1"}).status_code == 401
    fake_rows.write.assert_not_called()


@pytest.mark.parametrize("path", CHANGES)
def test_sign_in_alone_is_not_enough_to_change(fake_rows, owner, path):
    assert owner.post(path, data={"target": "1"}).status_code == 403
    assert owner.post(path, data={"target": "1", "csrf": "가짜"}).status_code == 403
    token = csrf(owner)
    for origin in ("http://evil.test", "null", "https://localhost:8089"):
        response = owner.post(path, data={"target": "1", "csrf": token}, headers={"Origin": origin})
        assert response.status_code == 403
    # Looking at the confirmation page changes nothing.
    assert owner.get(path).status_code == 200
    fake_rows.write.assert_not_called()


def test_first_run_setup_gives_the_owner_control_once(fake_rows, monkeypatch):
    client = browser()
    assert 'href="/setup"' in client.get("/").text
    form = {"password": PASSWORD, "repeat": PASSWORD}
    assert client.post("/setup", data={**form, "repeat": "different"}).status_code == 422
    assert client.post("/setup", data={"password": "short", "repeat": "short"}).status_code == 422
    assert client.post("/setup", data=form, headers={"Origin": "http://evil.test"}).status_code == 403
    monkeypatch.setenv("DASHBOARD_REMOTE_HOST", "pc.example.ts.net")
    assert browser("https://pc.example.ts.net").post("/setup", data=form).status_code == 403
    assert not operations_auth.configured()

    assert client.post("/setup", data=form).status_code == 303
    assert 'href="/price/1/cancel"' in client.get("/").text
    assert submit(client, "/price/1/cancel").status_code == 303
    fake_rows.write.assert_called_once()
    # Nobody can replace the password through the page afterwards.
    other = {"password": "attacker password", "repeat": "attacker password"}
    assert browser().post("/setup", data=other).status_code == 403
    assert operations_auth.sign_in(PASSWORD)


def test_viewing_requires_sign_in_once_a_password_exists(fake_rows):
    operations_auth.set_password(PASSWORD)
    response = browser().get("/")
    assert response.status_code == 303 and response.headers["location"] == "/login"
    assert "Fixture Game" not in response.text


def test_sign_in_throttle_sign_out_and_password_change(fake_rows, owner):
    cookie = owner.cookies[operations_auth.COOKIE]
    assert submit(owner, "/logout").status_code == 303
    assert operations_auth.session(cookie) is None

    stranger = browser()
    for _ in range(operations_auth.MAX_FAILURES):
        assert stranger.post("/login", data={"password": "wrong"}).status_code == 401
    assert stranger.post("/login", data={"password": PASSWORD}).status_code == 429

    operations_auth._failures.clear()
    token = operations_auth.sign_in(PASSWORD)
    assert operations_auth.session(token)
    operations_auth.set_password("another long password")
    assert operations_auth.session(token) is None


def test_damaged_owner_file_does_not_open_the_dashboard(isolated_files):
    (isolated_files / "owner.json").write_text("{", encoding="utf-8")
    client = browser()
    assert client.get("/").status_code == 303
    assert client.post("/login", data={"password": ""}).status_code == 401


def test_host_names_are_limited(fake_rows, monkeypatch):
    remote = "https://pc.example.ts.net"
    assert browser("http://attacker.test").get("/").status_code == 403
    monkeypatch.setenv("DASHBOARD_REMOTE_HOST", "pc.example.ts.net")
    assert browser(remote).get("/").status_code == 403  # No owner password yet.
    operations_auth.set_password(PASSWORD)
    client = browser(remote)
    assert client.get("/").headers["location"] == "/login"
    response = client.post("/login", data={"password": PASSWORD})
    assert all(flag in response.headers["set-cookie"] for flag in ("Secure", "HttpOnly", "SameSite=strict"))
    assert "Fixture Game" in client.get("/").text


# --- Failures ----------------------------------------------------------------

@pytest.mark.parametrize("path", CHANGES)
def test_failed_save_is_never_reported_as_done(fake_rows, owner, path):
    fake_rows.write.side_effect = compose_db.DatabaseUnavailable
    response = submit(owner, path, target="9000")
    assert response.status_code == 503 and "저장하지 못했습니다" in response.text
    fake_rows.write.assert_called_once()
    body = owner.get("/").text
    assert "했습니다." not in body and "Fixture Game" in body


def test_already_cancelled_subscription_is_reported_as_unchanged(fake_rows, owner):
    fake_rows.write.return_value = []
    response = submit(owner, "/price/1/cancel")
    assert response.status_code == 404 and "변경한 내용은 없습니다" in response.text


@pytest.mark.parametrize("target", ["", "0", "-1", "1.5", "abc", "٣", "9999999999999"])
def test_invalid_target_is_rejected(fake_rows, owner, target):
    assert submit(owner, "/price/1/target", target=target).status_code == 422
    fake_rows.write.assert_not_called()


def test_write_requires_psql_to_finish(monkeypatch):
    statement = patch_subscriptions.patch_removal_statement(1, 2)
    monkeypatch.setattr(compose_db, "run_script", lambda script, timeout=10: "")
    with pytest.raises(compose_db.DatabaseUnavailable):
        compose_db.write(statement)


# --- Real changes in an isolated PostgreSQL ----------------------------------

@pytest.fixture
def subscribed(compose_database, monkeypatch):
    for module in (patch_service, patch_subscriptions, patch_worker, price_service,
                   price_subscriptions, sender):
        monkeypatch.setattr(module, "SessionLocal", compose_database.sessions)
    monkeypatch.setattr(storage, "get_connection", compose_database.connect)
    now = datetime.now(timezone.utc)
    with compose_database.sessions.begin() as s:
        s.add_all([Game(game_id=1, steam_app_id=730, name="Fixture Game", created_at=now),
                   Game(game_id=2, steam_app_id=2357570, name="Fixture Patch", created_at=now),
                   Game(game_id=3, steam_app_id=578080, name="Other Patch", created_at=now)])
        s.add(DiscordPatchChannel(guild_id=GUILD, channel_id=CHANNEL))
        s.flush()
        s.add(GamePriceCurrent(id=1, game_id=1, provider="steam", country_code="KR",
                               price_status="priced", is_free=False, currency="KRW",
                               initial_price=20000, final_price=19000, discount_percent=5,
                               checked_at=now, changed_at=now))
    price_subscriptions.set_price_subscription(USER, 1, 17000)
    for game_id in (2, 3):
        patch_subscriptions.subscribe_patch_game(GUILD, game_id)
    with compose_database.sessions.begin() as s:
        for game_id in (2, 3):
            patch = GamePatch(game_id=game_id, source_provider="test", source_key=str(game_id),
                              source_language="ko", title="패치", content_text="본문",
                              source_url="https://example.test/p")
            s.add(patch)
            s.flush()
            s.add(GamePatchProcessing(
                patch_id=patch.id, target_language="ko", source_content_hash=make_content_hash("본문"),
                translation_status="skipped", summary_status="completed", summary="* 요약"))
    return SimpleNamespace(db=compose_database, checked_at=now)


def link(client, suffix, game):
    page = client.get("/").text
    return re.search(rf'href="([^"]+/{suffix})" aria-label="{game}', page)[1]


@pytest.mark.integration
def test_target_change_follows_bot_rules_and_never_recreates(subscribed, owner):
    path = link(owner, "target", "Fixture Game")
    assert submit(owner, path, target="19,500").status_code == 303
    body = owner.get("/").text
    assert "목표가를 19,500원으로 변경했습니다." in body
    assert "변경했습니다." not in owner.get("/").text  # Shown once.
    row = price_subscriptions.get_price_subscriptions(USER)[0]
    assert (row["target_price"], row["alert_generation"], row["is_armed"]) == (19500, 2, True)
    # The collector now judges against the new target.
    result = price_service.process_collected_price(
        current_id=1, expected_checked_at=subscribed.checked_at)
    assert result["enqueued"] == 1

    price_subscriptions.remove_price_subscription(USER, 1)  # Cancelled from Discord.
    assert submit(owner, path, target="5000").status_code == 404
    assert price_subscriptions.get_price_subscriptions(USER) == []


@pytest.mark.integration
def test_price_cancel_updates_bot_list_and_delivery(subscribed, owner):
    price_subscriptions.set_price_subscription(USER, 1, 19000)
    price_service.process_collected_price(current_id=1, expected_checked_at=subscribed.checked_at)
    path = link(owner, "cancel", "Fixture Game")
    confirmation = owner.get(path).text
    assert str(USER) in confirmation and "대기 중인 알림 1건" in confirmation
    assert len(price_subscriptions.get_price_subscriptions(USER)) == 1

    assert submit(owner, path).status_code == 303
    body = owner.get("/").text
    assert "가격 알림 구독을 취소했습니다." in body and "가격 알림 구독이 없습니다" in body
    assert price_subscriptions.get_price_subscriptions(USER) == []
    with subscribed.db.sessions() as s:
        assert s.scalar(select(func.count()).select_from(DiscordPriceNotificationOutbox)) == 0
    result = price_service.process_collected_price(
        current_id=1, expected_checked_at=subscribed.checked_at)
    assert result["scanned"] == 0


@pytest.mark.integration
def test_patch_cancel_stops_queued_and_future_notifications(subscribed, owner, monkeypatch):
    assert patch_service.enqueue_pending_patch_notifications()["created"] == 2
    confirmation = owner.get(link(owner, "cancel", "Fixture Patch")).text
    assert str(CHANNEL) in confirmation and "대기 중인 알림 1건" in confirmation
    assert submit(owner, link(owner, "cancel", "Fixture Patch")).status_code == 303
    assert [g["name"] for g in patch_subscriptions.get_subscribed_patch_games(GUILD)] == ["Other Patch"]
    assert 'aria-label="Fixture Patch' not in owner.get("/").text

    # Re-subscribing must not release what was queued before the cancellation.
    patch_subscriptions.subscribe_patch_game(GUILD, 2)
    channel = SimpleNamespace(guild=SimpleNamespace(id=GUILD),
                              send=AsyncMock(return_value=SimpleNamespace(id=1)))
    client = Mock(get_channel=Mock(return_value=channel))
    outcomes = [asyncio.run(dispatcher.dispatch_one_patch_notification(client)) for _ in range(3)]
    assert sorted(outcomes) == ["cancelled", "empty", "sent"]
    channel.send.assert_awaited_once()
    assert "Other Patch" in channel.send.call_args.kwargs["embed"].title
    assert patch_service.enqueue_pending_patch_notifications()["created"] == 0
    with subscribed.db.sessions() as s:
        assert s.scalar(select(func.count()).select_from(DiscordPatchNotificationOutbox)) == 2


@pytest.mark.integration
def test_locked_subscription_reports_failure_and_stays(subscribed, owner):
    path = link(owner, "cancel", "Fixture Game")
    with subscribed.db.sessions.begin() as s:
        s.scalars(select(DiscordPriceSubscription).with_for_update()).one()
        assert submit(owner, path).status_code == 503
    assert len(price_subscriptions.get_price_subscriptions(USER)) == 1
    assert "Fixture Game" in owner.get("/").text


@pytest.mark.integration
def test_new_guild_explicit_subscription_no_retarget_or_backfill(subscribed):
    guild, channel = 1001, 1002
    svc = patch_subscriptions
    assert svc.get_patch_channel(guild) is None
    assert not svc.get_subscribed_patch_games(guild)
    with pytest.raises(ValueError):
        svc.subscribe_patch_game_in_channel(guild, channel, 1)
    assert svc.get_patch_channel(guild) is None  # Failed registration is atomic.
    assert svc.subscribe_patch_game_in_channel(guild, channel, 2) == (True, channel)
    assert svc.subscribe_patch_game_in_channel(guild, channel, 2) == (False, channel)
    assert svc.subscribe_patch_game_in_channel(guild, 1003, 3) == (False, channel)
    assert svc.get_patch_channel(guild) == channel
    assert svc.get_patch_channel(GUILD) == CHANNEL
    with subscribed.db.sessions() as session:
        subscription = session.query(DiscordPatchGameSubscription).filter_by(guild_id=guild).one()
        assert subscription.game_id == 2
        assert subscription.start_after_patch_id > 0
    assert svc.unsubscribe_patch_game(guild, 2)
    assert any(row["game_id"] == 2 for row in svc.get_subscribed_patch_games(GUILD))
