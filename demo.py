"""Local barcode preview with in-memory product fixtures."""
from mobile_app.rehearsal_fakes import SYNTHETIC_GTINS, synthetic_catalogs
from mobile_app.server import create_app


def demo_app():
    catalog, _ = synthetic_catalogs()
    return create_app(catalog=catalog)


if __name__ == "__main__":
    print("Synthetic barcodes", *SYNTHETIC_GTINS.values())
    demo_app().run(host="127.0.0.1", port=8765, debug=False, use_reloader=False)
