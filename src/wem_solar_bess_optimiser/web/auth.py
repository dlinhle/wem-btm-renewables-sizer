"""Password hashing, DB-backed sessions, and FastAPI auth dependencies."""

from __future__ import annotations

import secrets
import sqlite3
from datetime import datetime, timedelta, timezone

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from fastapi import Depends, HTTPException, Request, status

from .config import Settings
from .db import connect, query_one

SESSION_COOKIE = "wem_session"

_hasher = PasswordHasher()


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return _hasher.verify(password_hash, password)
    except VerifyMismatchError:
        return False


def create_session(conn: sqlite3.Connection, user_id: int, ttl_days: int) -> str:
    token = secrets.token_urlsafe(32)
    expires = datetime.now(timezone.utc) + timedelta(days=ttl_days)
    conn.execute(
        "INSERT INTO sessions (token, user_id, expires_at) VALUES (?, ?, ?)",
        (token, user_id, expires.strftime("%Y-%m-%d %H:%M:%S")),
    )
    return token


def delete_session(conn: sqlite3.Connection, token: str) -> None:
    conn.execute("DELETE FROM sessions WHERE token = ?", (token,))


def delete_user_sessions(conn: sqlite3.Connection, user_id: int) -> None:
    conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))


def user_for_token(conn: sqlite3.Connection, token: str) -> sqlite3.Row | None:
    return query_one(
        conn,
        """
        SELECT u.* FROM sessions s JOIN users u ON u.id = s.user_id
        WHERE s.token = ? AND s.expires_at > datetime('now') AND u.disabled = 0
        """,
        (token,),
    )


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


def current_user(request: Request, settings: Settings = Depends(get_settings)) -> sqlite3.Row:
    token = request.cookies.get(SESSION_COOKIE)
    user = None
    if token:
        with connect(settings.db_path) as conn:
            user = user_for_token(conn, token)
    if user is None:
        if "text/html" in request.headers.get("accept", ""):
            raise HTTPException(
                status_code=status.HTTP_303_SEE_OTHER,
                headers={"Location": f"/login?next={request.url.path}"},
            )
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)
    return user


def require_user(user: sqlite3.Row = Depends(current_user)) -> sqlite3.Row:
    return user


def require_admin(user: sqlite3.Row = Depends(current_user)) -> sqlite3.Row:
    if user["role"] != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin only")
    return user
