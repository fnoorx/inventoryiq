"""Optional, in-memory receipt transcription for operator review.

This module has no database, Sheet, inventory, or file-writing dependency. A
caller must explicitly enable it and inject an OpenAI-compatible client.
"""

from __future__ import annotations

import base64
import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from pydantic import BaseModel, ConfigDict, ValidationError


DEFAULT_RECEIPT_MODEL = "gpt-6-luna"
MAX_IMAGE_BYTES = 4 * 1024 * 1024
MAX_LINES = 30
_MONEY = re.compile(r"(?:0|[1-9][0-9]{0,7})\.[0-9]{2}\Z")
_MIME_MAGIC = {
    "image/jpeg": lambda data: data.startswith(b"\xff\xd8\xff"),
    "image/png": lambda data: data.startswith(b"\x89PNG\r\n\x1a\n"),
    "image/webp": lambda data: data.startswith(b"RIFF") and data[8:12] == b"WEBP",
}


class ReceiptExtractionError(RuntimeError):
    """A safe, fixed message suitable for a review UI."""


class PrintedLine(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    description: str | None
    style_code: str | None
    size: str | None
    quantity: int | None
    printed_line_total: str | None


class PrintedReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    retailer: str | None
    receipt_reference: str | None
    purchase_date: str | None
    currency: str | None
    subtotal: str | None
    tax: str | None
    shipping: str | None
    discount: str | None
    total: str | None
    lines: list[PrintedLine]
    warnings: list[str]


@dataclass(frozen=True)
class ReceiptLineProposal:
    description: str | None
    style_code: str | None
    size: str | None
    quantity: int | None
    printed_line_total: Decimal | None


@dataclass(frozen=True)
class ReceiptProposal:
    retailer: str | None
    receipt_reference: str | None
    purchase_date: date | None
    currency: str | None
    subtotal: Decimal | None
    tax: Decimal | None
    shipping: Decimal | None
    discount: Decimal | None
    total: Decimal | None
    lines: tuple[ReceiptLineProposal, ...]
    warnings: tuple[str, ...]
    requires_review: bool = True


_PROMPT = """Read only what is visibly printed on this purchase receipt.
Return null for missing or unclear values; never infer a product, date, price,
currency, or reference. Format dates as YYYY-MM-DD only when unambiguous and
amounts as unsigned decimal strings with exactly two places, with no symbols or
thousands separators. Preserve whether a printed amount is subtotal, tax,
shipping, discount, total, or an individual printed line total. Do not divide
receipt-wide tax, shipping, or discount among items. Do not calculate final cost
per physical pair. Keep each line in printed order and list ambiguities in
warnings. Do not include buyer names, addresses, payment details, or card digits.
"""


def _optional_text(value: str | None, max_length: int) -> str | None:
    if value is None:
        return None
    value = value.strip()
    if len(value) > max_length or any(ord(char) < 32 for char in value):
        raise ReceiptExtractionError("Receipt extraction needs manual review.")
    return value or None


def _money(value: str | None) -> Decimal | None:
    if value is None:
        return None
    if not _MONEY.fullmatch(value):
        raise ReceiptExtractionError("Receipt extraction needs manual review.")
    try:
        return Decimal(value)
    except InvalidOperation:
        raise ReceiptExtractionError("Receipt extraction needs manual review.") from None


def _date(value: str | None) -> date | None:
    if value is None:
        return None
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise ReceiptExtractionError("Receipt extraction needs manual review.")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ReceiptExtractionError("Receipt extraction needs manual review.") from None


def _proposal(parsed: PrintedReceipt) -> ReceiptProposal:
    if len(parsed.lines) > MAX_LINES or len(parsed.warnings) > 10:
        raise ReceiptExtractionError("Receipt extraction needs manual review.")
    currency = _optional_text(parsed.currency, 3)
    if currency is not None and not re.fullmatch(r"[A-Z]{3}", currency):
        raise ReceiptExtractionError("Receipt extraction needs manual review.")
    if currency not in (None, "CAD"):
        raise ReceiptExtractionError("Receipt extraction needs manual review.")
    lines = []
    for line in parsed.lines:
        if line.quantity is not None and not 1 <= line.quantity <= 20:
            raise ReceiptExtractionError("Receipt extraction needs manual review.")
        lines.append(ReceiptLineProposal(
            description=_optional_text(line.description, 160),
            style_code=_optional_text(line.style_code, 60),
            size=_optional_text(line.size, 40),
            quantity=line.quantity,
            printed_line_total=_money(line.printed_line_total),
        ))
    return ReceiptProposal(
        retailer=_optional_text(parsed.retailer, 100),
        receipt_reference=_optional_text(parsed.receipt_reference, 100),
        purchase_date=_date(parsed.purchase_date),
        currency=currency,
        subtotal=_money(parsed.subtotal),
        tax=_money(parsed.tax),
        shipping=_money(parsed.shipping),
        discount=_money(parsed.discount),
        total=_money(parsed.total),
        lines=tuple(lines),
        warnings=tuple(_optional_text(item, 160) or "Unclear receipt detail." for item in parsed.warnings),
    )


class ReceiptProposalExtractor:
    """Inject a client with ``responses.parse``; disabled unless opted in."""

    def __init__(self, *, client: Any = None, enabled: bool = False,
                 model: str = DEFAULT_RECEIPT_MODEL):
        self._client = client
        self._enabled = enabled
        self._model = model

    def extract(self, image: bytes, *, mime_type: str) -> ReceiptProposal:
        if not self._enabled or self._client is None:
            raise ReceiptExtractionError("Receipt photo extraction is not enabled.")
        if (
            not isinstance(image, bytes)
            or not 0 < len(image) <= MAX_IMAGE_BYTES
            or mime_type not in _MIME_MAGIC
            or not _MIME_MAGIC[mime_type](image)
        ):
            raise ReceiptExtractionError("Use a JPEG, PNG, or WebP receipt photo up to 4 MB.")
        # The data URL exists only for this call. No instance field, file, or DB
        # stores the image or the provider's raw response.
        image_url = f"data:{mime_type};base64,{base64.b64encode(image).decode('ascii')}"
        try:
            response = self._client.responses.parse(
                model=self._model,
                store=False,
                max_output_tokens=1200,
                reasoning={"effort": "none"},
                input=[
                    {"role": "system", "content": _PROMPT},
                    {"role": "user", "content": [
                        {"type": "input_text", "text": "Propose printed receipt details for operator review."},
                        {"type": "input_image", "image_url": image_url, "detail": "high"},
                    ]},
                ],
                text_format=PrintedReceipt,
            )
        except Exception:
            # Do not chain a provider exception: it may contain a request body
            # or secret even when the displayed exception text is sanitized.
            response = None
        if response is None:
            raise ReceiptExtractionError("Receipt extraction is unavailable. Enter the receipt manually.")
        if getattr(response, "status", "completed") != "completed":
            raise ReceiptExtractionError("Receipt extraction needs manual review.")
        parsed = getattr(response, "output_parsed", None)
        if parsed is None:
            raise ReceiptExtractionError("Receipt extraction needs manual review.")
        try:
            return _proposal(PrintedReceipt.model_validate(parsed))
        except (ReceiptExtractionError, ValidationError):
            pass
        raise ReceiptExtractionError("Receipt extraction needs manual review.")
