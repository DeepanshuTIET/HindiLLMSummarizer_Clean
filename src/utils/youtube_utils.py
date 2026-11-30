"""
YouTube Processing Utilities
Handles YouTube transcript extraction and summarization
"""

import os
import re
from typing import Dict, Any, Literal, Optional

from youtube_transcript_api import (
    YouTubeTranscriptApi,
    TranscriptsDisabled,
    NoTranscriptFound,
    VideoUnavailable,
    RequestBlocked,
)
from youtube_transcript_api.formatters import TextFormatter
from youtube_transcript_api.proxies import GenericProxyConfig, WebshareProxyConfig

from src.core.summarizer import _truncate_words

NO_CAPTIONS = ("This video doesn't have captions/transcripts available. Please try a different video "
               "that has captions enabled, or use the Text or URL input options instead.")

YT_WORD_LIMITS = {"short": 50, "medium": 100, "long": 300}

VIDEO_ID_RE = re.compile(
    r"(?:youtube\.com/(?:watch\?(?:.*&)?v=|embed/|v/|shorts/|live/)|youtu\.be/)([A-Za-z0-9_-]{11})"
)


def proxy_config():
    """YouTube blocks cloud-host IPs (Render, AWS, GCP); route through a residential proxy when configured."""
    user, password = os.getenv("WEBSHARE_PROXY_USERNAME"), os.getenv("WEBSHARE_PROXY_PASSWORD")
    if user and password:
        return WebshareProxyConfig(proxy_username=user, proxy_password=password)
    url = os.getenv("YT_PROXY_URL")
    return GenericProxyConfig(http_url=url, https_url=url) if url else None


class YouTubeProcessor:
    def __init__(self, summarizer):
        self.summarizer = summarizer
        self.formatter = TextFormatter()
        self.api = YouTubeTranscriptApi(proxy_config=proxy_config())

    def extract_video_id(self, url: str) -> Optional[str]:
        """Extract YouTube video ID from watch / youtu.be / embed / shorts / live URLs"""
        match = VIDEO_ID_RE.search(url or "")
        return match.group(1) if match else None

    async def get_transcript(self, video_id: str, language: str = "en") -> str:
        """Fetch transcript: requested language, then same-prefix language, then any."""
        try:
            transcripts = list(self.api.list(video_id))
            if not transcripts:
                raise ValueError(NO_CAPTIONS)
            transcript = (
                next((t for t in transcripts if t.language_code == language), None)
                or next((t for t in transcripts if t.language_code.startswith(language)), None)
                or transcripts[0]
            )
            return self.formatter.format_transcript(transcript.fetch())
        except (TranscriptsDisabled, NoTranscriptFound):
            raise ValueError(NO_CAPTIONS)
        except VideoUnavailable:
            raise ValueError("This video is unavailable or private. Please try a different video.")
        except RequestBlocked:
            raise ValueError("YouTube is blocking transcript requests from this server. Please try again later "
                             "or use the Text or URL input options instead.")

    async def summarize_video(
        self,
        url: str,
        language: Literal["hindi", "english"] = "hindi",
        summary_length: Literal["short", "medium", "long", "auto"] = "auto"
    ) -> Dict[str, Any]:
        """Extract transcript and summarize YouTube video, chunked for long transcripts."""
        video_id = self.extract_video_id(url)
        if not video_id:
            raise ValueError("Invalid YouTube URL. Please provide a valid YouTube video URL.")

        transcript = await self.get_transcript(video_id, "hi" if language == "hindi" else "en")
        if not transcript.strip():
            raise ValueError(NO_CAPTIONS)

        # Chunk by sentence, ~350 words per chunk (stays under the 512-token model limit)
        chunk_texts, curr = [], ""
        for sent in transcript.split("."):
            if len((curr + sent).split()) < 350:
                curr += sent + "."
            else:
                if curr.strip():
                    chunk_texts.append(curr.strip())
                curr = sent + "."
        if curr.strip():
            chunk_texts.append(curr.strip())

        summaries = []
        for chunk in chunk_texts:
            if len(chunk.split()) < 10:
                continue
            result = await self.summarizer.summarize_text(text=chunk, language=language, summary_length=summary_length)
            summaries.append(result["summary"].strip())

        summary = "\n".join(summaries)
        if summary_length in YT_WORD_LIMITS:
            summary = _truncate_words(summary, YT_WORD_LIMITS[summary_length])
        if not summary.strip():
            raise ValueError("Transcript too short to summarize.")

        word_count = len(transcript.split())
        summary_words = len(summary.split())
        return {
            "summary": summary,
            "original_length": word_count,
            "summary_length": summary_words,
            "compression_ratio": round(summary_words / word_count, 2) if word_count else 0.0,
            "title": "YouTube Video",
            "video_id": video_id,
            "video_url": f"https://www.youtube.com/watch?v={video_id}",
        }
