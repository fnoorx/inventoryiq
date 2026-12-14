from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest

from mobile_app.receipt_extraction import (
    MAX_IMAGE_BYTES,
    PrintedReceipt,
    ReceiptExtractionError,
    ReceiptProposalExtractor,
)


PHOTO = b"\xff\xd8\xffsynthetic-image"


class FakeResponses:
    def __init__(self, output):
        self.output = output
        self.calls = []

    def parse(self, **kwargs):
        self.calls.append(kwargs)
        if isinstance(self.output, Exception):
            raise self.output
        return SimpleNamespace(status="completed", output_parsed=self.output)


def printed_receipt(**changes):
    data = dict(
        retailer="S1", receipt_reference="R-123", purchase_date="2026-11-14",
        currency="CAD", subtotal="100.00", tax="13.00", shipping=None,
        discount=None, total="113.00",
        lines=[dict(description="Shoe", style_code="ABC-123", size="9W",
                    quantity=2, printed_line_total="100.00")],
        warnings=[],
    )
    data.update(changes)
    return data


def extractor(output, *, enabled=True):
    responses = FakeResponses(output)
    return ReceiptProposalExtractor(client=SimpleNamespace(responses=responses), enabled=enabled), responses


def test_opt_in_and_valid_photo_required_before_provider_call():
    service, responses = extractor(printed_receipt(), enabled=False)
    with pytest.raises(ReceiptExtractionError, match="not enabled"):
        service.extract(PHOTO, mime_type="image/jpeg")
    assert responses.calls == []

    service, responses = extractor(printed_receipt())
    for image, mime in [(b"not-jpeg", "image/jpeg"), (PHOTO, "image/gif"),
                        (PHOTO + b"x" * MAX_IMAGE_BYTES, "image/jpeg")]:
        with pytest.raises(ReceiptExtractionError, match="receipt photo"):
            service.extract(image, mime_type=mime)
    assert responses.calls == []


def test_proposal_uses_strict_response_and_never_assigns_pair_cost():
    service, responses = extractor(printed_receipt())
    proposal = service.extract(PHOTO, mime_type="image/jpeg")
    assert proposal.purchase_date == date(2026, 11, 14)
    assert proposal.total == Decimal("113.00")
    assert proposal.lines[0].printed_line_total == Decimal("100.00")
    assert proposal.requires_review is True
    assert not hasattr(proposal.lines[0], "final_cost")
    assert not hasattr(service, "image")
    request = responses.calls[0]
    assert request["store"] is False
    assert request["reasoning"] == {"effort": "none"}
    assert request["model"] == "gpt-6-luna"
    assert request["text_format"] is PrintedReceipt
    assert request["input"][1]["content"][1]["image_url"].startswith("data:image/jpeg;base64,")


def test_missing_amounts_remain_missing_and_no_receipt_wide_allocation():
    service, _ = extractor(printed_receipt(
        subtotal=None, tax=None, total=None,
        lines=[dict(description="Pair A", style_code=None, size=None,
                    quantity=None, printed_line_total=None)],
    ))
    proposal = service.extract(PHOTO, mime_type="image/jpeg")
    assert proposal.subtotal is None
    assert proposal.tax is None
    assert proposal.total is None
    assert proposal.lines[0].printed_line_total is None


@pytest.mark.parametrize("change", [
    {"tax": "$13.00"}, {"total": "113.001"},
    {"purchase_date": "11/14/2026"}, {"purchase_date": "2026-02-30"},
    {"lines": [dict(description="Shoe", style_code=None, size=None,
                    quantity=0, printed_line_total="100.00")]},
    {"currency": "CA$"},
    {"currency": "USD"},
])
def test_unclear_or_invalid_values_fail_closed(change):
    service, _ = extractor(printed_receipt(**change))
    with pytest.raises(ReceiptExtractionError, match="manual review"):
        service.extract(PHOTO, mime_type="image/jpeg")


def test_provider_failure_and_refusal_do_not_expose_raw_text():
    secret = "sk-sensitive-provider-message"
    service, _ = extractor(RuntimeError(secret))
    with pytest.raises(ReceiptExtractionError) as exc:
        service.extract(PHOTO, mime_type="image/jpeg")
    assert secret not in str(exc.value)
    assert exc.value.__context__ is None
    service, _ = extractor(None)
    with pytest.raises(ReceiptExtractionError, match="manual review"):
        service.extract(PHOTO, mime_type="image/jpeg")
