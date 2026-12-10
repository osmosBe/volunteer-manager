"""Exports for operators; spreadsheets receive explicit text cells."""

import csv
from io import BytesIO, StringIO
from typing import Literal
from unicodedata import normalize

from fastapi.responses import Response
from xlsxwriter import Workbook


def _csv_text(value: str) -> str:
    """Compatibility for old import URLs; XLSX is the spreadsheet format."""
    candidate = normalize("NFKC", value).lstrip()
    if value.startswith(("\t", "\r", "\n")) or candidate.startswith(
        ("=", "+", "-", "@")
    ):
        return "'" + value
    return value


def table_download(
    filename: str,
    file_format: Literal["csv", "xlsx"],
    header: list[str],
    rows: list[list[str]],
) -> Response:
    if file_format == "csv":
        output = StringIO()
        writer = csv.writer(output)
        writer.writerows([_csv_text(value) for value in row] for row in (header, *rows))
        content = output.getvalue().encode("utf-8")
        media_type = "text/csv"
    else:
        binary = BytesIO()
        with Workbook(binary, {"in_memory": True}) as workbook:
            sheet = workbook.add_worksheet()
            for row_number, row in enumerate((header, *rows)):
                for column, value in enumerate(row):
                    sheet.write_string(row_number, column, value)
        content = binary.getvalue()
        media_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    return Response(
        content,
        media_type=media_type,
        headers={
            "Content-Disposition": f'attachment; filename="{filename}.{file_format}"',
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )
