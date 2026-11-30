"""Origin checks for state-changing HTTP requests to the web application."""

from urllib.parse import urlsplit

from fastapi import Request
from fastapi.responses import PlainTextResponse

from app.config.settings import get_settings


def _origin(value: str, *, allow_path: bool) -> tuple[str, str, int] | None:
    try:
        url = urlsplit(value)
        if url.scheme not in {"https", "http"} or not url.hostname:
            return None
        if url.username is not None or url.password is not None:
            return None
        if not allow_path and (url.path or url.query or url.fragment):
            return None
        port = url.port
        if port is None:
            port = 443 if url.scheme == "https" else 80
        return url.scheme, url.hostname, port
    except ValueError:
        return None


def _same_origin(request: Request) -> bool:
    # Browsers generate Fetch Metadata; scripts cannot set it cross-origin.
    sites = request.headers.getlist("sec-fetch-site")
    if sites:
        return sites == ["same-origin"]

    origins = request.headers.getlist("origin")
    sources = origins or request.headers.getlist("referer")
    if len(sources) != 1:
        return False

    expected = _origin(get_settings().app_base_url, allow_path=True)
    source = _origin(sources[0], allow_path=not origins)
    return expected is not None and source == expected


async def require_same_origin(request: Request, call_next):
    if request.method not in {"GET", "HEAD", "OPTIONS"} and not _same_origin(request):
        return PlainTextResponse("Anfrageherkunft nicht bestätigt.", status_code=403)
    return await call_next(request)
