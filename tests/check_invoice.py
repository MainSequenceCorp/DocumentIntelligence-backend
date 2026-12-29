"""Offline acceptance check for a completed synthetic run. Makes no model calls."""

import sys
from pathlib import Path

from src.document_intelligence.native_pdf import evidence, read_result

EXPECTED = {
    "document_number": ("AFS-008461", 1),
    "currency": ("USD", 9),
    "subtotal": ("840.00", 9),
    "tax": ("67.20", 9),
    "total": ("907.20", 9),
}


def check_invoice(pdf: Path, run_dir: Path):
    result = read_result(run_dir)
    assert result["schema_version"] == "document-result@v1"
    assert result["page_count"] == 9
    assert result["warning_codes"] == []
    (segment,) = result["segments"]
    assert segment["classification"] == "supplier_invoice"
    assert segment["pages"] == list(range(1, 10))
    assert set(segment["fields"]) == set(EXPECTED)
    for name, (value, page) in EXPECTED.items():
        field = segment["fields"][name]
        (citation,) = field["citations"]
        assert field["value"] == value, name
        assert citation["page"] == page, name
        assert value in evidence(pdf, run_dir, citation["citation_uid"]), name
    assert "invoice" in evidence(pdf, run_dir, segment["citations"][0]["citation_uid"]).lower()


if __name__ == "__main__":
    check_invoice(Path(sys.argv[1]), Path(sys.argv[2]))
    print("Verified 9 pages, 1 invoice, 5 values and 6 citations.")
