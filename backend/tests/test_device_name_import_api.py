"""Isolated tests for the device-name import API workflow."""

from io import BytesIO
from types import SimpleNamespace
import unittest
import re
from unittest.mock import AsyncMock, patch

from bson import ObjectId
from fastapi import HTTPException, UploadFile
from openpyxl import Workbook

from app.models.admin import AdminInDB, SuperUserInDB
from app.models.user import UserInDB
from app.routers import devices as devices_module


def make_workbook(rows):
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(("Name", "Country", "TPL Card Number"))
    for row in rows:
        sheet.append(row)
    stream = BytesIO()
    workbook.save(stream)
    return stream.getvalue()


def make_upload(payload=b"test-workbook"):
    return UploadFile(filename="device_names.xlsx", file=BytesIO(payload))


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
        self.documents = documents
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


class FakeMongo:
    def __init__(self, documents):
        self.devices = FakeDevicesCollection(documents)
        self.name_check_calls = []

    async def is_device_name_taken(self, admin_id, name, exclude_sn=None):
        self.name_check_calls.append((str(admin_id), name, exclude_sn))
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


def make_admin(account_id=None):
    return AdminInDB(
        _id=account_id or ObjectId(),
        email="admin@example.com",
        password="test-only",
        uid="test-admin",
    )


def make_superuser(account_id=None):
    return SuperUserInDB(
        _id=account_id or ObjectId(),
        email="superuser@example.com",
        password="test-only",
    )


def make_user(account_id=None):
    return UserInDB(
        _id=account_id or ObjectId(),
        email="user@example.com",
        password="test-only",
    )


class TestDeviceNameBatchLookup(unittest.IsolatedAsyncioTestCase):

    async def test_lookup_batches_more_than_fifty_checks(self):
        admin = make_admin()
        checks = [
            (str(admin.id), f"Device {index:03d}", f"SERIAL_{index:03d}")
            for index in range(51)
        ]
        mongo = FakeMongo([])

        result = await devices_module._find_duplicate_device_name_keys(
            checks, mongo
        )

        self.assertEqual(result, set())
        self.assertEqual(len(mongo.devices.find_calls), 2)
        self.assertEqual(len(mongo.name_check_calls), 0)

    async def test_candidate_limit_fails_closed(self):
        admin = make_admin()
        mongo = FakeMongo([
            {
                "sn": f"EXISTING_{index:05d}",
                "name": "Shared candidate",
                "admin_id": admin.id,
            }
            for index in range(5001)
        ])

        with self.assertRaises(HTTPException) as raised:
            await devices_module._find_duplicate_device_name_keys(
                [(str(admin.id), "Shared candidate", "CURRENT_DEVICE")],
                mongo,
            )

        self.assertEqual(raised.exception.status_code, 503)
        self.assertEqual(len(mongo.devices.find_calls), 1)
        self.assertEqual(len(mongo.name_check_calls), 0)

    async def test_non_ascii_proposed_name_uses_original_mongo_check(self):
        admin = make_admin()
        mongo = FakeMongo([
            {
                "sn": "EXISTING",
                "name": "Café",
                "admin_id": admin.id,
            }
        ])

        result = await devices_module._find_duplicate_device_name_keys(
            [(str(admin.id), "Café", "CURRENT")],
            mongo,
        )

        self.assertEqual(result, {(str(admin.id), "Café", "CURRENT")})
        self.assertEqual(mongo.devices.find_calls, [])
        self.assertEqual(len(mongo.name_check_calls), 1)

    async def test_non_ascii_stored_candidate_triggers_original_check(self):
        admin = make_admin()
        mongo = FakeMongo([
            {
                "sn": "EXISTING",
                "name": "K",
                "admin_id": admin.id,
            }
        ])

        result = await devices_module._find_duplicate_device_name_keys(
            [(str(admin.id), "K", "CURRENT")],
            mongo,
        )

        self.assertEqual(result, {(str(admin.id), "K", "CURRENT")})
        self.assertEqual(len(mongo.devices.find_calls), 1)
        self.assertEqual(len(mongo.name_check_calls), 1)

    async def test_ascii_lookup_escapes_regex_and_respects_scope_and_serial(self):
        admin = make_admin()
        another_admin = make_admin()

        mongo = FakeMongo([
            {"sn": "OTHER_DEVICE", "name": "A.B[1]", "admin_id": admin.id},
            {"sn": "REGEX_NEAR_MATCH", "name": "AxB1", "admin_id": admin.id},
            {"sn": "OTHER_ADMIN_DEVICE", "name": "A.B[1]", "admin_id": another_admin.id},
            {"sn": "CURRENT_DEVICE", "name": "A.B[1]", "admin_id": admin.id},
        ])

        result = await devices_module._find_duplicate_device_name_keys(
            [(str(admin.id), "A.B[1]", "CURRENT_DEVICE")],
            mongo,
        )

        self.assertEqual(result, {(str(admin.id), "A.B[1]", "CURRENT_DEVICE")})
        self.assertEqual(len(mongo.devices.find_calls), 1)
        self.assertEqual(len(mongo.name_check_calls), 0)


class TestDeviceNameImportOwnership(unittest.TestCase):

    def test_admin_ownership_uses_admin_id(self):
        admin = make_admin()
        self.assertTrue(devices_module._device_name_import_is_owned(
            admin, {"admin_id": str(admin.id)}
        ))
        self.assertFalse(devices_module._device_name_import_is_owned(
            admin, {"admin_id": str(ObjectId())}
        ))

    def test_superuser_ownership_uses_superuser_id(self):
        account = make_superuser()
        self.assertTrue(devices_module._device_name_import_is_owned(
            account, {"superuser_id": str(account.id)}
        ))
        self.assertFalse(devices_module._device_name_import_is_owned(
            account, {"superuser_id": str(ObjectId())}
        ))

    def test_user_ownership_uses_user_id(self):
        user = make_user()
        self.assertTrue(devices_module._device_name_import_is_owned(
            user, {"user_id": str(user.id)}
        ))
        self.assertFalse(devices_module._device_name_import_is_owned(
            user, {"user_id": str(ObjectId())}
        ))


class TestDeviceNameImportPreparation(unittest.IsolatedAsyncioTestCase):

    async def test_preview_is_read_only(self):
        admin = make_admin()
        mongo = FakeMongo([{
            "sn": "SERIAL",
            "name": "Old name",
            "admin_id": str(admin.id),
            "category": "tracker",
        }])
        payload = make_workbook([
            ("New name", "Pakistan", "SERIAL-101"),
        ])

        with patch.object(
            devices_module,
            "_update_device_for_account",
            new_callable=AsyncMock,
        ) as update:
            result = await devices_module.preview_device_name_import(
                make_upload(payload), admin, mongo
            )

        self.assertEqual(result["ready"], 1)
        self.assertEqual(result["rows"][0]["status"], "ready")
        self.assertEqual(result["rows"][0]["current_name"], "Old name")
        update.assert_not_awaited()

    async def test_missing_and_unowned_devices_are_not_ready(self):
        admin = make_admin()
        mongo = FakeMongo([{
            "sn": "OTHER",
            "name": "Existing",
            "admin_id": str(ObjectId()),
        }])
        payload = make_workbook([
            ("Unowned", "Pakistan", "OTHER-101"),
            ("Missing", "Pakistan", "MISSING-101"),
        ])

        result = await devices_module._prepare_device_name_import(
            payload, admin, mongo
        )
        statuses = {
            row["device_sn"]: row["status"]
            for row in result["rows"]
        }

        self.assertEqual(statuses["OTHER"], "not_owned")
        self.assertEqual(statuses["MISSING"], "not_found")
        self.assertEqual(result["ready"], 0)
        self.assertEqual(result["not_owned"], 1)
        self.assertEqual(result["not_found"], 1)

    async def test_existing_name_is_rejected_case_insensitively(self):
        admin = make_admin()
        mongo = FakeMongo([
            {
                "sn": "SERIAL_A",
                "name": "Company Van",
                "admin_id": admin.id,
            },
            {
                "sn": "SERIAL_B",
                "name": "Old name",
                "admin_id": admin.id,
            },
        ])
        payload = make_workbook([
            ("  company van  ", "Pakistan", "SERIAL_B-101"),
        ])

        result = await devices_module._prepare_device_name_import(
            payload, admin, mongo
        )

        self.assertEqual(result["ready"], 0)
        self.assertEqual(result["duplicate_name"], 1)
        self.assertEqual(result["rows"][0]["status"], "duplicate_name")

    async def test_same_proposed_name_in_workbook_is_rejected(self):
        admin = make_admin()
        mongo = FakeMongo([
            {
                "sn": "SERIAL_A",
                "name": "Old A",
                "admin_id": admin.id,
            },
            {
                "sn": "SERIAL_B",
                "name": "Old B",
                "admin_id": admin.id,
            },
        ])
        payload = make_workbook([
            ("Shared Name", "Pakistan", "SERIAL_A-101"),
            (" shared name ", "Pakistan", "SERIAL_B-102"),
        ])

        result = await devices_module._prepare_device_name_import(
            payload, admin, mongo
        )

        self.assertEqual(result["ready"], 0)
        self.assertEqual(result["duplicate_name"], 2)
        self.assertTrue(
            all(row["status"] == "duplicate_name" for row in result["rows"])
        )

    async def test_aggregation_pipeline_groups_by_exact_serial(self):
        admin = make_admin()
        mongo = FakeMongo([
            {
                "sn": "SERIAL_A",
                "name": "Old",
                "admin_id": admin.id,
            },
        ])
        payload = make_workbook([
            ("New", "Pakistan", "SERIAL_A-101"),
        ])

        await devices_module._prepare_device_name_import(
            payload, admin, mongo
        )

        self.assertEqual(len(mongo.devices.aggregate_calls), 1)
        pipeline = mongo.devices.aggregate_calls[0]
        self.assertEqual(
            pipeline[0],
            {"$match": {"sn": {"$in": ["SERIAL_A"]}}},
        )
        self.assertEqual(pipeline[1]["$group"]["_id"], "$sn")
        self.assertEqual(pipeline[1]["$group"]["count"], {"$sum": 1})

    async def test_duplicate_database_serial_is_ambiguous(self):
        admin = make_admin()
        mongo = FakeMongo([
            {
                "sn": "DUPLICATE",
                "name": "First",
                "admin_id": str(admin.id),
            },
            {
                "sn": "DUPLICATE",
                "name": "Second",
                "admin_id": str(admin.id),
            },
        ])
        payload = make_workbook([
            ("Proposed name", "Pakistan", "DUPLICATE-101"),
        ])

        result = await devices_module._prepare_device_name_import(
            payload, admin, mongo
        )

        self.assertEqual(result["ambiguous"], 1)
        self.assertEqual(result["ready"], 0)
        self.assertEqual(result["rows"][0]["status"], "ambiguous")
        self.assertNotIn("current_name", result["rows"][0])


class TestDeviceNameImportConfirmation(unittest.IsolatedAsyncioTestCase):

    async def test_confirmation_passes_only_name_and_continues_after_failure(self):
        admin = make_admin()
        prepared = {
            "total_rows": 2,
            "ready": 2,
            "invalid": 0,
            "duplicate": 0,
            "ambiguous": 0,
            "not_found": 0,
            "not_owned": 0,
            "rows": [
                {
                    "row_number": 2,
                    "device_sn": "SERIAL_A",
                    "card_number": "SERIAL_A-101",
                    "name": "New A",
                    "status": "ready",
                    "reason": None,
                },
                {
                    "row_number": 3,
                    "device_sn": "SERIAL_B",
                    "card_number": "SERIAL_B-101",
                    "name": "New B",
                    "status": "ready",
                    "reason": None,
                },
            ],
        }

        async def fake_update(account, serial, name, mongo):
            if serial == "SERIAL_B":
                raise HTTPException(
                    status_code=409,
                    detail="Simulated isolated test failure",
                )

        with (
            patch.object(
                devices_module,
                "_prepare_device_name_import",
                new_callable=AsyncMock,
                return_value=prepared,
            ),
            patch.object(
                devices_module,
                "_apply_device_name_import_update",
                new_callable=AsyncMock,
                side_effect=fake_update,
            ) as update,
        ):
            result = await devices_module.confirm_device_name_import(
                make_upload(), admin, object()
            )

        self.assertEqual(result["updated"], 1)
        self.assertEqual(result["failed"], 1)
        self.assertEqual(result["rows"][0]["status"], "updated")
        self.assertEqual(result["rows"][1]["status"], "failed")
        self.assertEqual(update.await_count, 2)

        self.assertEqual(
            [call.args[2] for call in update.await_args_list],
            ["New A", "New B"],
        )
        self.assertTrue(
            all(call.args[0] is admin for call in update.await_args_list)
        )


class TestAtomicDeviceNameImportUpdate(unittest.IsolatedAsyncioTestCase):

    async def test_atomic_update_checks_owner_and_changes_only_name(self):
        cases = (
            (make_admin(), "admin_id"),
            (make_superuser(), "superuser_id"),
            (make_user(), "user_id"),
        )

        for account, owner_field in cases:
            with self.subTest(account_type=type(account).__name__):
                update_one = AsyncMock(
                    return_value=SimpleNamespace(matched_count=1, modified_count=1)
                )
                mongo = SimpleNamespace(
                    devices=SimpleNamespace(update_one=update_one)
                )

                result = await devices_module._apply_device_name_import_update(
                    account, "SERIAL-123", "  New name  ", mongo
                )

                self.assertTrue(result)
                update_one.assert_awaited_once_with(
                    {
                        "sn": "SERIAL-123",
                        owner_field: ObjectId(str(account.id)),
                    },
                    {"$set": {"name": "New name"}},
                )

    async def test_unchanged_name_is_still_success_when_record_matches(self):
        account = make_admin()
        update_one = AsyncMock(
            return_value=SimpleNamespace(matched_count=1, modified_count=0)
        )
        mongo = SimpleNamespace(
            devices=SimpleNamespace(update_one=update_one)
        )

        result = await devices_module._apply_device_name_import_update(
            account, "SERIAL-123", "Existing name", mongo
        )

        self.assertTrue(result)

    async def test_ownership_mismatch_is_rejected(self):
        account = make_admin()
        update_one = AsyncMock(
            return_value=SimpleNamespace(matched_count=0, modified_count=0)
        )
        mongo = SimpleNamespace(
            devices=SimpleNamespace(update_one=update_one)
        )

        with self.assertRaises(HTTPException) as raised:
            await devices_module._apply_device_name_import_update(
                account, "SERIAL-123", "New name", mongo
            )

        self.assertEqual(raised.exception.status_code, 409)


if __name__ == "__main__":
    unittest.main()