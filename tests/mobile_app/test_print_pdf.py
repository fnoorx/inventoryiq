from io import BytesIO
from pathlib import Path
import shutil
import subprocess

import cv2
import pytest
import zxingcpp

from mobile_app.print_pdf import TEST_GTIN, build_print_test_pdf
from mobile_app.server import create_app


def test_pdf_is_one_exact_4x6_page_and_clearly_not_postage():
    pypdf = pytest.importorskip("pypdf")
    reader = pypdf.PdfReader(BytesIO(build_print_test_pdf()))
    assert len(reader.pages) == 1
    page = reader.pages[0]
    assert float(page.mediabox.width) == 288 and float(page.mediabox.height) == 432
    text = page.extract_text()
    assert all(value in text for value in ("TEST ONLY", "DO NOT SHIP", TEST_GTIN, "25.4 mm", "No postage"))
    # PDF uses 72 points per inch: verify the visible horizontal ruler is 72pt.
    content = page.get_contents().get_data()
    assert b"32 108 m 104 108 l" in content
    assert "/Annots" not in page


def test_pdf_download_is_in_memory_attachment_and_page_explains_bluetooth_workflow(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    client = create_app().test_client()
    before = set(tmp_path.iterdir())
    response = client.get("/print-test.pdf")
    assert response.status_code == 200 and response.mimetype == "application/pdf"
    assert response.data.startswith(b"%PDF-")
    assert 'attachment; filename=inventoryiq-4x6-print-test.pdf' == response.headers["Content-Disposition"]
    assert response.headers["Cache-Control"] == "no-store"
    assert set(tmp_path.iterdir()) == before
    page = client.get("/print-test").data
    assert b"your printing app" in page and b'href="/print-test.pdf"' in page


def test_pdf_barcode_decodes_after_rendering_at_printer_203_dpi(tmp_path):
    renderer = shutil.which("pdftoppm")
    if not renderer:
        pytest.skip("Poppler is required for physical-resolution barcode verification")
    pdf = tmp_path / "print.pdf"
    pdf.write_bytes(build_print_test_pdf())
    prefix = tmp_path / "print"
    subprocess.run([renderer, "-r", "203", "-singlefile", "-png", str(pdf), str(prefix)],
                   capture_output=True, check=True, timeout=20)
    image = cv2.imread(str(Path(str(prefix) + ".png")))
    assert image.shape[:2] == (1218, 812)
    assert TEST_GTIN in {value.text for value in zxingcpp.read_barcodes(image)}
