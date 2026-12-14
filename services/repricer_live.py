"""Guarded, single-listing StockX price decreases after a completed shadow decision.

The decision and a durable prepared state are committed before each PATCH. A
network error or uncertain operation is never retried automatically.
"""

from dataclasses import dataclass, replace
from datetime import datetime, timezone
from decimal import Decimal
import time

from services.repricer_fees import min_ask
from services.repricer_target import PROPOSE, WOULD_LOWER, decide_action
from services.stockx_listing_link import LINKABLE_STATUSES
from services.stockx_selling import ACTIVE_STATUS, CURRENCY_CODE, parse_listing


@dataclass(frozen=True)
class LiveOutcome:
    inventory_id: str
    listing_id: str
    old: Decimal
    proposed: Decimal
    status: str
    note: str


def _listing_matches(raw, prior, expected_ask):
    if not isinstance(raw, dict):
        return False
    current = parse_listing(raw)
    last = raw.get("lastOperation")
    return (
        not current.problems and current.listing_id == prior.listing_id
        and current.status == ACTIVE_STATUS and current.amount == expected_ask
        and current.currency_code == CURRENCY_CODE
        and current.inventory_type == prior.inventory_type
        and current.product_id == prior.product_id and current.variant_id == prior.variant_id
        and current.style_code == prior.style_code and current.size == prior.size
        and bool(prior.updated_at) and current.updated_at == prior.updated_at
        and isinstance(last, dict) and last.get("operationStatus") == "SUCCEEDED"
    )


def _fresh_market_matches(reader, prior, decision):
    data = reader.fresh_market_data(prior.product_id, prior.variant_id)
    block = data.block_for(prior.inventory_type)
    return (
        data.product_id == prior.product_id and data.variant_id == prior.variant_id
        and data.currency_code == CURRENCY_CODE and not data.highest_bid_unreadable
        and block is not None and block.beat_us == decision.beat_us
        and (prior.inventory_type != "STANDARD" or block.lowest_ask == decision.lowest_ask)
        and data.highest_bid == decision.highest_bid
    )


def _verified_after_update(raw, prior, proposed, operation_id):
    if not isinstance(raw, dict):
        return False
    current = parse_listing(raw)
    last = raw.get("lastOperation")
    return (
        not current.problems and current.listing_id == prior.listing_id
        and current.status == ACTIVE_STATUS and current.amount == proposed
        and current.currency_code == CURRENCY_CODE
        and current.inventory_type == prior.inventory_type
        and current.product_id == prior.product_id and current.variant_id == prior.variant_id
        and not _unsettled_operation(last, operation_id)
    )


def _unsettled_operation(last, operation_id):
    return isinstance(last, dict) and (
        last.get("operationStatus") == "PENDING" or
        last.get("operationId") == operation_id and last.get("operationStatus") == "FAILED"
    )


def apply_live_prices(*, run_id, preview, reader, repository, sheet, log,
                      should_stop, now=None, sleep=time.sleep,
                      outcomes: list[LiveOutcome] | None = None) -> list[LiveOutcome]:
    """Apply only verified lower-only decisions; stop after any uncertain write."""
    from services.repricer_run import sheet_id_counts

    clock = now or (lambda: datetime.now(timezone.utc))
    sheet_rows = sheet_id_counts(sheet.get_all_values())
    if outcomes is None:
        outcomes = []
    for decision in preview.decisions:
        if decision.action != WOULD_LOWER:
            continue
        listing_id, inventory_id = decision.listing_id, decision.inventory_id
        prior = preview.listings.get(listing_id)
        prior_unit = preview.units_by_listing.get(listing_id)
        reason = should_stop()
        if reason is None:
            try:
                if (prior is None or prior_unit is None or inventory_id is None
                        or decision.current_ask is None or decision.proposed is None
                        or decision.min_ask is None or decision.proposed >= decision.current_ask):
                    reason = "The logged decision is incomplete."
                elif sheet_rows.get(inventory_id, 0) != 1:
                    reason = "The inventory ID no longer has exactly one Sheet row."
                else:
                    unit = repository.get(inventory_id)
                    if (unit is None or unit.stockx_listing_id != listing_id
                            or unit.status.strip().lower() not in LINKABLE_STATUSES
                            or unit.identity_hold or unit.repricer_blocked
                            or unit.total_cost != prior_unit.total_cost
                            or unit.floor_override != prior_unit.floor_override
                            or min_ask(unit, prior.inventory_type).ask != decision.min_ask):
                        reason = "The linked unit or its floor changed."
                if reason is None:
                    dropped = log.live_drop_today(listing_id, clock())
                    checked = decide_action(
                        replace(decision, action=PROPOSE), preview.payout_checks.get(listing_id), dropped
                    )
                    if checked.action != WOULD_LOWER:
                        reason = "The daily limit or payout check now holds this listing."
                if reason is None and not _fresh_market_matches(reader, prior, decision):
                    reason = "The seller market changed since the decision."
                if reason is None and not _listing_matches(reader.listing(listing_id), prior, decision.current_ask):
                    reason = "The live listing changed or has a pending operation."
                if reason is None:
                    reason = should_stop()
            except Exception:
                reason = "The live preflight could not be verified."
        if reason is not None:
            log.set_live_status(run_id, listing_id, None, "held", note=reason)
            outcomes.append(LiveOutcome(inventory_id, listing_id, decision.current_ask,
                                        decision.proposed, "held", reason))
            continue

        if apply_prepared_price(run_id=run_id, listing_id=listing_id, inventory_id=inventory_id,
                                decision=decision, prior=prior, reader=reader, log=log,
                                outcomes=outcomes, sleep=sleep):
            break
    return outcomes


def apply_prepared_price(*, run_id, listing_id, inventory_id, decision, prior, reader, log, outcomes, sleep=time.sleep):
    """Journal one reviewed price, issue at most one PATCH and verify its outcome.

    Return True when the outcome is unresolved and subsequent writes must stop.
    Caller must perform all safety checks and save the decision first.
    """
    # Once prepared is committed, any ambiguous result blocks this listing
    # until a person reviews the operation. Never send the PATCH twice.
    log.set_live_status(run_id, listing_id, None, "prepared", note="Preflight matched; PATCH may have been sent.")
    try:
        operation = reader.update_listing_once(listing_id, decision.proposed)
    except Exception:
        log.set_live_status(run_id, listing_id, "prepared", "uncertain",
                            note="Price update outcome is uncertain; manual review required.")
        outcomes.append(LiveOutcome(inventory_id, listing_id, decision.current_ask,
                                    decision.proposed, "uncertain", "Update outcome is uncertain."))
        return True
    operation_id = operation["operationId"]
    status = operation["operationStatus"]
    if status == "FAILED":
        log.set_live_status(run_id, listing_id, "prepared", "failed", operation_id=operation_id,
                            note="StockX rejected the update operation.")
        outcomes.append(LiveOutcome(inventory_id, listing_id, decision.current_ask,
                                    decision.proposed, "failed", "StockX rejected the update."))
        return False
    log.set_live_status(run_id, listing_id, "prepared", "submitted", operation_id=operation_id)
    try:
        for _ in range(5):
            if status != "PENDING":
                break
            sleep(1)
            operation = reader.listing_operation(listing_id, operation_id)
            if (operation.get("listingId") != listing_id or operation.get("operationId") != operation_id
                    or operation.get("operationType") != "UPDATE"):
                raise ValueError("Operation identity changed")
            status = operation.get("operationStatus")
            if status not in {"PENDING", "SUCCEEDED", "FAILED"}:
                raise ValueError("Operation status changed")
        if status == "FAILED":
            log.set_live_status(run_id, listing_id, "submitted", "failed",
                                note="StockX rejected the update operation.")
            outcomes.append(LiveOutcome(inventory_id, listing_id, decision.current_ask,
                                        decision.proposed, "failed", "StockX rejected the update."))
            return False
        if status == "SUCCEEDED":
            for _ in range(3):
                if _verified_after_update(reader.listing(listing_id), prior, decision.proposed, operation_id):
                    log.set_live_status(run_id, listing_id, "submitted", "confirmed",
                                        note="StockX operation and live ask verified.")
                    outcomes.append(LiveOutcome(inventory_id, listing_id, decision.current_ask,
                                                decision.proposed, "confirmed", "Live ask verified."))
                    break
                sleep(1)
            else:
                status = "PENDING"  # Final listing state did not confirm the operation.
        if status == "PENDING":
            outcomes.append(LiveOutcome(inventory_id, listing_id, decision.current_ask,
                                        decision.proposed, "submitted", "Verification pending; later writes held."))
            return True
    except Exception:
        # The submitted row and operation ID remain as the undo/review trail.
        outcomes.append(LiveOutcome(inventory_id, listing_id, decision.current_ask,
                                    decision.proposed, "submitted", "Verification unavailable; later writes held."))
        return True
    return False
