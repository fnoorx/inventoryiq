"""Extract existing phone references without inventing or merging identities."""
import json


def saved_phone_references(batches, units):
    """Validate every referenced ID and existing value before changes."""
    unit_references = dict(units)
    references = {}
    for payload_json, inventory_ids_json in batches:
        try:
            payload, ids = json.loads(payload_json), json.loads(inventory_ids_json)
        except (TypeError, ValueError) as exc:
            raise ValueError("Invalid phone purchase reference metadata") from exc
        if not isinstance(payload, dict):
            raise ValueError("Invalid phone purchase reference metadata")
        reference = payload.get("receipt_reference", "")
        if not isinstance(reference, str) or not isinstance(ids, list) or any(not isinstance(i, str) for i in ids):
            raise ValueError("Invalid phone purchase reference metadata")
        if not reference:
            continue
        if not reference.strip() or not ids or any(not i or i != i.strip() for i in ids) or len(ids) != len(set(ids)):
            raise ValueError("Ambiguous phone purchase reference metadata")
        for inventory_id in ids:
            if inventory_id not in unit_references:
                raise ValueError("Phone purchase reference points to a missing inventory ID")
            if unit_references[inventory_id] not in (None, "", reference):
                raise ValueError("Conflicting existing inventory receipt reference")
            if inventory_id in references and references[inventory_id] != reference:
                raise ValueError("Conflicting phone purchase references")
            references[inventory_id] = reference
    return tuple(references.items())
