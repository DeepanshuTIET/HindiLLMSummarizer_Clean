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
from collections import Counter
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
# Target summary size in words; matches the labels in templates/summarizer.html
LENGTH_WORDS = {"short": 50, "medium": 100, "long": 200}
T5_MIN_WORDS = 1000      # English texts at least this long go through T5
T5_CHUNK_TOKENS = 450    # leaves room for the "summarize: " prefix inside T5's 512-token window

# Helvetica (PDF core font) is latin-1 only; map common Unicode punctuation first
_LATIN1_MAP = str.maketrans({
    "‘": "'", "’": "'", "“": '"', "”": '"',
    "–": "-", "—": "--", "…": "...",
})

# ponytail: fixed abbreviation list, not a trained sentence tokenizer. Add nltk punkt if real inputs still mis-split.
_ABBREVIATIONS = {
    "mr", "mrs", "ms", "dr", "prof", "st", "jr", "sr", "vs", "etc", "e.g", "i.e", "u.s", "u.k", "u.n",
    "inc", "ltd", "co", "corp", "no", "approx", "fig", "mt", "gen", "gov", "sen", "rep", "dept", "est", "vol",
    "jan", "feb", "mar", "apr", "jun", "jul", "aug", "sep", "sept", "oct", "nov", "dec",
}
# A sentence ends at . ! ? or । (optionally followed by a closing quote/bracket) and then whitespace.
# Periods inside 3.5, example.com or v2.0.1 have no whitespace after them, so they never split.
_SENTENCE_END = re.compile(r"(?:(?<=[.!?।])|(?<=[.!?।][\"'”’)\]]))\s+")
_ENDS_SENTENCE = (".", "!", "?", "।", '"', "'", "”", "’", ")")
_MAX_SENTENCE_WORDS = 80   # longer "sentences" (unpunctuated transcripts) are cut into windows
_WINDOW_WORDS = 25
_PUNCT = "\"'“”‘’()[]{}.,;:!?।-–—…"
_STOPWORDS = set(
    "a an the and or but if of to in on at by for with from as is are was were be been being it its this that "
    "these those he she they we you i his her their our your not no so do does did has have had will would can "
    "could should may might than then there here which who whom what when where why how all any some such into "
    "about over after before also just more most other only very said says it's".split()
) | set("और का की के है हैं में से को पर यह वह ये वे एक भी तो था थी थे ने कि जो इस उस इन उन लिए नहीं हो होता होती किया कर गया रहा ही तक साथ बहुत".split())


def _latin1(text: str) -> str:
    return text.translate(_LATIN1_MAP).encode("latin-1", "replace").decode("latin-1")


def _temp_path(suffix: str) -> str:
    """Create a closed temp file and return its path (caller deletes it)."""
    fd, path = tempfile.mkstemp(suffix=suffix)
    os.close(fd)
    return path


def _normalize(text: str) -> str:
    """Undo hard line wraps (PDFs, captions) while keeping paragraph breaks."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"([a-z])-\n[ \t]*([a-z])", r"\1\2", text)  # "exam-\nple" -> "example"
    text = re.sub(r"\n[ \t]*\n\s*", "\n\n", text)
    text = re.sub(r"(?<!\n)\n(?!\n)", " ", text)
    return re.sub(r"[ \t]+", " ", text).strip()


def _not_a_boundary(prev: str, nxt: str) -> bool:
    """True when the split between prev and nxt was not a real sentence boundary."""
    last_word = prev.split()[-1]
    return (
        last_word.rstrip(".").lower() in _ABBREVIATIONS
        or re.fullmatch(r"[A-Z]\.", last_word) is not None  # initials: "J. K. Rowling"
        or nxt[0].islower()  # '"Why?" she asked.' / 'e.g. solar'
    )


def _merge(pieces: list, should_merge) -> list:
    merged = []
    for piece in pieces:
        if merged and should_merge(merged[-1], piece):
            merged[-1] += " " + piece
        else:
            merged.append(piece)
    return merged


def _split_sentences(text: str) -> list:
    """Split English/Hindi text into sentences without breaking decimals, URLs or abbreviations."""
    sentences = []
    for para in _normalize(text).split("\n\n"):
        pieces = [p for p in _SENTENCE_END.split(para.strip()) if p]
        merged = _merge(pieces, _not_a_boundary)
        # Never drop short fragments ("Yes."): attach them to the previous sentence
        merged = _merge(merged, lambda prev, nxt: len(nxt.split()) < 3)
        for sentence in merged:
            words = sentence.split()
            if len(words) <= _MAX_SENTENCE_WORDS:
                sentences.append(sentence)
            else:  # unpunctuated text (e.g. YouTube captions): fixed word windows
                sentences.extend(" ".join(words[i:i + _WINDOW_WORDS]) for i in range(0, len(words), _WINDOW_WORDS))
    return sentences


def _content_words(sentence: str) -> list:
    words = (w.strip(_PUNCT).lower() for w in sentence.split())
    return [w for w in words if len(w) > 1 and w not in _STOPWORDS]


def _rank_sentences(sentences: list) -> list:
    """Sentence indexes, best first: content-word frequency plus a small bonus for coming early."""
    freq = Counter(w for s in sentences for w in _content_words(s))
    top = max(freq.values(), default=1)
    n = len(sentences)

    def score(i: int) -> float:
        words = _content_words(sentences[i])
        density = sum(freq[w] for w in words) / top / (len(words) + 1) if words else 0.0
        return density + 0.1 * (1 - i / n) + (0.2 if i == 0 else 0.0)

    return sorted(range(n), key=score, reverse=True)


def _truncate_words(text: str, limit: int) -> str:
    """Cut text to at most `limit` words, ending at a sentence boundary when possible."""
    if len(text.split()) <= limit:
        return text
    out, count = [], 0
    for sentence in _split_sentences(text):
        n = len(sentence.split())
        if count + n > limit:
            break
        out.append(sentence)
        count += n
    return " ".join(out) if out else " ".join(text.split()[:limit]) + "..."


def _clean_generated(text: str) -> list:
    """T5 output -> tidy sentences: no space before punctuation, capitalized, unfinished tail dropped."""
    text = re.sub(r"\s+([.,;:!?])", r"\1", text).strip()
    finished = re.match(r".*[.!?]", text, re.S)
    if finished and not text.endswith(_ENDS_SENTENCE):
        text = finished.group(0)  # drop the tail cut off by max_length ("... Big Bang. the")
    # T5 often starts sentences lowercase; capitalize before splitting
    text = re.sub(r"(^|[.!?]\s+)([a-z])", lambda m: m.group(1) + m.group(2).upper(), text)
    sentences = _split_sentences(text)
    if sentences and not sentences[-1].endswith(_ENDS_SENTENCE):
        sentences[-1] += "."
    return sentences


def _is_near_duplicate(sentence: str, seen: list) -> bool:
    """True if most of the sentence's content words already appeared in one kept sentence."""
    words = set(_content_words(sentence))
    return not words or any(len(words & other) / len(words | other) >= 0.6 for other in seen)


def _looks_like_garbage(summary: str) -> bool:
    special_char_ratio = sum(1 for c in summary if c in "[(){}:,-]") / max(len(summary), 1)
    return special_char_ratio > 0.3 or len(summary.split()) < 3


def _assert_public_url(url: str) -> None:
    """Reject URLs that resolve to private/loopback/link-local addresses (SSRF guard)."""
    # ponytail: checks the initial host only; redirects / DNS rebinding can bypass it.
    # Upgrade path: fetch with requests + a custom adapter that re-checks every hop.
    host = urlparse(url).hostname
    if not host:
        raise ValueError("Invalid URL")
    try:
        infos = socket.getaddrinfo(host, None)
    except (socket.gaierror, UnicodeError):
        raise ValueError("Could not reach that website. Check the URL and try again.")
    for info in infos:
        if not ipaddress.ip_address(info[4][0]).is_global:
            raise ValueError("URL points to a private or local address and cannot be summarized")


def _set_hindi_font(run, size: int) -> None:
    run.font.name = "Mangal"
    run.font.size = Pt(size)
    # Devanagari is a complex script: Word uses the w:cs font, not w:ascii
    run._element.get_or_add_rPr().get_or_add_rFonts().set(qn("w:cs"), "Mangal")


def _result(summary: str, word_count: int, start_time: float, method: str) -> Dict[str, Any]:
    summary_words = len(summary.split())
    return {
        "summary": summary,
        "original_length": word_count,
        "summary_length": summary_words,
        "compression_ratio": round(summary_words / word_count, 2) if word_count else 0.0,
        "processing_time": round(time.time() - start_time, 2),
        "method": method,
    }


class SummarizerService:
    def __init__(self):
        self.tokenizer = None
        self.model = None
        self.model_loaded = False
        self.load_failed = False  # don't retry a failed load on every request

    async def load_model(self):
        """Load the T5 model in a worker thread (once)."""
        if self.model_loaded or self.load_failed:
            return
        try:
            print("[INFO] Loading T5 model (this may take 30-60 seconds on free tier)...")
            self.tokenizer, self.model = await asyncio.to_thread(self._load_model_sync)
            self.model_loaded = True
            print("[OK] T5 model loaded successfully!")
        except Exception as e:
            self.load_failed = True
            print(f"[ERROR] Error loading model: {e}")
            print("[INFO] Falling back to extractive summarization only")

    def _load_model_sync(self):
        model_name = "t5-small"
        tokenizer = T5Tokenizer.from_pretrained(model_name, cache_dir="./model_cache")
        model = T5ForConditionalGeneration.from_pretrained(
            model_name, cache_dir="./model_cache", torch_dtype=torch.float32, low_cpu_mem_usage=True
        )
        model.eval()
        return tokenizer, model

    def _tokenize_length(self, text: str) -> int:
        """Token count for T5's input limit (1 word ~ 1 token without a tokenizer)."""
        if not self.tokenizer:
            return len(text.split())
        return len(self.tokenizer.encode(text, truncation=False))

    def _chunk_sentences(self, sentences: list, max_tokens: int = T5_CHUNK_TOKENS) -> list:
        """Pack whole sentences into chunks of at most max_tokens (a single huge sentence gets its own chunk)."""
        chunks, current, current_tokens = [], [], 0
        for sentence in sentences:
            n = self._tokenize_length(sentence)
            if current and current_tokens + n > max_tokens:
                chunks.append(" ".join(current))
                current, current_tokens = [], 0
            current.append(sentence)
            current_tokens += n
        if current:
            chunks.append(" ".join(current))
        return chunks

    def _generate(self, text: str, max_tokens: int) -> str:
        """Blocking T5 call; run it via asyncio.to_thread."""
        input_ids = self.tokenizer.encode("summarize: " + text, return_tensors="pt", truncation=True, max_length=512)
        output = self.model.generate(
            input_ids,
            max_length=max_tokens,
            min_length=max_tokens // 3,
            num_beams=4,
            no_repeat_ngram_size=3,
            length_penalty=2.0,
            early_stopping=True,
        )
        return self.tokenizer.decode(output[0], skip_special_tokens=True)

    async def _t5_summarize(self, text: str, summary_length: str) -> str:
        """Summarize each sentence-aligned chunk with T5; "" if any chunk comes back unusable."""
        limit = LENGTH_WORDS[summary_length]
        chunks = self._chunk_sentences(_split_sentences(text))
        # Each chunk gets its share of the word budget plus slack (trimmed at the end); ~1.4 tokens per word
        max_tokens = int(max(25, limit // len(chunks) + 10) * 1.4)
        sentences, seen = [], []
        for chunk in chunks:
            if len(chunk.split()) < 10:
                continue
            generated = await asyncio.to_thread(self._generate, chunk, max_tokens)
            if _looks_like_garbage(generated):
                return ""
            for sentence in _clean_generated(generated):
                if not _is_near_duplicate(sentence, seen):  # neighbouring chunks often repeat a point
                    seen.append(set(_content_words(sentence)))
                    sentences.append(sentence)
        return _truncate_words(" ".join(sentences), limit)

    async def summarize_text(self, text: str, language: Literal["hindi", "english"] = "hindi", summary_length: Literal["short", "medium", "long", "auto"] = "auto") -> Dict[str, Any]:
        """T5 for long English text; extractive (key sentences) for everything else or when T5 fails."""
        if not text or not text.strip():
            raise ValueError("Text cannot be empty")
        start_time = time.time()
        word_count = len(text.split())

        if summary_length == "auto":
            summary_length = "short" if word_count < 100 else "medium" if word_count < 500 else "long"

        if language == "english" and word_count >= T5_MIN_WORDS:
            await self.load_model()
            if self.model_loaded:
                try:
                    summary = await self._t5_summarize(text, summary_length)
                    if summary:
                        return _result(summary, word_count, start_time, "t5")
                except Exception as e:
                    print(f"[WARN] T5 summarization failed, using extractive: {e}")

        return await self._extractive_summarize(text, language, summary_length)

    async def _extractive_summarize(
        self,
        text: str,
        language: Literal["hindi", "english"],
        summary_length: Literal["short", "medium", "long"]
    ) -> Dict[str, Any]:
        """Extractive summarization: highest-scoring whole sentences, kept in original order."""
        start_time = time.time()
        word_count = len(text.split())
        sentences = list(dict.fromkeys(_split_sentences(text)))  # drop exact repeats, keep order
        if not sentences:
            raise ValueError("Text cannot be empty")

        # Never hand back (almost) the whole text: at most half of it, at least ~20 words
        target = min(LENGTH_WORDS[summary_length], max(20, word_count // 2))
        chosen, used = [], 0
        for i in _rank_sentences(sentences):
            n = len(sentences[i].split())
            if used + n <= target:
                chosen.append(i)
                used += n
            if used >= target * 0.9:
                break
        if not chosen:  # every sentence is longer than the target: take the best one whole
            chosen = _rank_sentences(sentences)[:1]

        summary = " ".join(sentences[i] for i in sorted(chosen))
        if not summary.endswith(_ENDS_SENTENCE):
            summary += "।" if language == "hindi" else "."
        return _result(summary, word_count, start_time, "extractive")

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
