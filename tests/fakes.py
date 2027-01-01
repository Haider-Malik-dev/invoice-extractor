import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
SAMPLES = ROOT / "samples"

MINIMAL_PDF = b"%PDF-1.4\n1 0 obj << /Type /Catalog >> endobj\ntrailer << /Root 1 0 R >>\n%%EOF\n"
PNG_HEADER = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


def raw_invoice(**overrides: Any) -> dict[str, Any]:
    """A model response that passes every validation rule."""
    data = {
        "vendor_name": "Harborline Analytics LLC",
        "vendor_address": "410 Harbor Ave, Portland, OR 97204",
        "invoice_number": "INV-2026-0042",
        "invoice_date": "2026-03-04",
        "due_date": "2026-04-03",
        "currency": "USD",
        "bill_to_name": "Tidewell Coffee Roasters",
        "line_items": [
            {
                "description": "Consulting hours",
                "quantity": "2.5",
                "unit_price": "120.00",
                "amount": "300.00",
            },
            {
                "description": "USB-C docking station",
                "quantity": "2",
                "unit_price": "99.95",
                "amount": "199.90",
            },
        ],
        "subtotal": "499.90",
        "tax": "41.24",
        "total": "541.14",
    }
    data.update(overrides)
    return data


def fake_response(
    payload: dict[str, Any] | str,
    stop_reason: str = "end_turn",
    stop_details: Any = None,
    model: str = "claude-opus-5-5",
) -> SimpleNamespace:
    text = payload if isinstance(payload, str) else json.dumps(payload)
    return SimpleNamespace(
        stop_reason=stop_reason,
        stop_details=stop_details,
        model=model,
        # Adaptive thinking puts a thinking block before the answer.
        content=[
            SimpleNamespace(type="thinking", thinking=""),
            SimpleNamespace(type="text", text=text),
        ],
    )


class FakeMessages:
    def __init__(self, responses: list[Any]) -> None:
        self.responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        item = self.responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


class FakeClient:
    """Stands in for anthropic.Anthropic; only client.beta.messages.create is used."""

    def __init__(self, *responses: Any) -> None:
        self.messages = FakeMessages(list(responses))
        self.beta = SimpleNamespace(messages=self.messages)

    @property
    def calls(self) -> list[dict[str, Any]]:
        return self.messages.calls
