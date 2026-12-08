"""FastAPI board API with cursor-based replay for HTTP and external writers."""

import asyncio
import logging
import sqlite3
from collections.abc import AsyncGenerator, Generator
from contextlib import asynccontextmanager, contextmanager, suppress
from dataclasses import asdict
from pathlib import Path
from typing import Annotated

from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse

from canban import __version__
from canban.backend.errors import CanbanError
from canban.backend.kernel import CardRecord, EventRecord, Operation, OpOutcome
from canban.backend.models import BoardSnapshot
from canban.backend.schemas import (
    ArchiveBody,
    CreateBody,
    MoveBody,
    OpRequest,
    OpResponse,
    PatchBody,
    UnarchiveBody,
    operation,
)
from canban.backend.store import CanbanStore


class EventHub:
    """Coalesce wakeups. Each subscriber reads the durable log from its own cursor."""

    def __init__(self) -> None:
        self.subscribers: set[asyncio.Event] = set()

    @contextmanager
    def subscribe(self) -> Generator[asyncio.Event, None, None]:
        wake = asyncio.Event()
        self.subscribers.add(wake)
        try:
            yield wake
        finally:
            self.subscribers.remove(wake)

    def notify(self) -> None:
        for wake in self.subscribers:
            wake.set()


def create_app(
    save_path: Path,
    *,
    cors_origins: list[str] | None = None,
    poll_interval_seconds: float = 0.15,
    reload_config: bool = False,
) -> FastAPI:
    if poll_interval_seconds <= 0:
        raise ValueError("poll_interval_seconds must be positive")
    hub = EventHub()

    async def watch(store: CanbanStore) -> None:
        seen_seq = 0
        config_mtime = None
        while True:
            if reload_config:
                try:
                    mtime = store.config_path.stat().st_mtime_ns
                    if mtime != config_mtime:
                        await asyncio.to_thread(store.reload_config)
                        config_mtime = mtime
                except (CanbanError, OSError) as exc:
                    logging.getLogger(__name__).warning("Could not reload Canban config: %s", exc)
            try:
                seq = await asyncio.to_thread(store.latest_seq)
                if seq != seen_seq:
                    hub.notify()
                    seen_seq = seq
            except sqlite3.Error as exc:
                logging.getLogger(__name__).warning("Could not poll Canban event sequence: %s", exc)
            await asyncio.sleep(poll_interval_seconds)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
        with CanbanStore(save_path) as store:
            app.state.store = store
            poller = asyncio.create_task(watch(store))
            try:
                yield
            finally:
                poller.cancel()
                with suppress(asyncio.CancelledError):
                    await poller

    app = FastAPI(title="Peanuts Canban", version=__version__, lifespan=lifespan)
    if cors_origins:
        app.add_middleware(CORSMiddleware, allow_origins=cors_origins, allow_methods=["*"], allow_headers=["*"])

    def store() -> CanbanStore:
        active_store: CanbanStore = app.state.store
        return active_store

    @app.exception_handler(CanbanError)
    async def handle_error(_request: Request, err: CanbanError) -> JSONResponse:
        return JSONResponse(err.to_dict(), status_code=err.status_code)

    @app.get("/api/v1/health")
    def health() -> dict[str, str | int]:
        return {"status": "ok", "version": __version__, "latest_seq": store().latest_seq()}

    @app.get("/api/v1/board")
    def board(include_archived: bool = False) -> BoardSnapshot:
        return store().board(include_archived=include_archived)

    @app.get("/api/v1/cards/{card_ref}")
    def get_card(card_ref: str) -> CardRecord:
        return store().get_card(card_ref)

    async def apply(op: Operation) -> OpOutcome:
        result = await asyncio.to_thread(store().apply_op, op)
        if result.event is not None:
            hub.notify()
        return result

    @app.post("/api/v1/ops", response_model=OpResponse)
    async def apply_operation(body: OpRequest) -> OpOutcome:
        return await apply(operation(body))

    @app.post("/api/v1/cards", response_model=OpResponse)
    async def create(body: CreateBody) -> OpOutcome:
        return await apply(operation(body))

    @app.post("/api/v1/cards/{card_ref}/move", response_model=OpResponse)
    async def move(card_ref: str, body: MoveBody) -> OpOutcome:
        return await apply(operation(body, card_ref))

    @app.patch("/api/v1/cards/{card_ref}/content", response_model=OpResponse)
    async def patch(card_ref: str, body: PatchBody) -> OpOutcome:
        return await apply(operation(body, card_ref))

    @app.post("/api/v1/cards/{card_ref}/archive", response_model=OpResponse)
    async def archive(card_ref: str, body: ArchiveBody) -> OpOutcome:
        return await apply(operation(body, card_ref))

    @app.post("/api/v1/cards/{card_ref}/unarchive", response_model=OpResponse)
    async def unarchive(card_ref: str, body: UnarchiveBody) -> OpOutcome:
        return await apply(operation(body, card_ref))

    @app.get("/api/v1/events")
    def events(
        after_seq: Annotated[int, Query(ge=0)] = 0, limit: Annotated[int, Query(ge=1)] = 500
    ) -> list[EventRecord]:
        return store().list_events(after_seq, limit)

    @app.websocket("/api/v1/ws")
    async def stream(ws: WebSocket, after_seq: Annotated[int, Query(ge=0)] = 0) -> None:
        await ws.accept()

        async def send_events(wake: asyncio.Event) -> None:
            sent_seq = after_seq
            while True:
                wake.clear()
                batch = await asyncio.to_thread(store().list_events, sent_seq, 500)
                for event in batch:
                    await ws.send_json(asdict(event))
                    sent_seq = event.seq
                if len(batch) < 500:
                    await wake.wait()

        async def wait_for_disconnect() -> None:
            while (await ws.receive())["type"] != "websocket.disconnect":
                pass

        with hub.subscribe() as wake:
            tasks = (asyncio.create_task(send_events(wake)), asyncio.create_task(wait_for_disconnect()))
            try:
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
            except WebSocketDisconnect:
                pass
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

    @app.get("/api/v1/ui-assets/{asset_path:path}", response_class=FileResponse)
    def ui_asset(asset_path: str) -> FileResponse:
        root = save_path.resolve() / "ui"
        try:
            asset = (root / asset_path).resolve()
            if not asset.is_relative_to(root) or not asset.is_file():
                raise HTTPException(404, "Asset not found")
        except (RuntimeError, ValueError, OSError) as exc:
            raise HTTPException(404, "Asset not found") from exc
        return FileResponse(asset)

    frontend_dist = (Path(__file__).resolve().parent.parent / "frontend" / "dist").resolve()
    if (frontend_dist / "index.html").is_file():

        @app.get("/{full_path:path}", response_class=FileResponse, include_in_schema=False)
        def serve_spa(full_path: str) -> FileResponse:
            if full_path == "api" or full_path.startswith("api/"):
                raise HTTPException(404, "Not found")
            if full_path:
                try:
                    candidate = (frontend_dist / full_path).resolve()
                    if candidate.is_relative_to(frontend_dist) and candidate.is_file():
                        return FileResponse(candidate)
                except (RuntimeError, ValueError, OSError):
                    pass
            return FileResponse(frontend_dist / "index.html")

    return app
