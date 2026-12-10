"""Regression coverage for clearly marked fill lines, using synthetic PDFs."""
import datetime
import pathlib
import sys
import tempfile
from unittest.mock import patch

from pypdf import PdfReader
from reportlab.pdfbase import pdfmetrics

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import document_signer_mcp as ds

with tempfile.TemporaryDirectory() as tmp:
    root = pathlib.Path(tmp)
    original = ds._render_overlay
    committed = []

    def capture(w, h, ops):
        committed.extend(ops)
        return original(w, h, ops)

    def draft(tag, sig, date):
        src = root / f"{tag}.pdf"
        ds.create_pdf(f"# Synthetic form\n\nSignature: {sig}\n\nDate: {date}", str(src))
        return src

    def sign(src, name, **kwargs):
        committed.clear()
        return ds.sign_pdf(str(src), str(src.with_suffix(".signed.pdf")), name=name,
                           anchor="Signature:", add_date=True, add_summary_page=False,
                           **kwargs)

    with patch.object(ds, "_date_in_tz", return_value=datetime.date(2026, 12, 10)), \
            patch.object(ds, "_render_overlay", side_effect=capture):
        src = draft("bounded", "_" * 22, "_" * 13)
        sign(src, "Claude Test")
        page = PdfReader(src).pages[0]
        sig = ds._find_anchor_matches(page, "Signature:")[0]
        date = ds._find_anchor_matches(page, "Date:")[0]
        ss, dd = committed
        assert 12 <= ss["font_size"] < ds._typed_font_size()
        assert ss["px"] + 4 + ds._typed_text_width(ss["name"], ss["font_size"]) <= sig["fill_end_x"] + .01
        assert dd["text"] == "10 Dec 2026" and dd["size"] >= 9
        assert dd["x"] + pdfmetrics.stringWidth(dd["text"], "Helvetica", dd["size"]) <= date["fill_end_x"]
        assert "10 Dec 2026" in PdfReader(src.with_suffix(".signed.pdf")).pages[0].extract_text()

        for explicit in (False, True):
            short = draft(f"narrow-{explicit}", "_" * 32, "_" * 3)
            try:
                sign(short, "Claude Test", **({"date_anchor": "Date:"} if explicit else {}))
            except ValueError as err:
                assert "cannot fit legibly" in str(err) and "Nothing was signed" in str(err)
            else:
                raise AssertionError("narrow date should stop before signing")
            assert not short.with_suffix(".signed.pdf").exists()

        short = draft("narrow-signature", "_" * 3, "_" * 32)
        try:
            sign(short, "A Long Synthetic Signer Name")
        except ValueError as err:
            assert "Nothing was signed" in str(err)
        else:
            raise AssertionError("narrow signature should stop before signing")
        assert not short.with_suffix(".signed.pdf").exists()

        roomy = draft("roomy", "_" * 39, "_" * 32)
        sign(roomy, "Claude Test", date_anchor="Date:")
        assert committed[0]["font_size"] == ds._typed_font_size()
        assert committed[1]["text"] == "10 December 2026" and committed[1]["size"] == 11

        punctuation = draft("punctuation", "--- see note", "")
        assert ds._find_anchor_matches(PdfReader(punctuation).pages[0], "Signature:")[0]["fill_end_x"] is None
print("Fill line fits, date fallback, and atomic refusal passed.")
