import asyncio
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import __version__
from .api import (
    apikeys,
    calendar,
    database,
    import_lists,
    issues,
    kavita_status,
    library,
    library_import,
    queue,
    search,
    series,
    settings,
    suwayomi,
    system,
    sysinfo,
)
from .api import catalog as catalog_api
from .api import source_report as source_report_api
from .api import performance as performance_api
from .api.deps import get_api_key, require_api_access
from .browser_setup import load_browser_login, prepare_environment_login
from .config import config
from .db import init_db
from .jobs import scheduler
from .security import access_boundary

logging.basicConfig(
    level=config.log_level,
    format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
)
# HTTP client request URLs/debug transport records may contain integration
# credentials (notably Kavita's required apiKey query parameter).
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
log = logging.getLogger("mangarr")


@asynccontextmanager
async def lifespan(app: FastAPI):
    if not config.auth_username and load_browser_login() is None:
        if config.allow_unauthenticated_browser:
            log.warning("Browser login is disabled; reachable clients can obtain API access. Set MANGARR_AUTH_USERNAME and MANGARR_AUTH_PASSWORD to enable login.")
        else:
            log.info("Open Mangarr on a trusted network to create the browser login.")
    # Fork: a restore staged from System → Database replaces the database
    # here, before anything opens it
    from . import logbuffer
    from .maintenance import apply_pending_restore
    from .workers import install_default_pool
    install_default_pool()  # fork: larger pool for file work (see workers.py)
    logbuffer.install(config.data_dir, config.log_level)
    apply_pending_restore()
    # Fork: undo any in-place ComicInfo edit a crash interrupted
    from .comicinfo import recover_journals
    try:
        undone = await asyncio.to_thread(recover_journals)
    except Exception:
        log.exception("could not check interrupted ComicInfo edits")
    else:
        if undone:
            log.warning("restored %d archive(s) whose ComicInfo edit was interrupted", undone)
    await init_db()
    app.state.environment_login = await prepare_environment_login()
    await scheduler.start()
    log.info("Mangarr %s ready on %s:%d", __version__, config.host, config.port)
    yield
    # Fork (review KAV-R02): save Kavita scan requests still in flight
    from . import kavita_sync
    await kavita_sync.drain()
    # Fork (catalog): let background catalog writes (observations, Fix Match
    # identity decisions) finish instead of dropping them
    from . import catalog_bridge
    try:
        await asyncio.wait_for(catalog_bridge.drain(), timeout=30)
    except Exception:  # noqa: BLE001
        log.warning("catalog writes still running at shutdown were not awaited")
    scheduler.shutdown()


app = FastAPI(title="Mangarr", version=__version__, lifespan=lifespan)
app.middleware("http")(access_boundary)
# Fork (PERF-06): count outgoing web requests per site and reason
from . import request_stats  # noqa: E402

request_stats.install()
app.middleware("http")(request_stats.label_page_requests)

api = FastAPI(dependencies=[Depends(require_api_access)])
api.include_router(series.router)
api.include_router(library_import.router)
api.include_router(library.router)
api.include_router(calendar.router)
api.include_router(import_lists.router)
api.include_router(issues.router)
api.include_router(search.router)
api.include_router(queue.router)
api.include_router(settings.router)
api.include_router(apikeys.router)
api.include_router(system.router)
api.include_router(performance_api.router)  # fork: System → Performance
api.include_router(database.router)
api.include_router(sysinfo.router)
api.include_router(suwayomi.router)
api.include_router(kavita_status.router)
api.include_router(source_report_api.router)
api.include_router(catalog_api.router)
app.mount("/api/v1", api)


@app.get("/initialize.json")
async def initialize(request: Request):
    """Browser bootstrap, protected by the browser access boundary."""
    mode = "environment" if config.auth_username else "managed" if request.state.browser_session else "external"
    return {"apiKey": get_api_key() if mode == "external" else "", "authMode": mode,
            "version": __version__, "urlBase": ""}


@app.get("/ping")
async def ping():
    """Liveness probe for the Docker HEALTHCHECK and uptime monitors, like
    the *arr apps' /ping. Public on purpose (it sits outside /api/v1, so no
    X-Api-Key) and deliberately cheap: no database, no sources, no secrets."""
    return {"status": "OK"}


# Serve the built frontend if present (production/Docker)
STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
if STATIC_DIR.is_dir():
    app.mount("/assets", StaticFiles(directory=STATIC_DIR / "assets"), name="assets")

    @app.get("/{full_path:path}")
    async def spa(full_path: str):
        if full_path:
            # resolve + containment check: the route param is percent-decoded,
            # so "..%2f" sequences would otherwise escape the static dir
            candidate = (STATIC_DIR / full_path).resolve()
            if candidate.is_relative_to(STATIC_DIR) and candidate.is_file():
                return FileResponse(candidate)
        return FileResponse(STATIC_DIR / "index.html")
else:

    @app.get("/")
    async def root():
        return JSONResponse({"app": "mangarr", "version": __version__, "ui": "not built"})


def run() -> None:
    import uvicorn

    uvicorn.run(
        "mangarr.main:app", host=config.host, port=config.port, log_level="info",
        forwarded_allow_ips=os.environ.get("FORWARDED_ALLOW_IPS", ""),
    )


if __name__ == "__main__":
    run()
