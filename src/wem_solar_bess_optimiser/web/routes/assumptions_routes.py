"""Global assumptions: version list, editor, validation, activation (admin)."""

from __future__ import annotations

import difflib
import sqlite3

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse

from .. import assumptions as assumptions_svc
from ..auth import get_settings, require_admin, require_user
from ..config import Settings
from ..db import connect
from . import render

router = APIRouter(prefix="/assumptions")


@router.get("")
def list_versions(
    request: Request,
    user: sqlite3.Row = Depends(require_user),
    settings: Settings = Depends(get_settings),
):
    with connect(settings.db_path) as conn:
        versions = assumptions_svc.list_versions(conn)
    return render(request, "assumptions_list.html", user=user, versions=versions)


@router.get("/{version_id}")
def view_version(
    request: Request,
    version_id: int,
    user: sqlite3.Row = Depends(require_user),
    settings: Settings = Depends(get_settings),
):
    with connect(settings.db_path) as conn:
        version = assumptions_svc.get_version(conn, version_id)
        active = assumptions_svc.active_version(conn)
    if version is None:
        raise HTTPException(404, "No such version")
    diff_html = None
    if active and active["id"] != version["id"]:
        diff_html = difflib.HtmlDiff(wrapcolumn=80).make_table(
            active["yaml_text"].splitlines(),
            version["yaml_text"].splitlines(),
            fromdesc=f"active (v{active['id']})",
            todesc=f"v{version['id']}",
            context=True,
            numlines=3,
        )
    return render(
        request, "assumptions_view.html", user=user,
        version=version, active=active, diff_html=diff_html,
    )


@router.get("/{version_id}/edit")
def edit_form(
    request: Request,
    version_id: int,
    user: sqlite3.Row = Depends(require_admin),
    settings: Settings = Depends(get_settings),
):
    with connect(settings.db_path) as conn:
        version = assumptions_svc.get_version(conn, version_id)
    if version is None:
        raise HTTPException(404, "No such version")
    return render(
        request, "assumptions_edit.html", user=user,
        base_version=version, yaml_text=version["yaml_text"],
        validation=None, comment="",
    )


@router.post("/validate")
def validate(
    request: Request,
    yaml_text: str = Form(...),
    user: sqlite3.Row = Depends(require_admin),
):
    result = assumptions_svc.validate_yaml(yaml_text)
    return render(request, "partials/validation_result.html", user=user, validation=result)


@router.post("")
def save_version(
    request: Request,
    yaml_text: str = Form(...),
    comment: str = Form(""),
    base_version_id: int = Form(...),
    activate: bool = Form(False),
    user: sqlite3.Row = Depends(require_admin),
    settings: Settings = Depends(get_settings),
):
    result = assumptions_svc.validate_yaml(yaml_text)
    if not result.ok:
        with connect(settings.db_path) as conn:
            base = assumptions_svc.get_version(conn, base_version_id)
        return render(
            request, "assumptions_edit.html", user=user,
            base_version=base, yaml_text=yaml_text,
            validation=result, comment=comment,
        )
    version_id = assumptions_svc.create_version(
        settings, yaml_text, comment.strip() or "(no comment)", user["id"], activate
    )
    return RedirectResponse(f"/assumptions/{version_id}", status_code=303)


@router.post("/{version_id}/activate")
def activate(
    version_id: int,
    user: sqlite3.Row = Depends(require_admin),
    settings: Settings = Depends(get_settings),
):
    with connect(settings.db_path) as conn:
        if assumptions_svc.get_version(conn, version_id) is None:
            raise HTTPException(404, "No such version")
    assumptions_svc.activate_version(settings, version_id)
    return RedirectResponse(f"/assumptions/{version_id}", status_code=303)
