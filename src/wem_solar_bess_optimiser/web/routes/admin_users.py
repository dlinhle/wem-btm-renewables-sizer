"""Admin-only user management."""

from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse

from ..auth import (
    delete_user_sessions,
    get_settings,
    hash_password,
    require_admin,
)
from ..config import Settings
from ..db import connect, query_all
from . import render

router = APIRouter(prefix="/admin/users")


@router.get("")
def list_users(
    request: Request,
    user: sqlite3.Row = Depends(require_admin),
    settings: Settings = Depends(get_settings),
    error: str = "",
):
    with connect(settings.db_path) as conn:
        users = query_all(conn, "SELECT * FROM users ORDER BY username")
    return render(request, "users.html", user=user, users=users, error=error)


@router.post("")
def create_user(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    role: str = Form("user"),
    user: sqlite3.Row = Depends(require_admin),
    settings: Settings = Depends(get_settings),
):
    if role not in ("admin", "user"):
        raise HTTPException(400, "Bad role")
    username = username.strip()
    if not username or not password:
        return RedirectResponse("/admin/users?error=Username+and+password+required", 303)
    try:
        with connect(settings.db_path) as conn:
            conn.execute(
                "INSERT INTO users (username, password_hash, role) VALUES (?, ?, ?)",
                (username, hash_password(password), role),
            )
    except sqlite3.IntegrityError:
        return RedirectResponse("/admin/users?error=Username+already+exists", 303)
    return RedirectResponse("/admin/users", 303)


def _target_user(conn, user_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "No such user")
    return row


@router.post("/{user_id}/toggle-disabled")
def toggle_disabled(
    user_id: int,
    user: sqlite3.Row = Depends(require_admin),
    settings: Settings = Depends(get_settings),
):
    if user_id == user["id"]:
        return RedirectResponse("/admin/users?error=Cannot+disable+yourself", 303)
    with connect(settings.db_path) as conn:
        target = _target_user(conn, user_id)
        new_val = 0 if target["disabled"] else 1
        conn.execute("UPDATE users SET disabled = ? WHERE id = ?", (new_val, user_id))
        if new_val:
            delete_user_sessions(conn, user_id)
    return RedirectResponse("/admin/users", 303)


@router.post("/{user_id}/role")
def set_role(
    user_id: int,
    role: str = Form(...),
    user: sqlite3.Row = Depends(require_admin),
    settings: Settings = Depends(get_settings),
):
    if role not in ("admin", "user"):
        raise HTTPException(400, "Bad role")
    if user_id == user["id"]:
        return RedirectResponse("/admin/users?error=Cannot+change+your+own+role", 303)
    with connect(settings.db_path) as conn:
        _target_user(conn, user_id)
        conn.execute("UPDATE users SET role = ? WHERE id = ?", (role, user_id))
    return RedirectResponse("/admin/users", 303)


@router.post("/{user_id}/reset-password")
def reset_password(
    user_id: int,
    password: str = Form(...),
    user: sqlite3.Row = Depends(require_admin),
    settings: Settings = Depends(get_settings),
):
    if not password:
        return RedirectResponse("/admin/users?error=Password+required", 303)
    with connect(settings.db_path) as conn:
        _target_user(conn, user_id)
        conn.execute(
            "UPDATE users SET password_hash = ? WHERE id = ?",
            (hash_password(password), user_id),
        )
        delete_user_sessions(conn, user_id)
    return RedirectResponse("/admin/users", 303)
