"""Route registration."""

from __future__ import annotations

from fastapi import FastAPI


def register_routes(app: FastAPI) -> None:
    from . import (
        admin_users,
        assumptions_routes,
        auth_routes,
        batches_routes,
        jobs_routes,
        sites_routes,
        submit,
    )

    app.include_router(auth_routes.router)
    app.include_router(admin_users.router)
    app.include_router(assumptions_routes.router)
    app.include_router(submit.router)
    app.include_router(sites_routes.router)
    app.include_router(batches_routes.router)
    app.include_router(jobs_routes.router)


def render(request, template: str, **context):
    """Render a template with the app-wide Jinja environment."""
    templates = request.app.state.templates
    context.setdefault("user", getattr(request.state, "user", None))
    return templates.TemplateResponse(request, template, context)
