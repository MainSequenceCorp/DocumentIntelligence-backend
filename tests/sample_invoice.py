"""Generate the non-sensitive, nine-page acceptance fixture without network access."""

import io
import sys
from pathlib import Path

from reportlab.pdfgen.canvas import Canvas


def invoice() -> bytes:
    stream = io.BytesIO()
    c = Canvas(stream, pagesize=(612, 792), invariant=1, pageCompression=1)
    c.setTitle("Field services / Synthetic invoice")
    ink, muted, accent = "#172D40", "#495F72", "#126456"

    def label(x, y, text, size=12, color=ink, face="Helvetica"):
        c.setFillColor(color)
        c.setFont(face, size)
        c.drawString(x, y, text)

    def rule(y):
        c.setStrokeColor("#C4D7DC")
        c.line(48, y, 564, y)

    for page in range(1, 10):
        label(48, 739, "Alder Field Services", 18, ink, "Helvetica-Bold")
        label(427, 740, "SYNTHETIC SAMPLE", 11, accent, "Helvetica-Bold")
        rule(711)
        if page == 1:
            label(48, 630, "Supplier invoice", 34, ink, "Helvetica-Bold")
            label(48, 578, "Invoice number: AFS-008461", 18)
            label(48, 544, "Issued 14 December 2026", 14, muted)
            label(48, 437, "BILL TO", 11, accent, "Helvetica-Bold")
            label(48, 405, "Juniper Test Workshop", 18)
            label(48, 330, "Field services for seven monitoring stations.", 14)
            label(48, 303, "See the service log on pages 2-8 and the balance on page 9.", 14)
        elif page < 9:
            label(48, 630, f"Station {page - 1:02d}", 32, ink, "Helvetica-Bold")
            label(48, 586, "Service log / Invoice continuation", 15, accent)
            label(48, 506, "Work completed", 16, ink, "Helvetica-Bold")
            label(48, 472, "Sensor calibration and reference measurement", 14)
            label(48, 438, f"Visit date: {page + 4} December 2026", 14)
            rule(397)
            label(48, 355, "Service charge: 120.00", 17)
        else:
            label(48, 630, "Invoice summary", 32, ink, "Helvetica-Bold")
            label(48, 580, "Seven station visits", 16, muted)
            label(48, 526, "Currency: USD", 15)
            rule(495)
            label(48, 452, "Subtotal: 840.00", 19)
            label(48, 404, "Tax: 67.20", 19)
            c.setFillColor("#E1F3EE")
            c.roundRect(48, 285, 516, 76, 8, fill=1, stroke=0)
            label(66, 313, "Total: 907.20", 24, accent, "Helvetica-Bold")
        rule(90)
        label(48, 60, "For extraction testing only. No payment is due.", 10, muted)
        label(484, 60, f"Page {page} of 9", 11, ink, "Helvetica-Bold")
        c.showPage()
    c.save()
    return stream.getvalue()


if __name__ == "__main__":
    Path(sys.argv[1]).write_bytes(invoice())
