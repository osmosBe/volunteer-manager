"""Render text templates with optional, explicitly inserted design elements."""

import re
from html import escape
from urllib.parse import urlsplit

from sqlalchemy.orm import Session

from app.services.mail_links import mail_link_base_url

PLACEHOLDER_PATTERN = re.compile(r"\{([a-z_]+)\}")
BUTTON_LINE = re.compile(r"\[\[button\|([^|\]\r\n]+)\|([^|\]\r\n]+)\]\]")
LOGO_LINE = "[[logo]]"


def render_template(value: str, context: dict[str, str]) -> str:
    return PLACEHOLDER_PATTERN.sub(
        lambda match: context.get(match.group(1), match.group(0)), value
    )


def _web_url(value: str, *, allow_http: bool = False) -> bool:
    if any(c.isspace() or ord(c) < 32 or c in '\\<>"' for c in value):
        return False
    try:
        parts = urlsplit(value)
        return bool(
            parts.scheme in ({"https", "http"} if allow_http else {"https"})
            and parts.hostname
            and parts.username is None
            and parts.password is None
            and (parts.port is None or parts.port > 0)
        )
    except ValueError:
        return False


def _link_placeholder(value: str) -> bool:
    match = PLACEHOLDER_PATTERN.fullmatch(value)
    return bool(match and match.group(1).endswith("_url"))


def validate_design(body: str) -> None:
    for line in body.splitlines():
        if line.startswith("[[button|"):
            match = BUTTON_LINE.fullmatch(line)
            if not match or not match[1].strip():
                raise ValueError(
                    "Für jeden Button Text und Ziel in einer eigenen Zeile angeben."
                )
            url = match[2].strip()
            if not (_link_placeholder(url) or _web_url(url)):
                raise ValueError(
                    "Als Ziel einen Link-Platzhalter oder eine HTTPS-Adresse wählen."
                )


def render_mail_body(
    db: Session, source: str, values: dict[str, str]
) -> tuple[str, str | None]:
    lines = source.splitlines()
    if not any(line == LOGO_LINE or BUTTON_LINE.fullmatch(line) for line in lines):
        return render_template(source, values), None

    text, html = [], []
    for line in lines:
        if line == LOGO_LINE:
            logo = mail_link_base_url(db) + "/branding/logo"
            if _web_url(logo, allow_http=True):
                html.append(
                    f'<img src="{escape(logo)}" alt="Organisationslogo" '
                    'width="160" style="max-width:100%;height:auto">'
                )
            continue
        button = BUTTON_LINE.fullmatch(line)
        if button:
            label = render_template(button[1].strip(), values)
            target = button[2].strip()
            dynamic = _link_placeholder(target)
            url = render_template(target, values) if dynamic else target
            if _web_url(url, allow_http=dynamic):
                text.append(f"{label}: {url}")
                html.append(
                    f'<a href="{escape(url)}" style="display:inline-block;'
                    "padding:10px 16px;background:#155599;color:#fff;"
                    f'border-radius:4px;text-decoration:none">{escape(label)}</a>'
                )
            else:
                text.append(label)
                html.append(escape(label))
            continue
        rendered = render_template(line, values)
        text.append(rendered)
        html.append(escape(rendered).replace("\n", "<br>"))
    return (
        "\n".join(text),
        '<div style="font-family:sans-serif">' + "<br>\n".join(html) + "</div>",
    )
