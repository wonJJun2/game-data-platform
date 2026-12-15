"""Owner dashboard: subscriptions from the bot's database, plus local run logs.

Bound to loopback by scripts/dashboard.sh. Without an owner password it is
read-only and answers local host names only.
"""
from datetime import datetime, timedelta, timezone
import hmac
import json
import os
from pathlib import Path
import re
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import FileResponse, PlainTextResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from . import compose_db, operations_auth as auth, operations_roster as roster_store
from .discord_patch_subscription_service import patch_removal_statement
from .discord_price_subscription_service import (
    price_removal_statement,
    price_target_change_statement,
)

KST = timezone(timedelta(hours=9))
LOGS = Path("logs")
ROOT = Path(__file__).resolve().parent
app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
templates = Jinja2Templates(directory=str(ROOT / "templates"))
THEME_COOKIE, THEMES = "gdp_theme", ("light", "dark")
LOCAL_HOSTS = {"localhost", "127.0.0.1"}
HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": ("default-src 'none'; style-src 'unsafe-inline'; font-src 'self'; "
                                f"img-src {roster_store.IMAGE_HOST}; form-action 'self'; "
                                "frame-ancestors 'none'; base-uri 'none'"),
    # Not "no-referrer": browsers would then send "Origin: null" with our own forms.
    "Referrer-Policy": "same-origin",
    "X-Content-Type-Options": "nosniff",
}


def remote_host():
    """The one private (tailnet) host name the owner allowed, if any."""
    return os.environ.get("DASHBOARD_REMOTE_HOST", "").strip().lower() or None


@app.middleware("http")
async def guard(request: Request, call_next):
    """Reject unknown host names (DNS rebinding) and cross-site writes."""
    host = request.headers.get("host", "").lower()
    name = host.rsplit(":", 1)[0]
    remote = name == remote_host()
    if name not in LOCAL_HOSTS and not (remote and auth.configured()):
        return PlainTextResponse("허용되지 않은 주소입니다.", status_code=403, headers=HEADERS)
    if request.method not in ("GET", "HEAD"):
        origin = urlsplit(request.headers.get("origin", ""))
        if origin.scheme != ("https" if remote else "http") or origin.netloc.lower() != host:
            return PlainTextResponse("다른 사이트에서 온 요청입니다.", status_code=403, headers=HEADERS)
    response = await call_next(request)
    for key, value in HEADERS.items():
        response.headers.setdefault(key, value)
    return response


def current_session(request: Request):
    return auth.session(request.cookies.get(auth.COOKIE))


def viewer(request: Request):
    """Viewing needs a sign-in as soon as an owner password exists."""
    session = current_session(request)
    if session is None and auth.configured():
        raise HTTPException(303, headers={"Location": "/login"})
    return session


def owner(request: Request):
    session = current_session(request)
    if session is None:
        raise HTTPException(401, "소유자 로그인이 필요합니다.")
    return session


def owner_write(request: Request, csrf: str = Form("")):
    session = owner(request)
    if not hmac.compare_digest(csrf.encode("utf-8"), session["csrf"].encode("utf-8")):
        raise HTTPException(403, "요청을 확인할 수 없습니다. 목록에서 다시 시도해 주세요.")
    return session


def page(request, name, session, status_code=200, **context):
    theme = request.cookies.get(THEME_COOKIE)
    return templates.TemplateResponse(
        request=request, name=name, status_code=status_code,
        context={"session": session, "theme": theme if theme in THEMES else None, **context},
    )


def message(request, session, status_code, title, body):
    return page(request, "operations_action.html", session, status_code,
                view="message", title=title, body=body)


@app.exception_handler(HTTPException)
def http_error(request: Request, exc: HTTPException):
    if exc.status_code == 303:
        return RedirectResponse(exc.headers["Location"], status_code=303)
    return message(request, None, exc.status_code, "요청을 처리하지 않았습니다", exc.detail)


@app.exception_handler(compose_db.DatabaseUnavailable)
def database_error(request: Request, exc: compose_db.DatabaseUnavailable):
    if request.method == "GET":
        title, body = "DB에 연결할 수 없습니다", "DB가 켜진 뒤 다시 시도해 주세요. 바뀐 내용은 없습니다."
    else:
        title = "변경을 저장하지 못했습니다"
        body = "DB가 저장 완료를 확인해 주지 않았습니다. 목록에서 현재 상태를 확인한 뒤 다시 시도해 주세요."
    return message(request, current_session(request), 503, title, body)


def clock(value):
    return value.astimezone(KST).strftime("%Y-%m-%d %H:%M KST")


def scan(logs):
    runs = []
    for path in sorted(logs.glob("collect-once-*.log"), reverse=True)[:80]:
        match = re.fullmatch(r"collect-once-(\d{8}T\d{6}Z)-[A-Za-z0-9]+\.log", path.name)
        if not match or path.is_symlink():
            continue
        try:
            started = datetime.strptime(match[1], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
            with path.open("rb") as file:
                file.seek(max(0, path.stat().st_size - 64 * 1024))
                lines = file.read(64 * 1024).decode("utf-8", errors="replace").splitlines()
        except (ValueError, OSError):
            continue
        result, code = {}, None
        for line in lines:
            if line.startswith('{"status":'):
                try:
                    parsed = json.loads(line)
                    if isinstance(parsed, dict):
                        result = parsed
                except ValueError:
                    pass
            elif line.startswith("Finished with exit code "):
                try:
                    code = int(line.split()[-1])
                except ValueError:
                    pass
        runs.append((started, result, code))
    return sorted(runs, key=lambda r: r[0], reverse=True)


def reason(result, code):
    failures = []
    for key, label in (("patch", "패치 수집"), ("patch_outbox", "패치 알림 등록"),
                       ("price", "가격 수집"), ("discord", "디스코드 연결"),
                       ("patch_delivery", "패치 알림"), ("price_delivery", "가격 알림")):
        item = result.get(key, {})
        if not isinstance(item, dict):
            continue
        if item.get("error") or item.get("failed") or item.get("retry") or item.get("stale"):
            failures.append(label + " 실패 또는 재시도 필요")
        elif key == "patch" and item.get("status") not in (None, "success"):
            failures.append(label + " 일부 실패")
        if item.get("limit_reached"):
            failures.append(label + " 처리 한도 도달")
    if not failures and code not in (0, None):
        failures.append("수집 또는 종료 실패 (코드 " + str(code) + ")")
    return failures


def local_time(value):
    try:
        return clock(datetime.fromisoformat(value))
    except (TypeError, ValueError):
        return None


@app.get("/")
def dashboard(request: Request, session=Depends(viewer)):
    runs = scan(LOGS)
    roster = roster_store.read_roster(LOGS / "operations-roster.json")
    for row in roster["price"]:
        row["observed"] = local_time(row.get("checked_at"))
    roster["observed"] = local_time(roster.get("read_at"))
    flash = None
    if session:
        flash, session["flash"] = session["flash"], None
    latest = runs[0] if runs else None
    last_success = next((r for r in runs if r[1].get("status") == "success" and r[2] == 0), None)
    return page(
        request, "operations.html", session, roster=roster, flash=flash,
        can_manage=session is not None and roster["state"] == "live",
        configured=auth.configured(),
        last_success=clock(last_success[0]) if last_success else None,
        latest_at=clock(latest[0]) if latest else None,
        code=latest[2] if latest else None, result=latest[1] if latest else {},
        failures=reason(latest[1], latest[2]) if latest else [],
    )


@app.get("/pretendard.woff2")
def font():
    return FileResponse(ROOT / "static/fonts/PretendardVariable.woff2", media_type="font/woff2",
                        headers={"Cache-Control": "public, max-age=31536000, immutable"})


def signed_in(request, token):
    response = RedirectResponse("/", status_code=303)
    response.set_cookie(
        auth.COOKIE, token, max_age=auth.SESSION_SECONDS, httponly=True, samesite="strict",
        secure=request.headers["host"].lower().rsplit(":", 1)[0] not in LOCAL_HOSTS,
    )
    return response


def setup_page(request, status=200, error=None):
    return page(request, "operations_action.html", None, status, view="setup",
                title="관리자 비밀번호 정하기", minimum=auth.MIN_PASSWORD, error=error)


@app.get("/setup")
def setup_form(request: Request):
    return RedirectResponse("/", status_code=303) if auth.configured() else setup_page(request)


@app.post("/setup")
def setup(request: Request, password: str = Form(""), repeat: str = Form("")):
    """First run only. Until a password exists, guard() admits local host names alone."""
    if auth.configured():
        raise HTTPException(403, "이미 관리자 비밀번호가 있습니다. 로그인해 주세요.")
    if password != repeat:
        return setup_page(request, 422, "두 비밀번호가 다릅니다.")
    try:
        auth.set_password(password)
    except ValueError as exc:
        return setup_page(request, 422, str(exc))
    return signed_in(request, auth.sign_in(password))


@app.post("/theme")
def set_theme(request: Request, theme: str = Form("")):
    """A display preference for this browser; without one the device setting applies."""
    if theme not in THEMES:
        raise HTTPException(422, "지원하지 않는 화면 모드입니다.")
    back = urlsplit(request.headers.get("referer", "")).path
    response = RedirectResponse(back if re.fullmatch(r"/[\w/]*", back) and "//" not in back else "/",
                                status_code=303)
    response.set_cookie(THEME_COOKIE, theme, max_age=365 * 24 * 60 * 60, httponly=True, samesite="strict")
    return response


@app.get("/login")
def login_form(request: Request):
    if current_session(request) or not auth.configured():
        return RedirectResponse("/", status_code=303)
    return page(request, "operations_action.html", None, view="login", title="소유자 로그인")


@app.post("/login")
def login(request: Request, password: str = Form("")):
    error, status = "비밀번호가 맞지 않습니다.", 401
    token = None
    try:
        token = auth.sign_in(password)
    except auth.TooManyAttempts:
        error, status = "실패가 반복되어 잠시 막았습니다. 15분 뒤 다시 시도해 주세요.", 429
    if token is None:
        return page(request, "operations_action.html", None, status,
                    view="login", title="소유자 로그인", error=error)
    return signed_in(request, token)


@app.post("/logout")
def logout(request: Request, session=Depends(owner_write)):
    auth.sign_out(request.cookies.get(auth.COOKIE))
    response = RedirectResponse("/", status_code=303)
    response.delete_cookie(auth.COOKIE)
    return response


def gone(request, session):
    return message(request, session, 404, "구독을 찾을 수 없습니다",
                   "이미 취소되었거나 Discord에서 바뀐 구독입니다. 변경한 내용은 없습니다.")


def finish(session, text):
    session["flash"] = text
    return RedirectResponse("/", status_code=303)


@app.get("/{kind}/{subscription_id}/cancel")
def cancel_form(request: Request, kind: str, subscription_id: int, session=Depends(owner)):
    row = roster_store.find(kind, subscription_id) if kind in ("price", "patch") else None
    if row is None:
        return gone(request, session)
    return page(request, "operations_action.html", session, view="cancel", kind=kind, row=row,
                title="가격 알림 구독 취소" if kind == "price" else "패치노트 구독 취소")


@app.post("/price/{subscription_id}/cancel")
def cancel_price(request: Request, subscription_id: int, session=Depends(owner_write)):
    row = roster_store.find("price", subscription_id)
    if row is None or not compose_db.write(
        price_removal_statement(row["user_id"], row["game_id"], row["country_code"])
    ):
        return gone(request, session)
    return finish(session, f"{row['game']} 가격 알림 구독을 취소했습니다.")


@app.post("/patch/{subscription_id}/cancel")
def cancel_patch(request: Request, subscription_id: int, session=Depends(owner_write)):
    row = roster_store.find("patch", subscription_id)
    if row is None or not compose_db.write(
        patch_removal_statement(row["guild_id"], row["game_id"])
    ):
        return gone(request, session)
    return finish(session, f"{row['game']} 패치노트 구독을 취소했습니다.")


def target_page(request, session, row, status=200, value=None, error=None):
    row["observed"] = local_time(row["checked_at"])
    return page(request, "operations_action.html", session, status, view="target", row=row,
                title="목표가 변경", value=row["target_value"] if value is None else value, error=error)


@app.get("/price/{subscription_id}/target")
def target_form(request: Request, subscription_id: int, session=Depends(owner)):
    row = roster_store.find("price", subscription_id)
    return target_page(request, session, row) if row else gone(request, session)


@app.post("/price/{subscription_id}/target")
def change_target(request: Request, subscription_id: int, target: str = Form(""),
                  session=Depends(owner_write)):
    row = roster_store.find("price", subscription_id)
    if row is None:
        return gone(request, session)
    digits = target.strip().replace(",", "")
    try:
        if not re.fullmatch(r"[0-9]{1,15}", digits):
            raise ValueError("Not a whole number of won")
        statement = price_target_change_statement(
            row["user_id"], row["game_id"], int(digits), row["country_code"],
        )
    except ValueError:
        return target_page(request, session, row, 422, target[:20],
                           "1원 이상의 정수(원)로 입력해 주세요.")
    price = f"{int(digits):,}원"
    if int(digits) == row["target_value"]:
        return finish(session, f"{row['game']} 목표가는 이미 {price}입니다. 바뀐 내용은 없습니다.")
    if not compose_db.write(statement):
        return gone(request, session)
    return finish(session, f"{row['game']} 목표가를 {price}으로 변경했습니다.")
