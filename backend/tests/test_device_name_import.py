"""Tests for the read-only device-name workbook parser."""

from io import BytesIO
import unittest

from openpyxl import Workbook

from app.services.device_name_import import (
    ImportWorkbookError,
    parse_device_name_workbook,
)


def make_workbook(rows, headers=("Name", "Country", "TPL Card Number")):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "List"
    sheet.append(headers)
    for row in rows:
        sheet.append(row)
    stream = BytesIO()
    workbook.save(stream)
    return stream.getvalue()


class TestDeviceNameImportParser(unittest.TestCase):
    def test_parses_full_card_and_derives_base_serial(self):
        payload = make_workbook([
            ("Warehouse Tracker", "Pakistan", "2UXqG9lfQ-101"),
        ])
        result = parse_device_name_workbook(payload)

        self.assertEqual(result["total_rows"], 1)
        self.assertEqual(result["ready"], 1)
        self.assertEqual(result["rows"][0]["device_sn"], "2UXqG9lfQ")
        self.assertEqual(result["rows"][0]["card_number"], "2UXqG9lfQ-101")

    def test_variable_row_count_is_supported(self):
        payload = make_workbook([
            (f"Device {i}", "Pakistan", f"SERIAL{i}-1")
            for i in range(1, 151)
        ])
        result = parse_device_name_workbook(payload)
        self.assertEqual(result["total_rows"], 150)
        self.assertEqual(result["ready"], 150)

    def test_missing_card_number_is_invalid(self):
        result = parse_device_name_workbook(
            make_workbook([("Device A", "Pakistan", None)])
        )
        self.assertEqual(result["invalid"], 1)
        self.assertEqual(result["rows"][0]["status"], "invalid")

    def test_missing_name_is_invalid(self):
        result = parse_device_name_workbook(
            make_workbook([(None, "Pakistan", "SERIAL-1")])
        )
        self.assertEqual(result["invalid"], 1)

    def test_duplicate_full_card_numbers_are_flagged(self):
        result = parse_device_name_workbook(make_workbook([
            ("Device A", "Pakistan", "SERIAL-1"),
            ("Device B", "Pakistan", "SERIAL-1"),
        ]))
        self.assertEqual(result["duplicate"], 2)
        self.assertEqual(
            {row["status"] for row in result["rows"]},
            {"duplicate"},
        )

    def test_different_cards_resolving_to_same_serial_are_ambiguous(self):
        result = parse_device_name_workbook(make_workbook([
            ("Device A", "Pakistan", "SERIAL-1"),
            ("Device B", "Pakistan", "SERIAL-2"),
        ]))
        self.assertEqual(result["ambiguous"], 2)

    def test_short_suffix_is_not_used_as_serial(self):
        result = parse_device_name_workbook(
            make_workbook([("Device A", "Pakistan", "lfQ")])
        )
        self.assertEqual(result["invalid"], 1)
        self.assertIsNone(result["rows"][0]["device_sn"])

    def test_blank_rows_are_ignored(self):
        result = parse_device_name_workbook(make_workbook([
            ("Device A", "Pakistan", "SERIAL-1"),
            (None, None, None),
        ]))
        self.assertEqual(result["total_rows"], 1)

    def test_required_headers_must_exist(self):
        payload = make_workbook(
            [("Device A", "Pakistan", "SERIAL-1")],
            headers=("Device Name", "Country", "Card"),
        )
        with self.assertRaises(ImportWorkbookError):
            parse_device_name_workbook(payload)

    def test_empty_payload_is_rejected(self):
        with self.assertRaises(ImportWorkbookError):
            parse_device_name_workbook(b"")

    def test_invalid_xlsx_is_rejected(self):
        with self.assertRaises(ImportWorkbookError):
            parse_device_name_workbook(b"not an xlsx file")


    def test_worksheet_with_excessive_physical_rows_is_rejected(self):
        workbook = Workbook()
        sheet = workbook.active
        sheet.append(("Name", "TPL Card Number"))
        sheet.cell(row=20002, column=1, value=None)
        stream = BytesIO()
        workbook.save(stream)

        with self.assertRaises(ImportWorkbookError):
            parse_device_name_workbook(stream.getvalue())

    def test_worksheet_with_excessive_columns_is_rejected(self):
        workbook = Workbook()
        sheet = workbook.active
        sheet.append(("Name", "TPL Card Number"))
        sheet.cell(row=1, column=129, value="Extra")
        stream = BytesIO()
        workbook.save(stream)

        with self.assertRaises(ImportWorkbookError):
            parse_device_name_workbook(stream.getvalue())

    def test_xlsx_archive_with_too_many_entries_is_rejected(self):
        import zipfile

        stream = BytesIO()
        with zipfile.ZipFile(stream, "w") as archive:
            archive.writestr("[Content_Types].xml", "<Types/>")
            archive.writestr("xl/workbook.xml", "<workbook/>")
            for index in range(1000):
                archive.writestr(f"extra/{index}.txt", "x")

        with self.assertRaises(ImportWorkbookError):
            parse_device_name_workbook(stream.getvalue())


if __name__ == "__main__":
    unittest.main()
