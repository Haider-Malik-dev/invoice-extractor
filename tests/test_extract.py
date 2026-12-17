import base64
import json
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import anthropic
import httpx2
import pytest
from fakes import MINIMAL_PDF, PNG_HEADER, FakeClient, fake_response, raw_invoice

from invoicex import extract as extract_module
from invoicex.errors import (
    FileTooLargeError,
    InputError,
    LLMError,
    RefusalError,
    UnsupportedFileError,
)
from invoicex.extract import InvoiceExtractor
from invoicex.llm import FALLBACK_BETA, LLMSettings, create_client
from invoicex.schema import INVOICE_JSON_SCHEMA, RawInvoice, RawLineItem


def test_missing_credentials_fail_early(monkeypatch: pytest.MonkeyPatch) -> None:
    no_auth = SimpleNamespace(api_key=None, auth_token=None, credentials=None)
    monkeypatch.setattr(anthropic, "Anthropic", lambda: no_auth)
    with pytest.raises(LLMError, match="ANTHROPIC_API_KEY"):
        create_client()


def run(*responses: object, data: bytes = MINIMAL_PDF) -> tuple[FakeClient, object]:
    client = FakeClient(*responses)
    result = InvoiceExtractor(client=client, settings=LLMSettings()).extract(data, "invoice.pdf")
    return client, result


def test_successful_extraction() -> None:
    _, result = run(fake_response(raw_invoice()))

    assert result.source == "invoice.pdf"
    assert result.model == "claude-opus-5-5"
    assert result.invoice.total == Decimal("541.14")
    assert result.warnings == []
    assert result.needs_review is False


def test_request_shape() -> None:
    client, _ = run(fake_response(raw_invoice()))
    call = client.calls[0]

    assert call["model"] == "claude-opus-5-5"
    assert call["max_tokens"] == 16000
    assert call["betas"] == [FALLBACK_BETA]
    assert call["fallbacks"] == "default"
    assert call["output_config"]["effort"] == "medium"
    assert call["output_config"]["format"] == {"type": "json_schema", "schema": INVOICE_JSON_SCHEMA}
    for banned in ("temperature", "top_p", "top_k", "thinking", "tool_choice"):
        assert banned not in call

    (message,) = call["messages"]
    assert message["role"] == "user"
    document, instruction = message["content"]
    assert document["type"] == "document"
    assert document["source"]["media_type"] == "application/pdf"
    assert "\n" not in document["source"]["data"]
    assert base64.b64decode(document["source"]["data"]) == MINIMAL_PDF
    assert instruction["type"] == "text"


def test_real_sdk_builds_the_expected_http_request() -> None:
    """Run the real SDK against a mock transport, so a renamed parameter would fail here."""
    sent: list[httpx2.Request] = []
    body = {
        "id": "msg_test",
        "type": "message",
        "role": "assistant",
        "model": "claude-opus-5-5",
        "content": [{"type": "text", "text": json.dumps(raw_invoice())}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {"input_tokens": 1, "output_tokens": 1},
    }

    def handler(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        return httpx2.Response(200, json=body)

    client = anthropic.Anthropic(
        api_key="test-key",
        max_retries=0,
        http_client=anthropic.DefaultHttpxClient(transport=httpx2.MockTransport(handler)),
    )
    result = InvoiceExtractor(client=client, settings=LLMSettings()).extract(MINIMAL_PDF, "a.pdf")

    assert result.invoice.total == Decimal("541.14")
    payload = json.loads(sent[0].content)
    assert FALLBACK_BETA in sent[0].headers["anthropic-beta"]
    assert payload["fallbacks"] == "default"
    assert payload["output_config"]["effort"] == "medium"
    assert payload["output_config"]["format"]["type"] == "json_schema"
    assert "temperature" not in payload and "thinking" not in payload


def test_images_are_sent_as_image_blocks() -> None:
    client, _ = run(fake_response(raw_invoice()), data=PNG_HEADER)
    block = client.calls[0]["messages"][0]["content"][0]
    assert block["type"] == "image"
    assert block["source"]["media_type"] == "image/png"


def test_settings_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_MODEL", "claude-sonnet-5-5")
    monkeypatch.setenv("LLM_EFFORT", "high")
    client = FakeClient(fake_response(raw_invoice(), model="claude-sonnet-5-5"))
    InvoiceExtractor(client=client).extract(MINIMAL_PDF, "a.pdf")
    assert client.calls[0]["model"] == "claude-sonnet-5-5"
    assert client.calls[0]["output_config"]["effort"] == "high"


def test_validation_warnings_flag_for_review() -> None:
    _, result = run(fake_response(raw_invoice(total="600.00", due_date="2026-01-01")))
    assert result.needs_review is True
    assert len(result.warnings) == 2


def test_refusal_raises_with_details() -> None:
    details = SimpleNamespace(category="cyber", explanation="Declined.")
    with pytest.raises(RefusalError) as excinfo:
        run(fake_response("", stop_reason="refusal", stop_details=details))
    assert excinfo.value.category == "cyber"
    assert "Declined." in str(excinfo.value)


def test_max_tokens_is_an_error() -> None:
    with pytest.raises(LLMError, match="max_tokens"):
        run(fake_response('{"vendor_name": "Harb', stop_reason="max_tokens"))


@pytest.mark.parametrize("payload", ["not json", "[1, 2]", '{"vendor_name": "x"}'])
def test_malformed_output_is_an_error(payload: str) -> None:
    with pytest.raises(LLMError):
        run(fake_response(payload))


def _status_error(cls: type[anthropic.APIStatusError], status: int) -> anthropic.APIStatusError:
    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    response = httpx2.Response(status, request=request, headers={"request-id": "req_123"})
    return cls("boom", response=response, body=None)


def test_api_errors_are_wrapped() -> None:
    with pytest.raises(LLMError) as excinfo:
        run(_status_error(anthropic.RateLimitError, 429))
    assert excinfo.value.status_code == 429
    assert "req_123" in str(excinfo.value)

    with pytest.raises(LLMError) as excinfo:
        run(_status_error(anthropic.InternalServerError, 500))
    assert excinfo.value.status_code == 500

    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    with pytest.raises(LLMError, match="could not reach"):
        run(anthropic.APIConnectionError(request=request))


def test_input_checks_happen_before_any_api_call(monkeypatch: pytest.MonkeyPatch) -> None:
    client = FakeClient()
    extractor = InvoiceExtractor(client=client, settings=LLMSettings())

    with pytest.raises(UnsupportedFileError):
        extractor.extract(b"just some text", "notes.txt")

    monkeypatch.setattr(extract_module, "MAX_FILE_BYTES", 10)
    with pytest.raises(FileTooLargeError):
        extractor.extract(MINIMAL_PDF, "big.pdf")
    assert client.calls == []


def test_extract_file_missing(tmp_path: Path) -> None:
    extractor = InvoiceExtractor(client=FakeClient(), settings=LLMSettings())
    with pytest.raises(InputError, match="could not read"):
        extractor.extract_file(tmp_path / "nope.pdf")


def test_schema_matches_raw_models() -> None:
    """The hand-written wire schema and the Pydantic model must describe the same fields."""
    assert list(INVOICE_JSON_SCHEMA["properties"]) == list(RawInvoice.model_fields)
    item_schema = INVOICE_JSON_SCHEMA["properties"]["line_items"]["items"]
    assert list(item_schema["properties"]) == list(RawLineItem.model_fields)
    for obj in (INVOICE_JSON_SCHEMA, item_schema):
        assert obj["additionalProperties"] is False
        assert obj["required"] == list(obj["properties"])
