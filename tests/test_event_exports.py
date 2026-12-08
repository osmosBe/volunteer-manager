"""Constrain export formatting without opening any active spreadsheet content."""

import csv
from io import BytesIO, StringIO
from xml.etree import ElementTree
from zipfile import ZipFile

from app.services.event_exports import table_download


def test_xlsx_preserves_contact_values_as_text():
    header = ["Name", "Telefon", "Schicht"]
    row = ["Änne, Muster", "+430000000001", "001 Frühschicht"]
    response = table_download("test", "xlsx", header, [row])
    assert "private, no-store" in response.headers["cache-control"]
    ns = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    with ZipFile(BytesIO(response.body)) as workbook:
        strings = ElementTree.fromstring(workbook.read("xl/sharedStrings.xml"))
        sheet = ElementTree.fromstring(workbook.read("xl/worksheets/sheet1.xml"))
    assert [value.text for value in strings.findall(".//s:t", ns)] == header + row
    assert all(c.get("t") == "s" for c in sheet.findall(".//s:c", ns))
    assert not sheet.findall(".//s:f", ns)
    assert not sheet.findall(".//s:hyperlink", ns)


def test_legacy_csv_preserves_structure_and_marks_special_leading_characters():
    header = ["Name", "Telefon"]
    rows = [["Änne, Muster", "+430000000001"], [" ＋Vorname", "\tText"]]
    result = table_download("test", "csv", header, rows)
    parsed = list(csv.reader(StringIO(result.body.decode("utf-8"))))
    assert parsed == [
        header,
        ["Änne, Muster", "'+430000000001"],
        ["' ＋Vorname", "'\tText"],
    ]
