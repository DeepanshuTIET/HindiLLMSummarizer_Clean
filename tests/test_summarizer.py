"""Summary quality checks (English + Hindi). No model download: T5 is stubbed. Run: python -m pytest tests -q"""

import asyncio
import socket
import sys
from unittest import mock

for name in ("torch", "transformers"):
    try:
        __import__(name)
    except ImportError:
        sys.modules[name] = mock.MagicMock()

import pytest

from src.core import summarizer as core

run = asyncio.run
ENDINGS = core._ENDS_SENTENCE

NEWS = ("Dr. Smith of the U.S. Department of Energy said on Monday that output rose 3.5 percent in 2023. "
        "The report, published by the Inc. group, cites e.g. solar and wind growth. "
        "Mr. Jones disagreed, saying the numbers were overstated by approx. 1.2 points. "
        "Visit www.example.com or write to info@example.org for version 2.0.1 of the data. "
        'He said, "This is the end." "Why?" she asked. '
        "Analysts expect the solar trend to continue through 2025 as solar costs keep falling.")

HINDI = ("भारत एक विशाल देश है जिसकी संस्कृति बहुत पुरानी है। यहाँ अनेक भाषाएँ बोली जाती हैं और लोग मिलजुलकर रहते हैं। "
         "हिमालय पर्वत देश के उत्तर में स्थित है और इसकी सुंदरता अद्भुत है। गंगा नदी को यहाँ पवित्र माना जाता है। ")


def summarize(text, language="english", length="short"):
    return run(core.SummarizerService()._extractive_summarize(text, language, length))["summary"]


def test_splitter_keeps_abbreviations_decimals_urls_quotes():
    sentences = core._split_sentences(NEWS)
    assert sentences[0] == "Dr. Smith of the U.S. Department of Energy said on Monday that output rose 3.5 percent in 2023."
    assert "The report, published by the Inc. group, cites e.g. solar and wind growth." in sentences
    assert "Visit www.example.com or write to info@example.org for version 2.0.1 of the data." in sentences
    assert 'He said, "This is the end."' in sentences and '"Why?" she asked.' in sentences
    assert " ".join(sentences) == " ".join(NEWS.split())  # nothing dropped


def test_english_summary_is_whole_source_sentences():
    for length in ("short", "medium", "long"):
        summary = summarize(" ".join([NEWS] * 3), length=length)
        for bad in ("U. Department", "3. 5", "com for", "example. org", "2. 0", '. "', "..."):
            assert bad not in summary, (length, bad)
        sentences = core._split_sentences(summary)
        assert all(s in core._split_sentences(NEWS) for s in sentences)
        assert summary.endswith(ENDINGS)
        assert len(summary.split()) <= core.LENGTH_WORDS[length]


def test_hard_wrapped_pdf_text():
    text = ("Climate change is one of the most pressing\nissues facing humanity to-\nday. Rising global\n"
            "temperatures are causing glaciers to melt.\n\nGovernments around the world have pledged to\n"
            "reduce carbon emissions. However, progress has been slow.")
    sentences = core._split_sentences(text)
    assert sentences[0] == "Climate change is one of the most pressing issues facing humanity today."
    assert "\n" not in summarize(text)


def test_unpunctuated_transcript_is_windowed():
    words = [f"word{i}" for i in range(300)]
    sentences = core._split_sentences(" ".join(words))
    assert len(sentences) == 12 and all(len(s.split()) == 25 for s in sentences)
    summary = summarize(" ".join(words))
    assert not summary.endswith("...") and len(summary.split()) <= 50


def test_hindi_unchanged_by_new_splitter():
    assert core._split_sentences(HINDI) == [s.strip() + "।" for s in HINDI.split("।") if s.strip()]
    summary = summarize(HINDI * 5, "hindi")
    assert summary.endswith("।") and ". " not in summary


def test_summary_length_is_capped_for_long_text():
    summary = summarize(" ".join(f"Sentence number {i} talks about topic {i % 7} in detail." for i in range(200)), length="long")
    assert 100 < len(summary.split()) <= core.LENGTH_WORDS["long"]


class FakeTokenizer:
    def encode(self, text, **kw):
        return text.split()

    def decode(self, ids, **kw):
        return ids


def t5_service(generate):
    svc = core.SummarizerService()
    svc.tokenizer, svc.model_loaded = FakeTokenizer(), True
    svc._generate = generate
    return svc


LONG = " ".join(f"Paragraph {i} explains how topic {i} works in practice and why it matters." for i in range(110))


def test_t5_chunks_end_on_sentence_boundaries():
    seen = []
    svc = t5_service(lambda chunk, max_tokens: seen.append(chunk) or "the topic works in practice. it matters a lot. and the")
    r = run(svc.summarize_text(LONG, "english", "short"))
    assert len(seen) > 1 and all(c.endswith(".") and len(c.split()) <= core.T5_CHUNK_TOKENS for c in seen)
    assert r["method"] == "t5"
    assert r["summary"] == "The topic works in practice. It matters a lot."  # capitalized, tail dropped, deduped


def test_t5_garbage_falls_back_to_whole_text_extractive():
    svc = t5_service(lambda chunk, max_tokens: "[(:,-)]")
    r = run(svc.summarize_text(LONG, "english", "short"))
    assert r["method"] == "extractive"
    assert all(s in core._split_sentences(LONG) for s in core._split_sentences(r["summary"]))


def test_failed_model_load_is_not_retried():
    svc = core.SummarizerService()
    with mock.patch.object(svc, "_load_model_sync", side_effect=OSError("no network")) as load:
        for _ in range(3):
            assert run(svc.summarize_text(LONG, "english", "short"))["method"] == "extractive"
    assert load.call_count == 1


def test_unresolvable_host_is_a_user_error():
    with mock.patch("socket.getaddrinfo", side_effect=socket.gaierror("nope")):
        with pytest.raises(ValueError, match="Could not reach"):
            core._assert_public_url("https://no-such-host.invalid/article")
