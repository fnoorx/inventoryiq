"""Read-only permanent inventory identity routes; no provider lookups."""
from flask import jsonify, request, render_template

from mobile_app.stock import validate_inventory_id


def register_inventory_detail(app, *, browser, inventory_mode):
    @app.get("/stock/<inventory_id>")
    def inventory_detail_page(inventory_id):
        try:
            validate_inventory_id(inventory_id)
        except ValueError:
            return "Use an exact inventory ID. Return to /stock to search.", 400
        return render_template("inventory-detail.html", current_section="inventory")

    @app.get("/api/stock/<inventory_id>")
    def inventory_detail_read(inventory_id):
        if request.args:
            return jsonify(error="Inventory detail takes one exact inventory ID and no search parameters."), 400
        try:
            validate_inventory_id(inventory_id)
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        if browser is None:
            return jsonify(error="No inventory connection is configured on this server."), 503
        try:
            unit = browser.detail(inventory_id)
        except Exception as exc:
            app.logger.warning("Inventory detail read failed (%s)", type(exc).__name__)
            return jsonify(error="Could not read this inventory unit. No records were changed; retry shortly."), 503
        if unit is None:
            return jsonify(error="No inventory unit has this exact ID."), 404
        return jsonify(unit=unit, mode=inventory_mode, read_only=True)
