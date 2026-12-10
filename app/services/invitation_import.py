"""Pure, bounded XLSX preview. No persistence or delivery side effects."""

from collections.abc import Collection
from dataclasses import dataclass
from io import BytesIO
from unicodedata import normalize
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile, ZipFile

from defusedxml.common import DefusedXmlException
from openpyxl import DEFUSEDXML, load_workbook
from openpyxl.utils.exceptions import InvalidFileException

from app.services.email_addresses import EmailAddressError, validate_email_address
from app.services.volunteers import normalize_email

MAX_UPLOAD = 2 * 1024 * 1024
MAX_UNPACKED = 16 * 1024 * 1024
MAX_ROWS = 500
MAX_COLUMNS = 40
ALIASES = {
    "email": {"email", "emailadresse", "mail", "mailadresse"},
    "first_name": {"vorname", "firstname"},
    "last_name": {"nachname", "familienname", "lastname"},
}


class ImportPreviewError(ValueError):
    """Safe, displayable failure without spreadsheet contents."""


@dataclass(frozen=True)
class InvitationRow:
    number: int
    status: str
    email: str | None = None
    first_name: str = ""
    last_name: str = ""


def _header_key(value):
    if not isinstance(value, str):
        return ""
    return "".join(ch for ch in normalize("NFKC", value).casefold() if ch.isalnum())


def _mapping(header):
    columns = {}
    for i, cell in enumerate(header):
        key = _header_key(cell.value)
        for field, variants in ALIASES.items():
            if key in variants:
                if field in columns:
                    raise ImportPreviewError(
                        "Die Spaltenüberschriften sind mehrdeutig."
                    )
                columns[field] = i
    if "email" not in columns:
        raise ImportPreviewError("Die erste Zeile braucht eine Spalte „E-Mail“.")
    return columns


def _check_archive(content: bytes) -> None:
    if not content or len(content) > MAX_UPLOAD:
        raise ImportPreviewError("Die Excel-Datei muss kleiner als 2 MiB sein.")
    with ZipFile(BytesIO(content)) as archive:
        entries = archive.infolist()
        names = {item.filename.casefold() for item in entries}
        if (
            len(entries) > 160
            or len(names) != len(entries)
            or sum(item.file_size for item in entries) > MAX_UNPACKED
            or any(item.flag_bits & 1 for item in entries)
            or any(
                "vbaproject" in name or name.startswith("xl/embeddings/")
                for name in names
            )
            or "[content_types].xml" not in names
        ):
            raise ImportPreviewError(
                "Diese Excel-Datei ist zu groß oder nicht unterstützt."
            )


def _text(cell, limit):
    if cell.value is None:
        return ""
    if (
        cell.data_type in {"f", "e"}
        or not isinstance(cell.value, str)
        or len(cell.value) > limit
        or any(ord(char) < 32 or ord(char) == 127 for char in cell.value)
    ):
        raise ValueError
    return cell.value.strip()


def invitation_xlsx_preview(
    content: bytes, *, existing: Collection[str] = ()
) -> tuple[InvitationRow, ...]:
    """Read the first visible worksheet and return row-level validation results."""
    if not DEFUSEDXML:
        raise RuntimeError("Safe XML parsing must be enabled for Excel imports.")
    known = {normalize_email(email) for email in existing}
    seen = set()
    rows = []
    workbook = None
    try:
        _check_archive(content)
        workbook = load_workbook(BytesIO(content), read_only=True, keep_links=False)
        sheet = next(
            (s for s in workbook.worksheets if s.sheet_state == "visible"), None
        )
        if sheet is None:
            raise ImportPreviewError("Es gibt kein sichtbares Tabellenblatt.")
        if (sheet.max_column or 0) > MAX_COLUMNS or (sheet.max_row or 0) > MAX_ROWS + 1:
            raise ImportPreviewError(
                "Maximal 500 Datenzeilen und 40 Spalten sind erlaubt."
            )
        # Do not let a falsely small worksheet dimension hide real data.
        sheet.reset_dimensions()
        stream = sheet.iter_rows(max_col=MAX_COLUMNS + 1)
        header = next(stream, ())
        if header and header[-1].value is not None:
            raise ImportPreviewError("Maximal 40 Spalten sind erlaubt.")
        columns = _mapping(header)
        for number, line in enumerate(stream, start=2):
            if number > MAX_ROWS + 1 or line[-1].value is not None:
                raise ImportPreviewError(
                    "Maximal 500 Datenzeilen und 40 Spalten sind erlaubt."
                )
            if all(line[pos].value is None for pos in columns.values()):
                continue
            try:
                email = validate_email_address(
                    normalize_email(_text(line[columns["email"]], 255))
                )
                given = (
                    _text(line[columns["first_name"]], 100)
                    if "first_name" in columns
                    else ""
                )
                family = (
                    _text(line[columns["last_name"]], 100)
                    if "last_name" in columns
                    else ""
                )
                if len(email) > 255:
                    raise ValueError
            except (ValueError, EmailAddressError):
                rows.append(InvitationRow(number, "invalid"))
                continue
            status = (
                "duplicate"
                if email in seen
                else "existing" if email in known else "valid"
            )
            seen.add(email)
            rows.append(InvitationRow(number, status, email, given, family))
    except ImportPreviewError:
        raise
    except (
        BadZipFile,
        InvalidFileException,
        DefusedXmlException,
        ParseError,
        KeyError,
        TypeError,
        IndexError,
        ValueError,
        OSError,
        RuntimeError,
    ) as exc:
        raise ImportPreviewError("Die XLSX-Datei konnte nicht gelesen werden.") from exc
    finally:
        if workbook is not None:
            workbook.close()
    if not rows:
        raise ImportPreviewError("Das Tabellenblatt enthält keine Kontakte.")
    return tuple(rows)
