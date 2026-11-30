"""Regression checks. Run: python -m pytest tests -q  (needs pytest + httpx)"""

import asyncio
import os
import sys
from unittest import mock

# torch/transformers are heavy and only used for long English text; stub them when absent
for name in ("torch", "transformers"):
    try:
        __import__(name)
    except ImportError:
        sys.modules[name] = mock.MagicMock()

import pytest
from fastapi.testclient import TestClient

from src.core import summarizer as core
from src.api import main as api

core.SummarizerService.load_model = lambda self: asyncio.sleep(0)  # never download T5 in tests
client = TestClient(api.app, raise_server_exceptions=False)
svc = api.summarizer_service
run = asyncio.run

HINDI = ("भारत एक विशाल देश है जिसकी संस्कृति बहुत पुरानी है। यहाँ अनेक भाषाएँ बोली जाती हैं और लोग मिलजुलकर रहते हैं। "
         "हिमालय पर्वत देश के उत्तर में स्थित है और इसकी सुंदरता अद्भुत है। गंगा नदी को यहाँ पवित्र माना जाता है। ") * 5


def test_video_id_formats():
    yt = api.youtube_processor
    vid = "dQw4w9WgXcQ"
    for url in (f"https://www.youtube.com/watch?v={vid}", f"https://youtu.be/{vid}?t=3",
                f"https://www.youtube.com/embed/{vid}", f"https://youtube.com/shorts/{vid}",
                f"https://m.youtube.com/watch?feature=share&v={vid}", f"https://www.youtube.com/live/{vid}"):
        assert yt.extract_video_id(url) == vid, url
    assert yt.extract_video_id("https://example.com/watch?v=x") is None


def test_youtube_proxy_from_env():
    from src.utils import youtube_utils as yu
    with mock.patch.dict(os.environ, {}, clear=True):
        assert yu.proxy_config() is None
    with mock.patch.dict(os.environ, {"WEBSHARE_PROXY_USERNAME": "u", "WEBSHARE_PROXY_PASSWORD": "p"}, clear=True):
        assert isinstance(yu.proxy_config(), yu.WebshareProxyConfig)
    with mock.patch.dict(os.environ, {"YT_PROXY_URL": "http://u:p@host:1"}, clear=True):
        assert yu.proxy_config().https_url == "http://u:p@host:1"


def test_hindi_extractive_keeps_danda():
    r = run(svc._extractive_summarize(HINDI, "hindi", "short"))
    assert r["summary"].endswith("।") and ". " not in r["summary"]
    assert 0 < r["summary_length"] <= 55


def test_truncate_words():
    text = "One two three. Four five six. Seven eight nine."
    assert core._truncate_words(text, 7) == "One two three. Four five six."
    assert core._truncate_words(text, 100) == text
    assert core._truncate_words("a " * 50, 5) == "a a a a a..."


def test_url_guard_blocks_private():
    for url in ("http://127.0.0.1/", "http://169.254.169.254/latest", "http://localhost:8000"):
        with pytest.raises(ValueError):
            core._assert_public_url(url)


def test_api_errors():
    assert client.get("/health").status_code == 200
    assert client.post("/api/summarize/text", json={"text": "  ", "language": "hindi"}).status_code == 400
    assert client.post("/api/summarize/text", json={"text": "hi", "language": "french"}).status_code == 422
    r = client.post("/api/summarize/pdf", files={"file": ("a.txt", b"hello", "text/plain")})
    assert r.status_code == 400 and r.json()["detail"] == "Only PDF files are allowed"
    assert client.post("/api/summarize/url", json={"url": "http://127.0.0.1"}).status_code == 400
    assert client.post("/api/summarize/youtube", json={"url": "https://example.com"}).status_code == 400


def test_text_summary_ok():
    r = client.post("/api/summarize/text", json={"text": HINDI, "language": "hindi", "summary_length": "short"})
    assert r.status_code == 200 and r.json()["summary"]


def test_dashboard_clamps_language():
    assert 'const LANGUAGE = "hindi"' in client.get("/summarizer?language=xyz").text


@pytest.mark.parametrize("kind,lang", [("pdf", "hindi"), ("pdf", "english"), ("word", "hindi"), ("markdown", "english")])
def test_export_and_cleanup(kind, lang):
    created = []
    real = core._temp_path

    def spy(suffix):
        created.append(real(suffix))
        return created[-1]

    with mock.patch.object(core, "_temp_path", spy):
        r = client.post(f"/api/export/{kind}", data={"summary": HINDI if lang == "hindi" else "“Quoted” text — fine…",
                                                     "title": "My: Title/AT&T", "language": lang})
    assert r.status_code == 200 and len(r.content) > 100
    assert "My_Title_AT%26T" in r.headers["content-disposition"]
    assert created and not os.path.exists(created[0])  # temp file removed after response


def test_export_rejects_empty():
    assert client.post("/api/export/word", data={"summary": " "}).status_code == 400
