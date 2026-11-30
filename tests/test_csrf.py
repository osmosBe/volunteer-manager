import pytest
from fastapi import FastAPI, Response
from fastapi.testclient import TestClient

from app.auth.csrf import require_same_origin
from app.config.settings import get_settings
from app.main import app


@pytest.fixture
def form_client(monkeypatch):
    monkeypatch.setenv("APP_BASE_URL", "https://volunteer.example.org")
    get_settings.cache_clear()
    sample = FastAPI()
    sample.middleware("http")(require_same_origin)
    calls = []

    @sample.post("/form")
    def submit():
        calls.append(True)
        return Response(status_code=204)

    try:
        yield TestClient(sample), calls
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize(
    "headers",
    [
        {"Sec-Fetch-Site": "same-origin"},
        {"Origin": "https://volunteer.example.org:443"},
        {"Referer": "https://volunteer.example.org/forms/sign-up"},
    ],
)
def test_writes_accept_same_origin(form_client, headers):
    client, calls = form_client
    assert client.post("/form", headers=headers).status_code == 204
    assert calls == [True]


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Sec-Fetch-Site": "same-site"},
        {"Sec-Fetch-Site": "cross-site"},
        {"Origin": "null", "Referer": "https://volunteer.example.org/form"},
        {"Origin": "http://volunteer.example.org"},
        {"Origin": "https://volunteer.example.org:8443"},
        {"Referer": "https://different.example.org/form"},
    ],
)
def test_writes_require_verified_origin_before_dispatch(form_client, headers):
    client, calls = form_client
    assert client.post("/form", headers=headers).status_code == 403
    assert not calls


def test_application_applies_origin_check_to_forms_without_credentials():
    response = TestClient(app).post("/admin/mail/test")
    assert response.status_code == 403
    assert response.text == "Anfrageherkunft nicht bestätigt."
