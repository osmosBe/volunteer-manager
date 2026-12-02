"""Bound PDF uploads and serve documents as private downloads."""

from fastapi import HTTPException, UploadFile
from fastapi.responses import Response


def read_pdf(upload: UploadFile, *, max_mib: int) -> bytes:
    limit = max_mib * 1024 * 1024
    data = upload.file.read(limit + 1)
    if len(data) > limit:
        raise HTTPException(
            413, f"Die PDF-Datei darf höchstens {max_mib} MiB groß sein."
        )
    if not data.startswith(b"%PDF-") or b"%%EOF" not in data[-1024:]:
        raise HTTPException(422, "Bitte eine PDF-Datei auswählen.")
    return data


def download_pdf(data: bytes, filename: str) -> Response:
    return Response(
        data,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
        },
    )
