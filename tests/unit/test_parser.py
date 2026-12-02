"""
tests/unit/test_parser.py
-------------------------
Unit tests for the deterministic PDF extraction logic in app/services/parser.py.

Strategy:
  - No real PDFs needed — we feed raw text strings to the internal functions.
  - Tests cover: happy path, Indian number formats, USD currency, missing fields,
    empty text, and edge cases that could cause the regex to produce wrong values.

Run with: uv run pytest tests/ -v
"""
import pytest
from decimal import Decimal
from unittest.mock import MagicMock, patch
from app.services.parser import _parse_amount, parse_financial_evidence


# ---------------------------------------------------------------------------
# _parse_amount — currency string → Decimal
# ---------------------------------------------------------------------------

class TestParseAmount:
    def test_plain_integer(self):
        assert _parse_amount("1500000") == Decimal("1500000")

    def test_with_commas_us_format(self):
        assert _parse_amount("1,500,000") == Decimal("1500000")

    def test_with_rupee_symbol(self):
        assert _parse_amount("₹1,50,000") == Decimal("150000")

    def test_with_dollar_symbol(self):
        assert _parse_amount("$50,000.00") == Decimal("50000.00")

    def test_with_decimal_places(self):
        assert _parse_amount("9,65,000.00") == Decimal("965000.00")

    def test_indian_lakh_format(self):
        # Indian number system: 15,00,000 = 1,500,000
        assert _parse_amount("15,00,000") == Decimal("1500000")

    def test_zero_amount(self):
        assert _parse_amount("0") == Decimal("0")

    def test_with_whitespace(self):
        assert _parse_amount("  1500000  ") == Decimal("1500000")

    def test_invalid_returns_none(self):
        assert _parse_amount("N/A") is None

    def test_empty_string_returns_none(self):
        assert _parse_amount("") is None

    def test_letters_only_returns_none(self):
        assert _parse_amount("ABC") is None


# ---------------------------------------------------------------------------
# parse_financial_evidence — full extraction pipeline
# ---------------------------------------------------------------------------

SAMPLE_TEXT = """
Borrower Application Data

Company Name: Apex Trading Pvt Ltd
Total Revenue: ₹15,00,000
Total Expenses: ₹8,00,000
"""

SAMPLE_TEXT_USD = """
Financial Summary
Revenue: $50,000.00
Expenses: $30,000.00
"""

SAMPLE_TEXT_NO_FIGURES = """
This document has no financial figures.
Just some narrative text about the company.
"""

SAMPLE_TEXT_REVENUE_ONLY = """
Total Revenue 5,00,000
"""


class TestParseFinancialEvidence:
    def _run(self, text: str, filename: str = "test_doc.pdf") -> dict:
        """
        Helper: patches pdfplumber.open to return `text`, then
        calls parse_financial_evidence. Tests only the regex + derivation
        logic with zero file I/O.
        """
        mock_page = MagicMock()
        mock_page.extract_text.return_value = text
        mock_pdf = MagicMock()
        mock_pdf.pages = [mock_page]
        
        mock_open = MagicMock()
        mock_open.return_value.__enter__.return_value = mock_pdf
        
        mock_pdfplumber = MagicMock()
        mock_pdfplumber.open = mock_open
        
        with patch("app.services.parser.pdfplumber", mock_pdfplumber):
            return parse_financial_evidence(filename)

    def test_returns_required_keys(self):
        result = self._run(SAMPLE_TEXT)
        assert "document_id" in result
        assert "source_file" in result
        assert "extracted_entities" in result
        assert "total_revenue" in result
        assert "total_expenses" in result
        assert "net_income" in result

    def test_document_id_is_stem(self):
        result = self._run(SAMPLE_TEXT, "my_statement.pdf")
        assert result["document_id"] == "my_statement"
        assert result["source_file"] == "my_statement.pdf"

    def test_full_text_stored_in_extracted_entities(self):
        result = self._run(SAMPLE_TEXT)
        assert "full_markdown" in result["extracted_entities"]
        assert "Apex Trading" in result["extracted_entities"]["full_markdown"]

    def test_extracts_inr_revenue(self):
        result = self._run(SAMPLE_TEXT)
        assert result["total_revenue"] == Decimal("1500000")

    def test_extracts_inr_expenses(self):
        result = self._run(SAMPLE_TEXT)
        assert result["total_expenses"] == Decimal("800000")

    def test_net_income_computed_when_both_present(self):
        result = self._run(SAMPLE_TEXT)
        assert result["net_income"] == Decimal("700000")

    def test_extracts_usd_revenue(self):
        result = self._run(SAMPLE_TEXT_USD)
        assert result["total_revenue"] == Decimal("50000.00")

    def test_extracts_usd_expenses(self):
        result = self._run(SAMPLE_TEXT_USD)
        assert result["total_expenses"] == Decimal("30000.00")

    def test_revenue_none_when_not_found(self):
        result = self._run(SAMPLE_TEXT_NO_FIGURES)
        assert result["total_revenue"] is None

    def test_expenses_none_when_not_found(self):
        result = self._run(SAMPLE_TEXT_NO_FIGURES)
        assert result["total_expenses"] is None

    def test_net_income_none_when_only_revenue_found(self):
        result = self._run(SAMPLE_TEXT_REVENUE_ONLY)
        assert result["net_income"] is None

    def test_net_income_none_when_no_figures(self):
        result = self._run(SAMPLE_TEXT_NO_FIGURES)
        assert result["net_income"] is None

    def test_result_is_decimal_not_float(self):
        result = self._run(SAMPLE_TEXT)
        assert isinstance(result["total_revenue"], Decimal)
        assert isinstance(result["total_expenses"], Decimal)
