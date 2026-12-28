import asyncio
import logging
import os
import threading

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.routers.auth import router as auth_router
from app.routers.forgot_password import router as forgot_password_router
from app.routers.devices import router as devices_router
from app.routers.location import router as location_router
from app.routers.history import router as history_router
from app.routers.sync import router as sync_router
from app.services.auto_sync import start_auto_sync_tasks
from prometheus_fastapi_instrumentator import Instrumentator
from app.routers.categories import router as categories_router
from app.routers.price import router as price_router
from app.routers.orders import router as orders_router

logger = logging.getLogger(__name__)


# Import endpoints accept a 10 MiB workbook plus bounded multipart overhead.
MAX_IMPORT_REQUEST_BYTES = 11 * 1024 * 1024
MAX_IMPORT_REQUEST_MESSAGES = 4096
MAX_IMPORT_CONCURRENT_REQUESTS = 2
MAX_IMPORT_BODY_READ_TIMEOUT_SECONDS = 15.0
DEVICE_NAME_IMPORT_PATHS = frozenset({
    "/api/devices/import-names/preview",
    "/api/devices/import-names/confirm",
})


class RequestBodyLimitMiddleware:
    """Bound request-body buffering for device-name import endpoints."""

    def __init__(
        self,
        app,
        max_body_bytes,
        protected_paths,
        max_concurrent_requests=MAX_IMPORT_CONCURRENT_REQUESTS,
        body_read_timeout_seconds=MAX_IMPORT_BODY_READ_TIMEOUT_SECONDS,
    ):
        self.app = app
        self.max_body_bytes = int(max_body_bytes)
        self.protected_paths = frozenset(protected_paths)
        self.max_concurrent_requests = int(max_concurrent_requests)
        self.body_read_timeout_seconds = float(body_read_timeout_seconds)

        if self.max_body_bytes <= 0:
            raise ValueError("max_body_bytes must be positive.")

        if self.max_concurrent_requests <= 0:
            raise ValueError("max_concurrent_requests must be positive.")

        if self.body_read_timeout_seconds <= 0:
            raise ValueError("body_read_timeout_seconds must be positive.")

        self._capacity_lock = threading.Lock()
        self._active_requests = 0

    def _try_acquire_slot(self):
        with self._capacity_lock:
            if self._active_requests >= self.max_concurrent_requests:
                return False

            self._active_requests += 1
            return True

    def _release_slot(self):
        with self._capacity_lock:
            if self._active_requests <= 0:
                raise RuntimeError("Request-body capacity counter underflow.")

            self._active_requests -= 1

    async def _reject(
        self,
        send,
        status_code=413,
        detail="Request body exceeds the allowed upload limit.",
    ):
        import json

        body = json.dumps({"detail": detail}).encode("utf-8")

        await send({
            "type": "http.response.start",
            "status": status_code,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("ascii")),
            ],
        })

        await send({
            "type": "http.response.body",
            "body": body,
            "more_body": False,
        })

    async def __call__(self, scope, receive, send):
        if (
            scope.get("type") != "http"
            or scope.get("method") != "POST"
            or scope.get("path") not in self.protected_paths
        ):
            await self.app(scope, receive, send)
            return

        headers = {}
        for key, value in scope.get("headers", []):
            headers.setdefault(key.lower(), []).append(value)

        declared_lengths = headers.get(b"content-length", [])
        transfer_encodings = headers.get(b"transfer-encoding", [])

        # Reject duplicate Content-Length and ambiguous framing.
        if len(declared_lengths) > 1 or (
            declared_lengths and transfer_encodings
        ):
            await self._reject(
                send,
                status_code=400,
                detail="Invalid or ambiguous request body length headers.",
            )
            return

        declared_length = None

        if declared_lengths:
            raw_length = declared_lengths[0]

            if (
                not raw_length
                or not all(48 <= byte <= 57 for byte in raw_length)
            ):
                await self._reject(
                    send,
                    status_code=400,
                    detail="Malformed Content-Length header.",
                )
                return

            declared_length = int(raw_length)

            if declared_length > self.max_body_bytes:
                await self._reject(send)
                return

        if not self._try_acquire_slot():
            await self._reject(
                send,
                status_code=429,
                detail=(
                    "Too many simultaneous device-name import uploads. "
                    "Please retry shortly."
                ),
            )
            return

        try:
            buffered_messages = []
            received_bytes = 0
            received_messages = 0

            loop = asyncio.get_running_loop()
            deadline = loop.time() + self.body_read_timeout_seconds

            while True:
                remaining = deadline - loop.time()

                if remaining <= 0:
                    await self._reject(
                        send,
                        status_code=408,
                        detail="Timed out while receiving the request body.",
                    )
                    return

                try:
                    message = await asyncio.wait_for(
                        receive(),
                        timeout=remaining,
                    )
                except asyncio.TimeoutError:
                    await self._reject(
                        send,
                        status_code=408,
                        detail="Timed out while receiving the request body.",
                    )
                    return

                if message.get("type") == "http.disconnect":
                    return

                received_messages += 1

                if received_messages > MAX_IMPORT_REQUEST_MESSAGES:
                    await self._reject(send)
                    return

                if message.get("type") != "http.request":
                    continue

                chunk = message.get("body", b"")
                received_bytes += len(chunk)

                if received_bytes > self.max_body_bytes:
                    await self._reject(send)
                    return

                buffered_messages.append(message)

                if not message.get("more_body", False):
                    break

            if (
                declared_length is not None
                and received_bytes != declared_length
            ):
                await self._reject(
                    send,
                    status_code=400,
                    detail="Request body length does not match Content-Length.",
                )
                return

            replay_index = 0

            async def replay_receive():
                nonlocal replay_index

                if replay_index < len(buffered_messages):
                    message = buffered_messages[replay_index]
                    replay_index += 1
                    return message

                return await receive()

            # Keep the slot until downstream processing completes.
            await self.app(scope, replay_receive, send)

        finally:
            self._release_slot()

def create_app() -> FastAPI:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    app = FastAPI(title="CityTag Tracking Dashboard API")

    app.add_middleware(
        RequestBodyLimitMiddleware,
        max_body_bytes=MAX_IMPORT_REQUEST_BYTES,
        protected_paths=DEVICE_NAME_IMPORT_PATHS,
    )

    # ── Global exception handler: log traceback, return clean JSON ────────────
    @app.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, exc: Exception):
        logger.exception("Unhandled exception on %s %s: %s", request.method, request.url.path, exc)
        return JSONResponse(
            status_code=500,
            content={"detail": f"Internal server error: {type(exc).__name__}: {exc}"},
        )

    # ── Startup: test MongoDB connection so issues surface immediately ────────
    @app.on_event("startup")
    async def check_mongo_connection():
        from app.dependencies import get_settings
        from app.services.mongodb import MongoService
        settings = get_settings()
        uri = settings["mongo_uri"]
        masked = uri[:30] + "..." if len(uri) > 30 else uri
        logger.info("Testing MongoDB connection to: %s", masked)
        try:
            svc = MongoService(uri)
            await svc.client.admin.command("ping")
            logger.info("MongoDB connection OK")
        except Exception as exc:
            logger.error("MongoDB connection FAILED: %s: %s", type(exc).__name__, exc)

    # CORS for local development – adjust origins as needed
    app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["*"],
    )

    app.include_router(auth_router)
    app.include_router(forgot_password_router)
    app.include_router(devices_router)
    # admin-specific endpoints
    from app.routers.admin_devices import router as admin_devices_router
    from app.routers.admin_users import router as admin_users_router
    app.include_router(admin_devices_router)
    app.include_router(admin_users_router)
    app.include_router(location_router)
    app.include_router(history_router)
    app.include_router(sync_router)
    app.include_router(categories_router)
    app.include_router(price_router, prefix="/api/price")
    app.include_router(price_router, prefix="/api/pricing")
    app.include_router(orders_router)
    Instrumentator().instrument(app).expose(app)

    from app.routers.field_staff import router as field_staff_router
    app.include_router(field_staff_router)

    from app.routers.geofence import router as geofence_router
    app.include_router(geofence_router)

    from app.routers.zones import router as zones_router
    app.include_router(zones_router)


    start_auto_sync_tasks(app)

    

    @app.get("/health")
    async def health_check():
        return {"status": "ok"}

    return app


app = create_app()

