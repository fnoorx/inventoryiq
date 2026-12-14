"""Production composition for the app's catalogue style check.

The bridge is built only when both catalogue queue URLs are configured and
valid; a missing or partial setting leaves catalogue checks unavailable (the
routes report it, and the Research control stays hidden). The poller reuses the
FEED poller loop: sweep saved requests whose deadline passed, then read one
result message. Nothing runs at import and nothing here writes inventory,
prices, Sheets, listings or StockX; the bridge stores only Activity events.
"""

from __future__ import annotations

import logging
import os

from mobile_app.catalogue_bridge import BusinessCatalogueBridge, queue_urls
from mobile_app.feed_runtime import FeedScanPoller, _sqs_clients


REQUEST_QUEUE_ENV = "PHONE_CATALOGUE_REQUEST_QUEUE_URL"
RESULT_QUEUE_ENV = "PHONE_CATALOGUE_RESULT_QUEUE_URL"
_log = logging.getLogger(__name__)


def configured_catalogue_bridge(engine, *, environment=None, client_factory=None, now=None):
    """Return the real bridge, or None (catalogue checks unavailable) unless both queues are named validly."""
    environment = os.environ if environment is None else environment
    request_url = (environment.get(REQUEST_QUEUE_ENV) or "").strip()
    result_url = (environment.get(RESULT_QUEUE_ENV) or "").strip()
    if not request_url and not result_url:
        return None
    if not request_url or not result_url:
        _log.warning("Catalogue checks are disabled: set both %s and %s, or neither.",
                     REQUEST_QUEUE_ENV, RESULT_QUEUE_ENV)
        return None
    try:
        queue_urls(request_url, result_url)
    except ValueError:
        _log.warning("Catalogue checks are disabled: the configured queue URLs are not valid regional queues.")
        return None
    client = (client_factory or _sqs_clients)()
    return BusinessCatalogueBridge(engine=engine, client=client, request_url=request_url,
                                   result_url=result_url, now=now)


class CatalogueDeliveryPoller(FeedScanPoller):
    """Keep calling ``bridge.sweep()`` and ``bridge.poll_once()`` until closed."""

    bridge_type = BusinessCatalogueBridge
    thread_name = "inventoryiq-catalogue-poll"
