"""
Core Summarization Service
Handles text processing, AI model integration, and export functionality
"""

import asyncio
import ipaddress
import os
import re
import socket
import tempfile
import time
from typing import Dict, Any, Literal
from pathlib import Path
from urllib.parse import urlparse

# AI Model imports
from transformers import T5Tokenizer, T5ForConditionalGeneration
import torch

# Export libraries
from fpdf import FPDF  # fpdf2 package
from docx import Document
from docx.shared import Pt
from docx.oxml.ns import qn

FONT_PATH = Path(__file__).resolve().parent.parent.parent / "fonts" / "NotoSansDevanagari-Regular.ttf"
WORD_LIMITS = {"short": 100, "medium": 200, "long": 300}

# Helvetica (PDF core font) is latin-1 only; map common Unicode punctuation first
_LATIN1_MAP = str.maketrans({
    "‘": "'", "’": "'", "“": '"', "”": '"',
    "–": "-", "—": "--", "…": "...",
})


def _latin1(text: str) -> str:
    return text.translate(_LATIN1_MAP).encode("latin-1", "replace").decode("latin-1")


def _temp_path(suffix: str) -> str:
    """Create a closed temp file and return its path (caller deletes it)."""
    fd, path = tempfile.mkstemp(suffix=suffix)
    os.close(fd)
    return path


def _truncate_words(text: str, limit: int) -> str:
    """Cut text to at most `limit` words, ending at a sentence boundary when possible."""
    if len(text.split()) <= limit:
        return text
    out, count = [], 0
    for sentence in re.split(r"(?<=[.!?।])\s+", text.replace("\n", " ")):
        n = len(sentence.split())
        if count + n > limit:
            break
        out.append(sentence)
        count += n
    return " ".join(out) if out else " ".join(text.split()[:limit]) + "..."


def _assert_public_url(url: str) -> None:
    """Reject URLs that resolve to private/loopback/link-local addresses (SSRF guard)."""
    # ponytail: checks the initial host only; redirects / DNS rebinding can bypass it.
    # Upgrade path: fetch with requests + a custom adapter that re-checks every hop.
    host = urlparse(url).hostname
    if not host:
        raise ValueError("Invalid URL")
    for info in socket.getaddrinfo(host, None):
        if not ipaddress.ip_address(info[4][0]).is_global:
            raise ValueError("URL points to a private or local address and cannot be summarized")


def _set_hindi_font(run, size: int) -> None:
    run.font.name = "Mangal"
    run.font.size = Pt(size)
    # Devanagari is a complex script: Word uses the w:cs font, not w:ascii
    run._element.get_or_add_rPr().get_or_add_rFonts().set(qn("w:cs"), "Mangal")


class SummarizerService:
    def __init__(self):
        self.tokenizer = None
        self.model = None
        self.model_loaded = False
        
    async def load_model(self):
        """Load the T5 model asynchronously - optimized for free tier"""
        if self.model_loaded:
            return
            
        try:
            print("[INFO] Loading T5 model (this may take 30-60 seconds on free tier)...")
            print("[INFO] Tip: First request after spin-down will be slower due to model loading")
            
            # Run model loading in thread pool to avoid blocking
            loop = asyncio.get_event_loop()
            self.tokenizer, self.model = await loop.run_in_executor(
                None, self._load_model_sync
            )
            self.model_loaded = True
            print("[OK] T5 model loaded successfully!")
        except Exception as e:
            print(f"[ERROR] Error loading model: {e}")
            print("[INFO] Falling back to extractive summarization only")
            self.model_loaded = False
    
    def _load_model_sync(self):
        """Synchronous model loading - optimized for free tier"""
        model_name = "t5-small"
        
        # Optimize for free tier memory constraints
        tokenizer = T5Tokenizer.from_pretrained(
            model_name,
            cache_dir="./model_cache",
            local_files_only=False
        )
        
        model = T5ForConditionalGeneration.from_pretrained(
            model_name,
            cache_dir="./model_cache",
            local_files_only=False,
            torch_dtype=torch.float32,  # Use float32 instead of float16 for compatibility
            low_cpu_mem_usage=True
        )
        
        # Set model to evaluation mode and optimize memory
        model.eval()
        model.config.use_cache = False
        
        return tokenizer, model
    
    def _tokenize_length(self, text: str) -> int:
        """Count the number of tokens in a text for T5 tokenizer limit check."""
        if not self.tokenizer:
            # Fallback guess: 1 word = 1 token
            return len(text.split())
        return len(self.tokenizer.encode(text, truncation=False))

    def _split_into_chunks(self, text: str, max_tokens: int = 512) -> list:
        """Splits text into chunks each <= max_tokens for T5 input limit."""
        if not self.tokenizer:
            # Fallback: naive split by word count
            words = text.split()
            return [" ".join(words[i:i+max_tokens]) for i in range(0, len(words), max_tokens)]
        tokens = self.tokenizer.encode(text, truncation=False)
        chunks = [tokens[i:i+max_tokens] for i in range(0, len(tokens), max_tokens)]
        return [self.tokenizer.decode(chunk, skip_special_tokens=True) for chunk in chunks]

    async def summarize_text(self, text: str, language: Literal["hindi", "english"] = "hindi", summary_length: Literal["short", "medium", "long", "auto"] = "auto") -> Dict[str, Any]:
        """Summarize text using AI model; universal chunking/truncation for huge inputs."""
        if not text or not text.strip():
            raise ValueError("Text cannot be empty")
        try:
            start_time = time.time()

            # Handle auto summary length
            if summary_length == "auto":
                word_count = len(text.split())
                if word_count < 100:
                    summary_length = "short"
                elif word_count < 500:
                    summary_length = "medium"
                else:
                    summary_length = "long"
            
            # For Hindi, prefer extractive summarization (T5-small not reliable for Hindi)
            # For small texts, use extractive directly (works better for short/medium inputs)
            word_count = len(text.split())
            if word_count < 1000 or language == "hindi":  # For smaller texts OR Hindi, extractive is more reliable
                return await self._extractive_summarize(text, language, summary_length)
            
            # For large English texts only, use chunking + neural model
            await self.load_model()
            max_tokens = 512
            
            # Determine max summary length per chunk based on summary_length
            if summary_length == "short":
                chunk_max_summary = 50
            elif summary_length == "medium":
                chunk_max_summary = 100
            else:  # long
                chunk_max_summary = 200
            
            chunks = self._split_into_chunks(text, max_tokens=max_tokens)
            summary_chunks = []
            
            for ch in chunks:
                # Skip if chunk too small
                if self._tokenize_length(ch) < 10:
                    continue
                
                # Get summary for chunk
                if self.model_loaded:
                    # Use neural model (only for English)
                    prompt = "summarize: " + ch
                    input_ids = self.tokenizer.encode(prompt, return_tensors="pt", truncation=True, max_length=max_tokens)
                    summary_ids = self.model.generate(input_ids, max_length=chunk_max_summary, num_beams=4, early_stopping=True)
                    summary = self.tokenizer.decode(summary_ids[0], skip_special_tokens=True)
                    # Remove the prompt prefix if present
                    if summary.startswith("summarize: "):
                        summary = summary.replace("summarize: ", "", 1)
                    # Validate model output - if it looks like garbage (too many special chars/numbers), use extractive
                    special_char_ratio = sum(1 for c in summary if c in '[(){}:,-]') / max(len(summary), 1)
                    if special_char_ratio > 0.3 or len(summary.split()) < 3:  # Too many special chars or too short
                        summary_result = await self._extractive_summarize(ch, language, summary_length)
                        summary = summary_result['summary']
                else:
                    # Fallback to extractive - use summary_length parameter!
                    summary_result = await self._extractive_summarize(ch, language, summary_length)
                    summary = summary_result['summary']
                
                if summary and summary.strip():
                    summary_chunks.append(summary.strip())
            
            # Combine summaries - if too many chunks, limit final length
            if len(summary_chunks) > 1:
                summary = _truncate_words("\n".join(summary_chunks), WORD_LIMITS[summary_length])
            elif summary_chunks:
                summary = summary_chunks[0]
            else:
                # Fallback to extractive if all chunks failed
                return await self._extractive_summarize(text, language, summary_length)
            
            processing_time = time.time() - start_time
            summary_words = len(summary.split())
            
            return {
                "summary": summary,
                "original_length": word_count,
                "summary_length": summary_words,
                "compression_ratio": round(summary_words / word_count, 2) if word_count else 0.0,
                "processing_time": round(processing_time, 2),
                "method": "t5" if self.model_loaded else "extractive"
            }
        except Exception as e:
            print(f"Error in summarize_text (universal chunking): {e}")
            # Fallback to extractive on any error
            try:
                return await self._extractive_summarize(text, language, summary_length if summary_length != "auto" else "medium")
            except:
                raise Exception(f"Failed to summarize text: {str(e)}")
    
    async def _extractive_summarize(
        self, 
        text: str, 
        language: Literal["hindi", "english"],
        summary_length: Literal["short", "medium", "long"]
    ) -> Dict[str, Any]:
        """Extractive summarization: leading sentences up to a target word count."""
        start_time = time.time()
        default_end = "।" if language == "hindi" else "."

        # Split on English and Hindi sentence endings, keeping the punctuation
        parts = re.split(r"([.!?।]+)", text)
        sentences = []
        for i in range(0, len(parts), 2):
            sentence = parts[i].strip()
            if len(sentence) > 10:
                sentences.append((sentence, parts[i + 1] if i + 1 < len(parts) else default_end))

        word_count = len(text.split())

        if summary_length == "short":
            target_words = min(50, max(20, word_count // 8))
        elif summary_length == "medium":
            target_words = min(100, max(40, word_count // 5))
        else:  # long
            target_words = min(200, max(80, word_count // 3))

        # Select sentences to reach target word count
        summary_sentences = []
        current_words = 0
        for sentence, end in sentences:
            sentence_words = len(sentence.split())
            if current_words + sentence_words <= target_words:
                summary_sentences.append(sentence + end)
                current_words += sentence_words
            else:
                # Add partial sentence if we're under 70% of target
                if current_words < target_words * 0.7:
                    remaining_words = target_words - current_words
                    summary_sentences.append(" ".join(sentence.split()[:remaining_words]) + "...")
                break

        if not summary_sentences:
            summary_sentences = [sentences[0][0] + sentences[0][1]] if sentences else [text.strip()[:100] + "..."]

        summary = " ".join(summary_sentences).strip()
        if not summary.endswith((".", "!", "?", "।")):
            summary += default_end

        summary_words = len(summary.split())
        return {
            "summary": summary,
            "original_length": word_count,
            "summary_length": summary_words,
            "compression_ratio": round(summary_words / word_count, 2) if word_count else 0.0,
            "processing_time": round(time.time() - start_time, 2),
            "method": "extractive"
        }

    async def summarize_url(
        self, 
        url: str, 
        language: Literal["hindi", "english"] = "hindi",
        summary_length: Literal["short", "medium", "long", "auto"] = "auto"
    ) -> Dict[str, Any]:
        """Extract and summarize content from URL"""
        if not url or not url.strip():
            raise ValueError("URL cannot be empty")
        url = url.strip()
        if not url.startswith(("http://", "https://")):
            url = "https://" + url
        _assert_public_url(url)

        from newspaper import Article

        try:
            article = Article(url, language="hi" if language == "hindi" else "en")
            article.download()
            article.parse()
        except Exception as e:
            raise ValueError(f"Could not fetch the URL: {e}")

        text = article.text.strip()
        if not text:
            raise ValueError("No content extracted from URL. The website might not be accessible or doesn't contain readable text.")

        result = await self.summarize_text(text, language, summary_length)
        result["title"] = article.title or "Untitled Article"
        result["url"] = url
        return result

    async def export_pdf(
        self, 
        summary: str, 
        title: str = "Summary",
        language: Literal["hindi", "english"] = "hindi"
    ) -> str:
        """Export summary as PDF; Hindi uses Noto Sans Devanagari with text shaping."""
        pdf = FPDF()
        pdf.add_page()
        if language == "hindi":
            if not FONT_PATH.exists():
                raise FileNotFoundError(f"Hindi font not found: {FONT_PATH}")
            pdf.add_font("Noto", "", str(FONT_PATH))
            pdf.add_font("Noto", "B", str(FONT_PATH))
            pdf.set_text_shaping(True)  # correct matra/conjunct placement (needs uharfbuzz)
            font = "Noto"
        else:
            font = "Helvetica"
            title, summary = _latin1(title), _latin1(summary)

        pdf.set_font(font, "B", 16)
        pdf.multi_cell(0, 10, title, align="C", new_x="LMARGIN", new_y="NEXT")
        pdf.ln(10)
        pdf.set_font(font, "", 12)
        for line in summary.splitlines():
            if line.strip():
                pdf.multi_cell(0, 8, line.strip(), new_x="LMARGIN", new_y="NEXT")
                pdf.ln(2)
            else:
                pdf.ln(4)

        pdf.ln(20)
        pdf.set_font("Helvetica", "I", 8)
        pdf.cell(0, 10, f"Generated by MultiLanguage AI Text Summarizer - {time.strftime('%Y-%m-%d %H:%M')}", align="C")

        path = _temp_path(".pdf")
        pdf.output(path)
        return path

    async def export_word(
        self, 
        summary: str, 
        title: str = "Summary",
        language: Literal["hindi", "english"] = "hindi"
    ) -> str:
        """Export summary as Word document with Hindi (complex script) font support"""
        doc = Document()
        heading = doc.add_heading(title, 0)
        body = doc.add_paragraph(summary)
        if language == "hindi":
            for para, size in ((heading, 16), (body, 12)):
                for run in para.runs:
                    _set_hindi_font(run, size)

        doc.add_paragraph("\n\nGenerated by MultiLanguage AI Text Summarizer")
        doc.add_paragraph(f"Date: {time.strftime('%Y-%m-%d %H:%M')}")

        path = _temp_path(".docx")
        doc.save(path)
        return path

    async def export_markdown(
        self, 
        summary: str, 
        title: str = "Summary",
        language: Literal["hindi", "english"] = "hindi"
    ) -> str:
        """Export summary as Markdown"""
        content = f"""# {title}

{summary}

---

*Generated by MultiLanguage AI Text Summarizer*  
*Date: {time.strftime('%Y-%m-%d %H:%M')}*
"""
        path = _temp_path(".md")
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
        return path
