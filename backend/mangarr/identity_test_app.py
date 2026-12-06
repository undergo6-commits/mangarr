"""Local integration harness: exposes only identity endpoints and static UI.

Never mount production configuration or media. Bind to loopback via Docker.
"""
from contextlib import asynccontextmanager
from pathlib import Path
from fastapi import FastAPI, Depends
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from mangarr.api.identity import router
from mangarr.api.deps import require_api_access, get_api_key
from mangarr.db import init_db
from mangarr import __version__


@asynccontextmanager
async def lifespan(app):
    await init_db()
    yield


app = FastAPI(lifespan=lifespan)
api = FastAPI(dependencies=[Depends(require_api_access)])
api.include_router(router)
app.mount("/api/v1", api)


@app.get("/initialize.json")
async def initialize():
    return {"apiKey": get_api_key(), "authMode": "external",
            "version": __version__, "urlBase": ""}


@app.get("/ping")
async def ping():
    return {"status": "OK"}


static = Path(__file__).resolve().parent.parent / "static"
if static.is_dir():
    app.mount("/assets", StaticFiles(directory=static / "assets"), name="assets")

    @app.get("/{path:path}")
    async def ui(path: str):
        return FileResponse(static / "index.html")
