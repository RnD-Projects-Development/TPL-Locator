"""Read-only parser and validator for device display-name Excel imports."""

from collections import Counter
from io import BytesIO
import re
import zipfile

from openpyxl import load_workbook


MAX_WORKBOOK_BYTES = 10 * 1024 * 1024
MAX_DATA_ROWS = 2000
MAX_WORKSHEET_COLUMNS = 128
MAX_ARCHIVE_MEMBERS = 1000
MAX_ARCHIVE_UNCOMPRESSED_BYTES = 100 * 1024 * 1024
CARD_NUMBER_PATTERN = re.compile(r"^(.+)-([0-9]+)$")


class ImportWorkbookError(ValueError):
    """Raised when an uploaded workbook cannot be safely interpreted."""


def _cell_text(value):
    if value is None:
        return ""
    return str(value).strip()


def _normalise_header(value):
    return " ".join(_cell_text(value).casefold().split())


def _validate_xlsx_archive(content):
    """Reject malformed or excessively large XLSX ZIP containers."""
    try:
        with zipfile.ZipFile(BytesIO(content), "r") as archive:
            members = archive.infolist()

            if len(members) > MAX_ARCHIVE_MEMBERS:
                raise ImportWorkbookError(
                    "Workbook contains too many internal archive entries."
                )

            total_uncompressed = sum(item.file_size for item in members)
            if total_uncompressed > MAX_ARCHIVE_UNCOMPRESSED_BYTES:
                raise ImportWorkbookError(
                    "Workbook expands beyond the permitted 100 MiB limit."
                )

            names = {item.filename for item in members}
            if (
                "[Content_Types].xml" not in names
                or "xl/workbook.xml" not in names
            ):
                raise ImportWorkbookError(
                    "Uploaded file is not a valid XLSX workbook."
                )

            if any(item.flag_bits & 0x1 for item in members):
                raise ImportWorkbookError(
                    "Encrypted XLSX archive entries are not supported."
                )

    except ImportWorkbookError:
        raise
    except (zipfile.BadZipFile, OSError, ValueError) as exc:
        raise ImportWorkbookError(
            "Unable to validate the uploaded XLSX archive."
        ) from exc


def _find_header(workbook):
    required = {"name", "tpl card number"}
    matches = []

    for worksheet in workbook.worksheets:
        scan_columns = min(
            max(worksheet.max_column or 1, 1),
            MAX_WORKSHEET_COLUMNS,
        )

        for row_number, values in enumerate(
            worksheet.iter_rows(
                min_row=1,
                max_row=min(10, worksheet.max_row or 1),
                max_col=scan_columns,
                values_only=True,
            ),
            start=1,
        ):
            headers = {}
            for index, value in enumerate(values):
                key = _normalise_header(value)
                if key:
                    if key in headers:
                        raise ImportWorkbookError(
                            f"Duplicate column heading '{key}' in sheet "
                            f"'{worksheet.title}'."
                        )
                    headers[key] = index

            if required.issubset(headers):
                matches.append((worksheet, row_number, headers))

    if not matches:
        raise ImportWorkbookError(
            "Could not find both required columns: Name and TPL Card Number."
        )
    if len(matches) != 1:
        raise ImportWorkbookError(
            "More than one worksheet contains the required columns. "
            "Keep the import data on one worksheet."
        )
    return matches[0]


def parse_device_name_workbook(content):
    """Parse an XLSX payload into proposed device-name updates.

    No database access or mutations occur here. Device serials are derived
    only by removing a terminal hyphen followed by numeric card suffix.
    """
    if not isinstance(content, (bytes, bytearray)) or not content:
        raise ImportWorkbookError("The uploaded workbook is empty.")
    if len(content) > MAX_WORKBOOK_BYTES:
        raise ImportWorkbookError("Workbook exceeds the 10 MiB upload limit.")

    _validate_xlsx_archive(content)

    try:
        workbook = load_workbook(
            BytesIO(content),
            read_only=True,
            data_only=True,
        )
    except Exception as exc:
        raise ImportWorkbookError(
            "Unable to read the uploaded XLSX workbook."
        ) from exc

    try:
        worksheet, header_row, headers = _find_header(workbook)

        if (worksheet.max_column or 1) > MAX_WORKSHEET_COLUMNS:
            raise ImportWorkbookError(
                f"Worksheet exceeds the {MAX_WORKSHEET_COLUMNS}-column limit."
            )

        last_allowed_row = header_row + MAX_DATA_ROWS
        if (worksheet.max_row or 1) > last_allowed_row:
            raise ImportWorkbookError(
                f"Worksheet exceeds the {MAX_DATA_ROWS} scanned data-row limit."
            )

        name_index = headers["name"]
        card_index = headers["tpl card number"]

        rows = []
        for row_number, values in enumerate(
            worksheet.iter_rows(
                min_row=header_row + 1,
                max_row=min(worksheet.max_row or header_row, last_allowed_row),
                max_col=worksheet.max_column or 1,
                values_only=True,
            ),
            start=header_row + 1,
        ):
            name_value = values[name_index] if name_index < len(values) else None
            card_value = values[card_index] if card_index < len(values) else None
            name = _cell_text(name_value)
            card_number = _cell_text(card_value)

            if not name and not card_number and all(
                value is None or _cell_text(value) == "" for value in values
            ):
                continue

            result = {
                "row_number": row_number,
                "name": name,
                "card_number": card_number,
                "device_sn": None,
                "status": "ready",
                "reason": None,
            }

            if not name:
                result.update(status="invalid", reason="Missing Name.")
            elif not card_number:
                result.update(status="invalid", reason="Missing TPL Card Number.")
            else:
                match = CARD_NUMBER_PATTERN.fullmatch(card_number)
                if not match:
                    result.update(
                        status="invalid",
                        reason="Card number must end with a hyphen and numeric suffix.",
                    )
                else:
                    result["device_sn"] = match.group(1).strip()
                    if not result["device_sn"]:
                        result.update(
                            status="invalid",
                            reason="Card number has an empty base serial.",
                        )

            rows.append(result)

        card_counts = Counter(
            row["card_number"] for row in rows
            if row["status"] == "ready"
        )
        serial_counts = Counter(
            row["device_sn"] for row in rows
            if row["status"] == "ready"
        )

        for row in rows:
            if row["status"] != "ready":
                continue
            if card_counts[row["card_number"]] > 1:
                row.update(
                    status="duplicate",
                    reason="Duplicate full card number in workbook.",
                )
            elif serial_counts[row["device_sn"]] > 1:
                row.update(
                    status="ambiguous",
                    reason="Multiple workbook rows resolve to the same device serial.",
                )

        counts = Counter(row["status"] for row in rows)
        return {
            "sheet_name": worksheet.title,
            "header_row": header_row,
            "total_rows": len(rows),
            "ready": counts["ready"],
            "invalid": counts["invalid"],
            "duplicate": counts["duplicate"],
            "ambiguous": counts["ambiguous"],
            "rows": rows,
        }
    finally:
        workbook.close()
