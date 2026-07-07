"""Login / logout."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse

from ..auth import (
    SESSION_COOKIE,
    create_session,
    delete_session,
    get_settings,
    verify_password,
)
from ..config import Settings
from ..db import connect, query_one
from . import render

router = APIRouter()


def _safe_next(next_url: str | None) -> str:
    # Only allow same-site relative paths to prevent open redirects.
    if next_url and next_url.startswith("/") and not next_url.startswith("//"):
        return next_url
    return "/"


@router.get("/login")
def login_form(request: Request, next: str = "/"):
    return render(request, "login.html", next=_safe_next(next), error=None)


@router.post("/login")
def login(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    next: str = Form("/"),
    settings: Settings = Depends(get_settings),
):
    with connect(settings.db_path) as conn:
        user = query_one(
            conn, "SELECT * FROM users WHERE username = ? AND disabled = 0", (username,)
        )
        if user is None or not verify_password(user["password_hash"], password):
            return render(
                request, "login.html", next=_safe_next(next),
                error="Invalid username or password",
            )
        token = create_session(conn, user["id"], settings.session_ttl_days)
    response = RedirectResponse(_safe_next(next), status_code=303)
    response.set_cookie(
        SESSION_COOKIE,
        token,
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
        max_age=settings.session_ttl_days * 86400,
    )
    return response


@router.post("/logout")
def logout(request: Request, settings: Settings = Depends(get_settings)):
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        with connect(settings.db_path) as conn:
            delete_session(conn, token)
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(SESSION_COOKIE)
    return response
