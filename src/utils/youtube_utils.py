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

NO_CAPTIONS = ("This video doesn't have captions/transcripts available. Please try a different video "
               "that has captions enabled, or use the Text or URL input options instead.")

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

        if len(transcript.split()) < 10:
            raise ValueError("Transcript too short to summarize.")

        # summarize_text handles long, unpunctuated captions itself (sentence windows + T5 chunking)
        result = await self.summarizer.summarize_text(transcript, language, summary_length)
        return {
            **result,
            "title": "YouTube Video",
            "video_id": video_id,
            "video_url": f"https://www.youtube.com/watch?v={video_id}",
        }
