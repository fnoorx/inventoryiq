"""Explicit isolated lifecycle hook for catalogue results and missing-PC expiry."""

from mobile_app.catalogue_bridge import CatalogueBridgeError, IsolatedCatalogueBridge


class IsolatedCatalogueDelivery:
    def __init__(self, bridge):
        if not isinstance(bridge, IsolatedCatalogueBridge):
            raise ValueError("Catalogue delivery requires the isolated test bridge.")
        self.bridge = bridge
        self.after = 0

    def tick(self):
        # Sweep first: an unavailable result queue must not leave offline-PC
        # requests pending forever. Each tick scans at most 100 saved starts.
        sweep = self.bridge.sweep_expired(after=self.after, limit=100)
        self.after = sweep["next_after"] or 0
        try:
            status = self.bridge.poll_once()
        except CatalogueBridgeError:
            status = "delivery_unavailable"
        return {"status": status, "reviewed": sweep["reviewed"]}

    def run(self, stop):
        """Run only from an explicitly enabled local owner; stop is an Event.

        One queue receive lasts at most its configured 20-second long poll.
        The short interruptible pause prevents busy retries on transport errors.
        Database failures propagate to the owner rather than acknowledging data.
        """
        while not stop.is_set():
            self.tick()
            stop.wait(1)
