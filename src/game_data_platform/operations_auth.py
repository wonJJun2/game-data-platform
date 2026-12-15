"""Single-owner sign-in for the local operations dashboard.

The password hash lives outside the repository, so it is never mounted into or
copied to a container. Sessions live in this process: a restart signs out.
"""
from getpass import getpass
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import tempfile
import threading
import time

COOKIE = "gdp_operations"
SESSION_SECONDS = 12 * 60 * 60
MIN_PASSWORD = 12
MAX_FAILURES = 5
FAILURE_WINDOW = 15 * 60
SCRYPT = {"n": 2**15, "r": 8, "p": 1, "maxmem": 64 * 1024 * 1024}

_lock = threading.Lock()
_sessions: dict[str, dict] = {}
_failures: list[float] = []


class TooManyAttempts(Exception):
    pass


def owner_file() -> Path:
    default = Path.home() / ".config" / "game-data-platform" / "dashboard-owner.json"
    return Path(os.environ.get("DASHBOARD_OWNER_FILE") or default)


def configured() -> bool:
    # A damaged file still counts: sign-in then fails instead of opening up.
    return owner_file().exists()


def _digest(password: str, salt: bytes) -> str:
    return hashlib.scrypt(password.encode("utf-8"), salt=salt, **SCRYPT).hex()


def _stored() -> dict | None:
    try:
        stored = json.loads(owner_file().read_text(encoding="utf-8"))
        bytes.fromhex(stored["salt"]), bytes.fromhex(stored["hash"])
        return stored
    except (OSError, ValueError, KeyError, TypeError):
        return None


def set_password(password: str) -> None:
    if len(password) < MIN_PASSWORD:
        raise ValueError(f"비밀번호는 {MIN_PASSWORD}자 이상이어야 합니다.")
    salt = secrets.token_bytes(16)
    path = owner_file()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as handle:  # mode 0600
        json.dump({"salt": salt.hex(), "hash": _digest(password, salt)}, handle)
    Path(handle.name).replace(path)


def sign_in(password: str) -> str | None:
    """Return a new session token, or None if the password is wrong."""
    now = time.monotonic()
    with _lock:
        _failures[:] = [at for at in _failures if now - at < FAILURE_WINDOW]
        if len(_failures) >= MAX_FAILURES:
            raise TooManyAttempts
        _failures.append(now)  # Counted up front so parallel guesses cannot slip by.
    stored = _stored()
    if stored is None or not hmac.compare_digest(
        _digest(password, bytes.fromhex(stored["salt"])), stored["hash"]
    ):
        return None
    token = secrets.token_urlsafe(32)
    with _lock:
        _failures.clear()
        for key in [k for k, s in _sessions.items() if s["expires"] <= now]:
            del _sessions[key]
        _sessions[_key(token)] = {
            "csrf": secrets.token_urlsafe(32), "expires": now + SESSION_SECONDS,
            "owner": stored["hash"], "flash": None,
        }
    return token


def _key(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def session(token: str | None) -> dict | None:
    """The live session. Changing the password ends every earlier one."""
    if not token:
        return None
    found = _sessions.get(_key(token))
    stored = _stored()
    if found is None or stored is None or found["expires"] <= time.monotonic():
        return None
    return found if found["owner"] == stored["hash"] else None


def sign_out(token: str | None) -> None:
    if token:
        _sessions.pop(_key(token), None)


def main() -> int:
    password = getpass(f"새 소유자 비밀번호 ({MIN_PASSWORD}자 이상): ")
    if password != getpass("한 번 더 입력: "):
        print("두 입력이 다릅니다. 저장하지 않았습니다.")
        return 1
    try:
        set_password(password)
    except ValueError as exc:
        print(exc)
        return 1
    print(f"저장했습니다: {owner_file()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
