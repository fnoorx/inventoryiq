"""Local append-only PC delivery journal; contains no tokens or provider payloads.

An incomplete claim is uncertain after restart, so it becomes unavailable rather
than repeating the market read. Exclusive file creation also makes overlapping
deliveries converge on one result. Corrupt/partial files stop processing closed.
Retention is an operator decision: this module never removes journal files.
"""

import os
from pathlib import Path

from mobile_app.catalogue_bridge import (
    CatalogueBridgeError, encode, parse_request, parse_result, result_message,
)


class CatalogueJournal:
    def __init__(self, directory):
        self.directory = Path(directory).resolve()
        self.directory.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _create(path, body):
        try:
            with path.open("x", encoding="utf-8") as stream:
                stream.write(body)
                stream.flush()
                os.fsync(stream.fileno())
            return True
        except FileExistsError:
            return False

    def claim(self, request, *, now):
        """Return None for a new claim, or its sole durable terminal body."""
        try:
            request = parse_request(request, now=now)
            request_body = encode(request)
            claim_path = self.directory / (request["request_id"] + ".request.json")
            if self._create(claim_path, request_body):
                return None
            if claim_path.read_text(encoding="utf-8") != request_body:
                raise ValueError
            result_path = self.directory / (request["request_id"] + ".result.json")
            if not result_path.exists():
                # The prior process may have died during its GET or before
                # result publication. Never issue a second check for this ID.
                return self.finish(request, result_message(request, status="unavailable", now=now), now=now)
            body = result_path.read_text(encoding="utf-8")
            parse_result(body, expected_request=request, now=now)
            return body
        except (OSError, ValueError):
            raise CatalogueBridgeError("Catalogue local journal needs review; no check was repeated.") from None

    def finish(self, request, result, *, now):
        try:
            body = encode(result)
            parse_result(body, expected_request=request, now=now)
            path = self.directory / (request["request_id"] + ".result.json")
            self._create(path, body)
            saved = path.read_text(encoding="utf-8")
            parse_result(saved, expected_request=request, now=now)
            return saved
        except (OSError, ValueError):
            raise CatalogueBridgeError("Catalogue local result could not be saved; request remains unacknowledged.") from None
