from io import BytesIO

import pytest
from openpyxl import Workbook

from app.services.invitation_import import ImportPreviewError, invitation_xlsx_preview


def book(*rows):
    workbook = Workbook()
    for row in rows:
        workbook.active.append(row)
    data = BytesIO()
    workbook.save(data)
    workbook.close()
    return data.getvalue()


def test_preview_preserves_names_and_classifies_synthetic_rows():
    result = invitation_xlsx_preview(
        book(
            ("E-Mail", "Vorname", "Nachname", "Interne Notiz"),
            ("  Team@EXAMPLE.INVALID  ", " Änne ", "Bär, Demo", "Nicht importieren"),
            ("team@example.invalid", "Doppelt"),
            ("vorhanden@example.invalid", "Test"),
            ("kaputt", "Test"),
            ("=1+1", "Formel"),
            ("person@example.invalid", "=A1"),
        ),
        existing=["Vorhanden@EXAMPLE.INVALID"],
    )
    assert [r.status for r in result] == [
        "valid",
        "duplicate",
        "existing",
        "invalid",
        "invalid",
        "invalid",
    ]
    assert (result[0].email, result[0].first_name, result[0].last_name) == (
        "team@example.invalid",
        "Änne",
        "Bär, Demo",
    )
    assert all(r.email is None for r in result[3:])


@pytest.mark.parametrize(
    "data",
    [
        b"not an xlsx",
        b"",
        book(("Name",)),
        book(("E-Mail", "Email")),
        book(("E-Mail",)),
    ],
)
def test_bad_files_and_headers_have_safe_errors(data):
    with pytest.raises(ImportPreviewError):
        invitation_xlsx_preview(data)


def test_preview_rejects_oversize_sheet():
    with pytest.raises(ImportPreviewError, match="500"):
        invitation_xlsx_preview(
            book(("E-Mail",), *(("kontakt@example.invalid",) for _ in range(501)))
        )
