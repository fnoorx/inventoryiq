"""One-page, exact-size synthetic calibration PDF. No business label data."""

from io import BytesIO

from reportlab.graphics.barcode import createBarcodeDrawing
from reportlab.lib.units import inch
from reportlab.pdfgen.canvas import Canvas


TEST_GTIN = "0012345678905"
PAGE_SIZE = (4 * inch, 6 * inch)


def build_print_test_pdf() -> bytes:
    output = BytesIO()
    pdf = Canvas(output, pagesize=PAGE_SIZE, pageCompression=1, invariant=1)
    pdf.setTitle("Inventoryiq 4x6 print calibration - TEST ONLY")
    pdf.setAuthor("Inventoryiq Phone Lab")
    pdf.setLineWidth(1)
    pdf.rect(18, 18, 252, 396)
    pdf.setFont("Helvetica-Bold", 18)
    pdf.drawString(32, 386, "TEST ONLY")
    pdf.setFont("Helvetica-Bold", 12)
    pdf.drawString(32, 366, "DO NOT SHIP")
    pdf.line(32, 350, 256, 350)
    pdf.setFont("Helvetica-Bold", 23)
    pdf.drawString(32, 322, "Ready for")
    pdf.drawString(32, 295, "the next pair.")
    pdf.setFont("Helvetica", 9)
    pdf.drawString(32, 275, "Inventoryiq Phone Lab / iPhone print calibration")

    barcode = createBarcodeDrawing("EAN13", value=TEST_GTIN[:12], barWidth=1.2,
                                   barHeight=58, humanReadable=True, fontSize=10)
    barcode.drawOn(pdf, (PAGE_SIZE[0] - barcode.width) / 2, 185)
    pdf.setFont("Helvetica-Bold", 10)
    pdf.drawString(32, 158, "Scan the printed barcode back into the app.")
    pdf.setFont("Helvetica", 9)
    pdf.drawString(32, 143, f"Expected digits: {TEST_GTIN}")
    pdf.drawString(32, 130, "Paper: 4 x 6 inches. Print at actual size.")

    # End-cap centres are exactly 72 points (one inch) apart.
    pdf.setLineWidth(1)
    pdf.line(32, 108, 104, 108)
    pdf.line(32, 104, 32, 112)
    pdf.line(104, 104, 104, 112)
    pdf.drawString(32, 92, "Reference line: 1 inch / 25.4 mm")
    pdf.line(32, 78, 256, 78)
    pdf.setFont("Helvetica", 8)
    pdf.drawString(32, 61, "Page: 4 x 6 in / 101.6 x 152.4 mm")
    pdf.drawString(32, 47, "No postage. No carrier, StockX or inventory record.")
    pdf.showPage()
    pdf.save()
    return output.getvalue()
