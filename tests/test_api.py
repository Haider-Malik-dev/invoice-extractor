import tempfile
from collections.abc import Iterator

import pytest
from fakes import MINIMAL_PDF, FakeClient, fake_response, raw_invoice
from fastapi.testclient import TestClient

from invoicex import extract as extract_module
from invoicex.api import app, get_extractor
from invoicex.errors import LLMError
from invoicex.extract import InvoiceExtractor
from invoicex.llm import LLMSettings


@pytest.fixture
def use_client() -> Iterator[object]:
    def install(*responses: object) -> FakeClient:
        client = FakeClient(*responses)
        extractor = InvoiceExtractor(client=client, settings=LLMSettings())
        app.dependency_overrides[get_extractor] = lambda: extractor
        return client

    yield install
    app.dependency_overrides.clear()


def upload(data: bytes, name: str = "invoice.pdf") -> dict:
    return {"file": (name, data, "application/octet-stream")}


def test_health_needs_no_api_key() -> None:
    get_extractor.cache_clear()
    response = TestClient(app).get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "model": "claude-opus-5-5"}


def test_extract_returns_result(use_client) -> None:
    use_client(fake_response(raw_invoice()))
    response = TestClient(app).post("/extract", files=upload(MINIMAL_PDF))

    assert response.status_code == 200
    body = response.json()
    assert body["source"] == "invoice.pdf"
    assert body["invoice"]["total"] == "541.14"
    assert body["invoice"]["line_items"][0]["quantity"] == "2.5"
    assert body["needs_review"] is False


def test_unsupported_type(use_client) -> None:
    client = use_client()
    response = TestClient(app).post("/extract", files=upload(b"hello", "notes.txt"))
    assert response.status_code == 415
    assert client.calls == []


def test_file_too_large(use_client, monkeypatch: pytest.MonkeyPatch) -> None:
    use_client()
    monkeypatch.setattr(extract_module, "MAX_FILE_BYTES", 16)
    monkeypatch.setattr("invoicex.api.MAX_FILE_BYTES", 16)
    response = TestClient(app).post("/extract", files=upload(MINIMAL_PDF))
    assert response.status_code == 413
    assert "invoice.pdf is" in response.json()["detail"]


@pytest.mark.parametrize("chunked", [False, True])
def test_an_oversized_upload_is_not_stored(
    use_client, monkeypatch: pytest.MonkeyPatch, chunked: bool
) -> None:
    # The whole upload used to be written to a temporary file before its size was checked.
    client = use_client()
    stored = 0

    class CountingFile(tempfile.SpooledTemporaryFile):
        def write(self, data: bytes) -> int:
            nonlocal stored
            stored += len(data)
            return super().write(data)

    monkeypatch.setattr("starlette.formparsers.SpooledTemporaryFile", CountingFile)
    megabyte = b"x" * 2**20
    head = (
        b'--b\r\nContent-Disposition: form-data; name="file"; filename="a.pdf"\r\n\r\n'
        + MINIMAL_PDF
    )
    parts = [head, *[megabyte] * 40, b"\r\n--b--\r\n"]
    response = TestClient(app).post(
        "/extract",
        content=iter(parts) if chunked else b"".join(parts),
        headers={"Content-Type": "multipart/form-data; boundary=b"},
    )

    assert response.status_code == 413
    assert response.json() == {"detail": "the upload is over the limit of 22 MB"}
    assert stored <= 23 * 2**20
    assert client.calls == []


@pytest.mark.parametrize(
    ("outcome", "status"),
    [
        (fake_response("", stop_reason="refusal"), 422),
        (LLMError("rate limited", 429), 503),
        (LLMError("upstream exploded", 500), 502),
    ],
)
def test_model_failures_map_to_http_errors(use_client, outcome: object, status: int) -> None:
    use_client(outcome)
    response = TestClient(app).post("/extract", files=upload(MINIMAL_PDF))
    assert response.status_code == status
    assert response.json()["detail"]
