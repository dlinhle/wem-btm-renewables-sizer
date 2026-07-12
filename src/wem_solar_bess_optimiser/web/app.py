"""FastAPI app factory and `wem-web` entry point."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import assumptions as assumptions_svc
from . import jobs as jobs_svc
from .config import Settings
from .db import init_schema

log = logging.getLogger("wem_web")

_HERE = Path(__file__).parent


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        settings.ensure_dirs()
        init_schema(settings.db_path)
        assumptions_svc.seed_default_version(settings)
        jobs_svc.recover_orphans(settings)
        pruned = jobs_svc.prune_batch_inputs(settings)
        if pruned:
            log.info("pruned %d orphaned input dir(s)", pruned)
        threads, stop = jobs_svc.start_workers(settings)
        app.state.worker_stop = stop
        _startup_checks()
        yield
        stop.set()
        for thread in threads:
            thread.join(timeout=5)

    app = FastAPI(title="WEM BTM Renewables Sizer", lifespan=lifespan)
    app.state.settings = settings
    app.state.templates = _build_templates()

    # Registered before the /static mount so it isn't shadowed: the design
    # tokens are rendered from branding.py (single source of truth), not a
    # file on disk.
    @app.get("/static/tokens.css", include_in_schema=False)
    def tokens_css():
        from fastapi.responses import Response

        from .. import branding

        return Response(branding.tokens_css(), media_type="text/css")

    app.mount("/static", StaticFiles(directory=_HERE / "static"), name="static")

    from .routes import register_routes

    register_routes(app)

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    @app.exception_handler(404)
    async def not_found(request: Request, exc):
        if "text/html" in request.headers.get("accept", ""):
            return RedirectResponse("/", status_code=303)
        from fastapi.responses import JSONResponse

        return JSONResponse({"detail": "Not found"}, status_code=404)

    return app


def _build_templates() -> Jinja2Templates:
    templates = Jinja2Templates(directory=_HERE / "templates")

    def fmt_aud(v):
        return f"${v:,.0f}" if v is not None else "—"

    def fmt_num(v, digits=1):
        return f"{v:,.{digits}f}" if v is not None else "—"

    templates.env.filters["aud"] = fmt_aud
    templates.env.filters["num"] = fmt_num
    return templates


def _startup_checks() -> None:
    try:
        import highspy  # noqa: F401
        log.info("highspy available — LP dispatch enabled")
    except ImportError:
        log.warning("highspy NOT installed — jobs using dispatch=lp will fail")
    try:
        from ..solar.profile import list_helioscope_azimuths
        azimuths = list_helioscope_azimuths()
        log.info("solar_base_data: %d azimuth folder(s) found", len(azimuths))
        if not azimuths:
            log.warning(
                "no solar_base_data azimuth folders — solar profiles fall back to synthetic"
            )
    except Exception as exc:
        log.warning("solar_base_data check failed: %s", exc)


app = create_app()


def main() -> None:
    import uvicorn

    uvicorn.run(
        "wem_solar_bess_optimiser.web.app:app", host="127.0.0.1", port=8000,
        workers=1,
    )


if __name__ == "__main__":
    main()
