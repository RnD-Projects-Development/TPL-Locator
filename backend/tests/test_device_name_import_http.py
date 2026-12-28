"""HTTP-level tests for device-name import endpoints.

Uses the real FastAPI application and ASGI routes.
Mongo access and authenticated account resolution are isolated.
ASGITransport does not run application startup/lifespan handlers.
"""

from io import BytesIO
import unittest
import re

import httpx
from bson import ObjectId
from openpyxl import Workbook

from app.dependencies import get_current_account, get_mongo_service
from app.main import (
    MAX_IMPORT_REQUEST_BYTES,
    RequestBodyLimitMiddleware,
    create_app,
)
from app.models.admin import AdminInDB
from app.services.device_name_import import MAX_WORKBOOK_BYTES


def make_workbook(rows):
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(("Name", "Country", "TPL Card Number"))

    for row in rows:
        sheet.append(row)

    stream = BytesIO()
    workbook.save(stream)
    return stream.getvalue()


def make_admin():
    return AdminInDB(
        _id=ObjectId(),
        email="http-test-admin@example.com",
        password="test-only",
        uid="http-test-admin",
    )


class FakeCursor:
    def __init__(self, documents):
        self.documents = documents

    async def to_list(self, length=None):
        if length is None:
            return list(self.documents)
        return list(self.documents[:length])

    def __aiter__(self):
        async def iterate():
            for document in self.documents:
                yield document
        return iterate()


class FakeDevicesCollection:
    def __init__(self, documents):
        self.documents = list(documents)
        self.find_calls = []
        self.aggregate_calls = []

    def find(self, query, projection=None):
        self.find_calls.append(query)

        if "sn" in query and isinstance(query["sn"], dict) and "$in" in query["sn"]:
            requested = set(query["sn"]["$in"])
            return FakeCursor([
                doc for doc in self.documents
                if doc.get("sn") in requested
            ])

        if "$or" not in query:
            raise AssertionError(f"Unexpected fake find query: {query!r}")

        def matches_clause(document, clause):
            for condition in clause.get("$and", []):
                for field, expected in condition.items():
                    actual = document.get(field)

                    if isinstance(expected, dict) and "$regex" in expected:
                        flags = re.IGNORECASE if expected.get("$options") == "i" else 0
                        if not re.fullmatch(expected["$regex"], str(actual or ""), flags):
                            return False
                    elif isinstance(expected, dict) and "$ne" in expected:
                        if actual == expected["$ne"]:
                            return False
                    elif actual != expected:
                        return False
            return True

        return FakeCursor([
            document for document in self.documents
            if any(matches_clause(document, clause) for clause in query["$or"])
        ])
    def aggregate(self, pipeline):
        self.aggregate_calls.append(pipeline)
        requested = set(pipeline[0]["$match"]["sn"]["$in"])
        grouped = {}

        for document in self.documents:
            serial = document.get("sn")
            if serial not in requested:
                continue

            entry = grouped.setdefault(
                serial,
                {
                    "_id": serial,
                    "count": 0,
                    "device": {
                        "admin_id": document.get("admin_id"),
                        "superuser_id": document.get("superuser_id"),
                        "user_id": document.get("user_id"),
                        "name": document.get("name"),
                    },
                },
            )
            entry["count"] += 1

        return FakeCursor(list(grouped.values()))

    async def update_one(self, query, update):
        matched = [
            document
            for document in self.documents
            if all(document.get(key) == value for key, value in query.items())
        ]

        if not matched:
            return type(
                "UpdateResult",
                (),
                {"matched_count": 0, "modified_count": 0},
            )()

        document = matched[0]
        changes = update.get("$set", {})
        modified = any(document.get(key) != value for key, value in changes.items())

        document.update(changes)

        return type(
            "UpdateResult",
            (),
            {
                "matched_count": 1,
                "modified_count": 1 if modified else 0,
            },
        )()


class FakeMongo:
    def __init__(self, documents=None):
        self.devices = FakeDevicesCollection(documents or [])

    async def is_device_name_taken(self, admin_id, name, exclude_sn=None):
        clean_name = (name or "").strip()
        if not clean_name:
            return False

        for document in self.devices.documents:
            if str(document.get("admin_id") or "") != str(admin_id):
                continue
            if exclude_sn and document.get("sn") == exclude_sn:
                continue
            if str(document.get("name") or "").strip().casefold() == clean_name.casefold():
                return True

        return False


class TestDeviceNameImportHTTP(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self):
        self.admin = make_admin()

        self.mongo = FakeMongo([
            {
                "sn": "HTTP_SERIAL",
                "name": "Old name",
                "admin_id": self.admin.id,
            }
        ])

        self.app = create_app()

        # Every request gets a fake Mongo service.
        self.app.dependency_overrides[get_mongo_service] = (
            lambda: self.mongo
        )

        # Do not override get_current_account by default.
        # Unauthenticated tests exercise the real JWT dependency.

        self.transport = httpx.ASGITransport(app=self.app)
        self.client = httpx.AsyncClient(
            transport=self.transport,
            base_url="http://testserver",
        )

    async def asyncTearDown(self):
        await self.client.aclose()
        self.app.dependency_overrides.clear()

    def authenticate_as_admin(self):
        async def override_current_account():
            return self.admin

        self.app.dependency_overrides[get_current_account] = (
            override_current_account
        )

    async def post_workbook(self, endpoint, payload):
        return await self.client.post(
            endpoint,
            files={
                "file": (
                    "device_names.xlsx",
                    payload,
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            },
        )

    async def test_preview_requires_authentication(self):
        payload = make_workbook([
            ("New name", "Pakistan", "HTTP_SERIAL-101"),
        ])

        response = await self.post_workbook(
            "/api/devices/import-names/preview",
            payload,
        )

        self.assertEqual(response.status_code, 401)
        self.assertIn("detail", response.json())

    async def test_confirmation_requires_authentication(self):
        payload = make_workbook([
            ("New name", "Pakistan", "HTTP_SERIAL-101"),
        ])

        response = await self.post_workbook(
            "/api/devices/import-names/confirm",
            payload,
        )

        self.assertEqual(response.status_code, 401)
        self.assertIn("detail", response.json())

    async def test_authenticated_preview_returns_real_route_result(self):
        self.authenticate_as_admin()

        payload = make_workbook([
            ("New display name", "Pakistan", "HTTP_SERIAL-101"),
        ])

        response = await self.post_workbook(
            "/api/devices/import-names/preview",
            payload,
        )

        self.assertEqual(response.status_code, 200)

        result = response.json()
        self.assertEqual(result["ready"], 1)
        self.assertEqual(result["total_rows"], 1)
        self.assertEqual(result["rows"][0]["status"], "ready")
        self.assertEqual(
            result["rows"][0]["current_name"],
            "Old name",
        )

        # Preview must not invoke the update helper.
        self.assertEqual(len(self.mongo.devices.aggregate_calls), 1)

    async def test_authenticated_confirmation_updates_only_name(self):
        self.authenticate_as_admin()

        payload = make_workbook([
            ("Updated HTTP name", "Pakistan", "HTTP_SERIAL-101"),
        ])

        response = await self.post_workbook(
            "/api/devices/import-names/confirm",
            payload,
        )

        self.assertEqual(response.status_code, 200)

        result = response.json()
        self.assertEqual(result["updated"], 1)
        self.assertEqual(result["failed"], 0)
        self.assertEqual(result["rows"][0]["status"], "updated")

        # The real atomic helper must update only the display name.
        device = self.mongo.devices.documents[0]
        self.assertEqual(device["name"], "Updated HTTP name")
        self.assertEqual(device["sn"], "HTTP_SERIAL")
        self.assertEqual(device["admin_id"], self.admin.id)
        self.assertEqual(
            set(device.keys()),
            {"sn", "name", "admin_id"},
        )

    async def test_invalid_workbook_returns_400(self):
        self.authenticate_as_admin()

        response = await self.post_workbook(
            "/api/devices/import-names/preview",
            b"this is not a valid xlsx workbook",
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("detail", response.json())

    async def test_empty_upload_returns_400(self):
        self.authenticate_as_admin()

        response = await self.post_workbook(
            "/api/devices/import-names/preview",
            b"",
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("empty", response.json()["detail"].lower())

    async def test_oversized_upload_returns_413(self):
        self.authenticate_as_admin()

        payload = b"x" * (MAX_WORKBOOK_BYTES + 1)

        response = await self.post_workbook(
            "/api/devices/import-names/preview",
            payload,
        )

        self.assertEqual(response.status_code, 413)
        self.assertIn("10 MiB", response.json()["detail"])


    async def _invoke_raw_asgi_request(
        self,
        endpoint,
        headers,
        body_chunks=None,
    ):
        sent = []
        chunks = list(body_chunks or [])
        index = 0

        path = endpoint.encode("ascii")

        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": endpoint,
            "raw_path": path,
            "query_string": b"",
            "root_path": "",
            "headers": headers,
            "client": ("127.0.0.1", 12345),
            "server": ("testserver", 80),
            "state": {},
        }

        async def receive():
            nonlocal index

            if index < len(chunks):
                chunk = chunks[index]
                index += 1
                return {
                    "type": "http.request",
                    "body": chunk,
                    "more_body": index < len(chunks),
                }

            return {"type": "http.disconnect"}

        async def send(message):
            sent.append(message)

        await self.app(scope, receive, send)
        return sent

    async def test_real_app_rejects_oversized_content_length_with_413(self):
        endpoint = "/api/devices/import-names/preview"

        async def receive_must_not_be_called():
            raise AssertionError(
                "The middleware must reject oversized Content-Length "
                "before reading the request body."
            )

        sent = []

        path = endpoint.encode("ascii")
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": endpoint,
            "raw_path": path,
            "query_string": b"",
            "root_path": "",
            "headers": [
                (b"content-length", str(MAX_IMPORT_REQUEST_BYTES + 1).encode("ascii")),
                (b"content-type", b"multipart/form-data; boundary=test-boundary"),
            ],
            "client": ("127.0.0.1", 12345),
            "server": ("testserver", 80),
            "state": {},
        }

        async def send(message):
            sent.append(message)

        await self.app(scope, receive_must_not_be_called, send)

        self.assertTrue(sent)
        self.assertEqual(sent[0]["status"], 413)

    async def test_real_app_rejects_oversized_multipart_stream_without_content_length(self):
        endpoint = "/api/devices/import-names/preview"
        boundary = b"device-import-test-boundary"

        prefix = (
            b"--" + boundary + b"\r\n"
            b'Content-Disposition: form-data; name="file"; filename="large.xlsx"\r\n'
            b"Content-Type: application/vnd.openxmlformats-officedocument.spreadsheetml.sheet\r\n"
            b"\r\n"
        )
        suffix = b"\r\n--" + boundary + b"--\r\n"

        # The body is deliberately larger than the middleware limit.
        # Its multipart envelope is valid; the middleware must reject
        # it before FastAPI attempts to parse the uploaded file.
        body = (
            prefix
            + (b"x" * (MAX_IMPORT_REQUEST_BYTES + 1))
            + suffix
        )

        chunk_size = 256 * 1024
        chunks = [
            body[offset:offset + chunk_size]
            for offset in range(0, len(body), chunk_size)
        ]

        sent = await self._invoke_raw_asgi_request(
            endpoint,
            [
                (
                    b"content-type",
                    b"multipart/form-data; boundary=" + boundary,
                ),
            ],
            chunks,
        )

        self.assertTrue(sent)
        self.assertEqual(
            sent[0]["status"],
            413,
            "Oversized streamed multipart upload must return HTTP 413.",
        )
        self.assertEqual(
            len([message for message in sent if message["type"] == "http.response.start"]),
            1,
            "The middleware must emit exactly one response.",
        )




class TestRequestBodyMessageLimit(unittest.TestCase):
    def test_rejects_excessive_empty_asgi_request_messages(self):
        import asyncio
        from app.main import (
            MAX_IMPORT_REQUEST_MESSAGES,
            RequestBodyLimitMiddleware,
        )

        async def run_test():
            app_called = False
            sent_messages = []
            receive_count = 0

            async def downstream_app(scope, receive, send):
                nonlocal app_called
                app_called = True

            async def receive():
                nonlocal receive_count
                receive_count += 1
                return {
                    "type": "http.request",
                    "body": b"",
                    "more_body": True,
                }

            async def send(message):
                sent_messages.append(message)

            middleware = RequestBodyLimitMiddleware(
                downstream_app,
                max_body_bytes=11 * 1024 * 1024,
                protected_paths={
                    "/api/devices/import-names/preview",
                    "/api/devices/import-names/confirm",
                },
            )

            scope = {
                "type": "http",
                "method": "POST",
                "path": "/api/devices/import-names/preview",
                "headers": [],
            }

            await middleware(scope, receive, send)

            assert receive_count == MAX_IMPORT_REQUEST_MESSAGES + 1
            assert app_called is False
            assert len(sent_messages) == 2
            assert sent_messages[0]["type"] == "http.response.start"
            assert sent_messages[0]["status"] == 413
            assert sent_messages[1]["type"] == "http.response.body"
            assert sent_messages[1]["more_body"] is False

        asyncio.run(run_test())


if __name__ == "__main__":
    unittest.main()

class TestRequestBodyLimitMiddleware(unittest.IsolatedAsyncioTestCase):

    async def test_rejects_oversized_content_length_before_app(self):
        called = False
        sent = []

        async def downstream(scope, receive, send):
            nonlocal called
            called = True

        async def receive():
            raise AssertionError("Body must not be read after early rejection.")

        async def send(message):
            sent.append(message)

        middleware = RequestBodyLimitMiddleware(
            downstream,
            max_body_bytes=8,
            protected_paths={"/protected"},
        )

        await middleware(
            {
                "type": "http",
                "method": "POST",
                "path": "/protected",
                "headers": [(b"content-length", b"9")],
            },
            receive,
            send,
        )

        self.assertFalse(called)
        self.assertEqual(sent[0]["status"], 413)

    async def test_rejects_oversized_stream_without_content_length(self):
        sent = []
        chunks = [
            {
                "type": "http.request",
                "body": b"12345",
                "more_body": True,
            },
            {
                "type": "http.request",
                "body": b"67890",
                "more_body": True,
            },
        ]
        index = 0

        async def receive():
            nonlocal index
            message = chunks[index]
            index += 1
            return message

        async def send(message):
            sent.append(message)

        async def downstream(scope, inner_receive, inner_send):
            while True:
                message = await inner_receive()
                if not message.get("more_body", False):
                    break

        middleware = RequestBodyLimitMiddleware(
            downstream,
            max_body_bytes=8,
            protected_paths={"/protected"},
        )

        await middleware(
            {
                "type": "http",
                "method": "POST",
                "path": "/protected",
                "headers": [],
            },
            receive,
            send,
        )

        self.assertEqual(sent[0]["status"], 413)

    async def test_does_not_limit_unprotected_paths(self):
        sent = []
        received = []

        async def receive():
            return {
                "type": "http.request",
                "body": b"123456789",
                "more_body": False,
            }

        async def send(message):
            sent.append(message)

        async def downstream(scope, inner_receive, inner_send):
            message = await inner_receive()
            received.append(message["body"])
            await inner_send({
                "type": "http.response.start",
                "status": 200,
                "headers": [],
            })
            await inner_send({
                "type": "http.response.body",
                "body": b"ok",
                "more_body": False,
            })

        middleware = RequestBodyLimitMiddleware(
            downstream,
            max_body_bytes=8,
            protected_paths={"/protected"},
        )

        await middleware(
            {
                "type": "http",
                "method": "POST",
                "path": "/unprotected",
                "headers": [],
            },
            receive,
            send,
        )

        self.assertEqual(received, [b"123456789"])
        self.assertEqual(sent[0]["status"], 200)

    async def test_rejects_malformed_and_duplicate_content_length(self):
        invalid_header_sets = [
            [(b"content-length", b"abc")],
            [(b"content-length", b"-1")],
            [(b"content-length", b"")],
            [
                (b"content-length", b"1"),
                (b"content-length", b"1"),
            ],
            [
                (b"content-length", b"1"),
                (b"transfer-encoding", b"chunked"),
            ],
        ]

        async def downstream(scope, receive, send):
            raise AssertionError("Invalid headers must be rejected.")

        for headers in invalid_header_sets:
            sent = []

            async def receive():
                raise AssertionError("Invalid headers must not read body.")

            async def send(message):
                sent.append(message)

            middleware = RequestBodyLimitMiddleware(
                downstream,
                max_body_bytes=8,
                protected_paths={"/protected"},
            )

            await middleware(
                {
                    "type": "http",
                    "method": "POST",
                    "path": "/protected",
                    "headers": headers,
                },
                receive,
                send,
            )

            self.assertEqual(sent[0]["status"], 400)

    async def test_body_read_timeout_releases_slot(self):
        import asyncio

        downstream_calls = 0

        async def downstream(scope, receive, send):
            nonlocal downstream_calls
            downstream_calls += 1

            message = await receive()
            self.assertEqual(message["body"], b"x")

            await send({
                "type": "http.response.start",
                "status": 200,
                "headers": [],
            })
            await send({
                "type": "http.response.body",
                "body": b"ok",
                "more_body": False,
            })

        middleware = RequestBodyLimitMiddleware(
            downstream,
            max_body_bytes=1024,
            protected_paths={"/protected"},
            max_concurrent_requests=1,
            body_read_timeout_seconds=0.02,
        )

        scope = {
            "type": "http",
            "method": "POST",
            "path": "/protected",
            "headers": [],
        }

        async def slow_receive():
            await asyncio.Event().wait()

        timeout_sent = []

        async def timeout_send(message):
            timeout_sent.append(message)

        await middleware(scope, slow_receive, timeout_send)

        self.assertEqual(timeout_sent[0]["status"], 408)
        self.assertEqual(middleware._active_requests, 0)
        self.assertEqual(downstream_calls, 0)

        async def valid_receive():
            return {
                "type": "http.request",
                "body": b"x",
                "more_body": False,
            }

        valid_sent = []

        async def valid_send(message):
            valid_sent.append(message)

        await middleware(scope, valid_receive, valid_send)

        self.assertEqual(downstream_calls, 1)
        self.assertEqual(valid_sent[0]["status"], 200)
        self.assertEqual(middleware._active_requests, 0)

    async def test_body_read_timeout_is_total_not_per_chunk(self):
        import asyncio

        downstream_called = False
        receive_calls = 0

        async def downstream(scope, receive, send):
            nonlocal downstream_called
            downstream_called = True

        async def slow_chunks():
            nonlocal receive_calls
            receive_calls += 1
            await asyncio.sleep(0.012)

            return {
                "type": "http.request",
                "body": b"x",
                "more_body": True,
            }

        sent = []

        async def send(message):
            sent.append(message)

        middleware = RequestBodyLimitMiddleware(
            downstream,
            max_body_bytes=1024,
            protected_paths={"/protected"},
            body_read_timeout_seconds=0.03,
        )

        await middleware(
            {
                "type": "http",
                "method": "POST",
                "path": "/protected",
                "headers": [],
            },
            slow_chunks,
            send,
        )

        self.assertFalse(downstream_called)
        self.assertEqual(sent[0]["status"], 408)
        self.assertGreaterEqual(receive_calls, 2)
        self.assertEqual(middleware._active_requests, 0)


class TestRequestBodyConcurrencyHardening(unittest.IsolatedAsyncioTestCase):

    async def test_concurrent_upload_is_rejected_and_slot_is_released(self):
        import asyncio
        from app.main import RequestBodyLimitMiddleware

        entered = asyncio.Event()
        release = asyncio.Event()
        downstream_calls = 0

        async def downstream(scope, receive, send):
            nonlocal downstream_calls
            downstream_calls += 1

            if downstream_calls == 1:
                entered.set()
                await release.wait()

            message = await receive()
            self.assertEqual(message["body"], b"x")

            await send({
                "type": "http.response.start",
                "status": 200,
                "headers": [],
            })
            await send({
                "type": "http.response.body",
                "body": b"ok",
                "more_body": False,
            })

        middleware = RequestBodyLimitMiddleware(
            downstream,
            max_body_bytes=1024,
            protected_paths={"/protected"},
            max_concurrent_requests=1,
        )

        scope = {
            "type": "http",
            "method": "POST",
            "path": "/protected",
            "headers": [],
        }

        async def receive():
            return {
                "type": "http.request",
                "body": b"x",
                "more_body": False,
            }

        first_sent = []

        async def first_send(message):
            first_sent.append(message)

        first_task = asyncio.create_task(
            middleware(scope, receive, first_send)
        )

        await asyncio.wait_for(entered.wait(), timeout=2)

        second_sent = []

        async def second_receive():
            raise AssertionError("Rejected request body must not be read.")

        async def second_send(message):
            second_sent.append(message)

        await middleware(scope, second_receive, second_send)

        self.assertEqual(second_sent[0]["status"], 429)
        self.assertEqual(downstream_calls, 1)

        release.set()
        await asyncio.wait_for(first_task, timeout=2)

        third_sent = []

        async def third_send(message):
            third_sent.append(message)

        await middleware(scope, receive, third_send)

        self.assertEqual(downstream_calls, 2)
        self.assertEqual(third_sent[0]["status"], 200)
        self.assertEqual(middleware._active_requests, 0)

    async def test_disconnect_does_not_invoke_downstream(self):
        from app.main import RequestBodyLimitMiddleware

        downstream_called = False
        sent = []

        async def downstream(scope, receive, send):
            nonlocal downstream_called
            downstream_called = True

            await send({
                "type": "http.response.start",
                "status": 200,
                "headers": [],
            })
            await send({
                "type": "http.response.body",
                "body": b"ok",
                "more_body": False,
            })

        async def disconnect_receive():
            return {"type": "http.disconnect"}

        async def send(message):
            sent.append(message)

        middleware = RequestBodyLimitMiddleware(
            downstream,
            max_body_bytes=1024,
            protected_paths={"/protected"},
            max_concurrent_requests=1,
        )

        scope = {
            "type": "http",
            "method": "POST",
            "path": "/protected",
            "headers": [],
        }

        await middleware(scope, disconnect_receive, send)

        self.assertFalse(downstream_called)
        self.assertEqual(sent, [])
        self.assertEqual(middleware._active_requests, 0)

        async def valid_receive():
            return {
                "type": "http.request",
                "body": b"x",
                "more_body": False,
            }

        await middleware(scope, valid_receive, send)

        self.assertTrue(downstream_called)
        self.assertEqual(sent[0]["status"], 200)
        self.assertEqual(middleware._active_requests, 0)

    async def test_exception_releases_concurrency_slot(self):
        from app.main import RequestBodyLimitMiddleware

        async def failing_downstream(scope, receive, send):
            raise RuntimeError("simulated downstream failure")

        middleware = RequestBodyLimitMiddleware(
            failing_downstream,
            max_body_bytes=1024,
            protected_paths={"/protected"},
            max_concurrent_requests=1,
        )

        scope = {
            "type": "http",
            "method": "POST",
            "path": "/protected",
            "headers": [],
        }

        async def receive():
            return {
                "type": "http.request",
                "body": b"x",
                "more_body": False,
            }

        async def send(message):
            pass

        with self.assertRaisesRegex(RuntimeError, "simulated downstream"):
            await middleware(scope, receive, send)

        self.assertEqual(middleware._active_requests, 0)

