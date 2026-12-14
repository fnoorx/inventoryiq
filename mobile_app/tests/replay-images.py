"""Read local fixtures in memory; compare full-size and phone-resized decoding."""
from pathlib import Path
import sys

import cv2
import zxingcpp

from mobile_app.server import create_app
from services.label_preprocessing import decode_oriented_image


client = create_app().test_client()
root = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("mobile_app/.local/test-images")
for path in sorted(root.iterdir()):
    if path.suffix.lower() not in {".jpg", ".jpeg", ".png", ".webp"}:
        continue
    image = decode_oriented_image(path.read_bytes())
    height, width = image.shape[:2]
    print(path.name, "pixels", width, height, "raw_formats", [str(result.format) for result in zxingcpp.read_barcodes(image)])
    for maximum in (1600, 2560, 4000):
        scale = min(1, maximum / max(width, height))
        resized = cv2.resize(image, (round(width * scale), round(height * scale)))
        data = cv2.imencode(".jpg", resized, [cv2.IMWRITE_JPEG_QUALITY, 90])[1].tobytes()
        response = client.post("/api/decode", data=data, content_type="image/jpeg", headers={"X-Scan-Request": "1"})
        print(" ", maximum, response.status_code, response.json)
