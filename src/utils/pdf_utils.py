"""
PDF Processing Utilities
Text extraction with PyMuPDF, falling back to PyPDF2
"""

import fitz  # PyMuPDF
import PyPDF2

MAX_PAGES = 15


class PDFProcessor:
    def __init__(self):
        self.max_pages = MAX_PAGES  # pages beyond this are ignored

    async def extract_text(self, pdf_path: str) -> str:
        """Extract text from the first `max_pages` pages; returns "" when nothing readable."""
        for extract in (self._extract_with_pymupdf, self._extract_with_pypdf2):
            text = extract(pdf_path)
            if len(text.strip()) > 50:
                return text
        return text.strip()

    def _extract_with_pymupdf(self, pdf_path: str) -> str:
        try:
            with fitz.open(pdf_path) as doc:
                return "\n".join(doc.load_page(i).get_text() for i in range(min(len(doc), self.max_pages)))
        except Exception as e:
            print(f"PyMuPDF extraction failed: {e}")
            return ""

    def _extract_with_pypdf2(self, pdf_path: str) -> str:
        try:
            with open(pdf_path, "rb") as file:
                pages = PyPDF2.PdfReader(file).pages[: self.max_pages]
                return "\n".join(page.extract_text() or "" for page in pages)
        except Exception as e:
            print(f"PyPDF2 extraction failed: {e}")
            return ""
