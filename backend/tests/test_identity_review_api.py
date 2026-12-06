import time

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from sqlalchemy import select

from mangarr.api import identity
from mangarr.db import get_session
from mangarr.models import Base, Series, KavitaSync, IdentityReview


async def test_review_api(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'review.db'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with sessions() as session:
        session.add(Series(id=1, title="Test", mangaupdates_id=123))
        session.add(KavitaSync(series_id=1, kavita_series_id=9))
        await session.commit()

    async def dependency():
        async with sessions() as session:
            yield session

    app = FastAPI()
    app.include_router(identity.router)
    app.dependency_overrides[get_session] = dependency
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            body = {"token": "test", "catalog_id": 42, "decision": "approved"}
            assert (await client.post("/identity/review", json=body)).status_code == 409
            identity._review_tokens["test"] = (time.monotonic(), 1, 123, 9, {42})
            assert (await client.post("/identity/review", json={**body, "catalog_id": 43})).status_code == 422
            assert (await client.post("/identity/review", json=body)).status_code == 200
            assert (await client.post("/identity/review", json=body)).status_code == 409
            rows = (await client.get("/identity/reviews")).json()
            assert rows[0]["decision"] == "approved"
            identity._review_tokens["test"] = (time.monotonic(), 1, 999, 9, {42})
            assert (await client.post("/identity/review", json=body)).status_code == 409
        async with sessions() as session:
            assert (await session.get(Series, 1)).mangaupdates_id == 123
            assert (await session.scalars(select(IdentityReview))).one().catalog_id == 42
    finally:
        identity._review_tokens.pop("test", None)
        await engine.dispose()
