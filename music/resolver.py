"""Resolves search queries or YouTube URLs into playable Track objects via yt-dlp."""
from typing import Optional

import yt_dlp

from .models import Track

YDL_OPTIONS = {
    "format": "bestaudio/best",
    "noplaylist": True,
    "quiet": True,
    "no_warnings": True,
    "skip_download": True,
    "extract_flat": False,
}


class TrackResolver:
    """Wraps yt-dlp extraction and picks a direct, streamable audio URL."""

    def __init__(self, target_abr_kbps: int = 64) -> None:
        self._ydl = yt_dlp.YoutubeDL(YDL_OPTIONS)
        self._target_abr_kbps = max(16, min(target_abr_kbps, 192))

    def resolve(self, query: str, requester: str) -> Track:
        info = self._extract_info(query)
        stream_url = self._extract_stream_url(info)
        if not stream_url:
            raise RuntimeError("This media could not be streamed directly.")

        return Track(
            title=info.get("title", "Unknown title"),
            url=info.get("webpage_url", query),
            requester=requester,
            duration=self._format_duration(info.get("duration", 0)),
            source_url=stream_url,
        )

    def _extract_info(self, query: str) -> dict:
        is_direct_url = "youtube.com" in query or "youtu.be" in query
        search_term = query if is_direct_url else f"ytsearch1:{query}"

        try:
            info = self._ydl.extract_info(search_term, download=False)
        except yt_dlp.utils.DownloadError as exc:
            raise RuntimeError(f"Unable to resolve the requested media. Details: {exc}") from exc

        if info and info.get("entries"):
            info = info["entries"][0]

        if not info:
            raise RuntimeError("No result was found for that query.")

        return info

    def _extract_stream_url(self, info: dict) -> Optional[str]:
        if info.get("url"):
            return info["url"]

        candidates = [
            f
            for f in info.get("formats") or []
            if f.get("acodec") != "none"
            and f.get("vcodec") == "none"
            and f.get("protocol") in {"https", "http"}
            and f.get("url")
        ]
        if not candidates:
            return None

        preferred = [f for f in candidates if (f.get("abr") or 0) <= self._target_abr_kbps]
        if preferred:
            best = max(preferred, key=self._format_quality_key)
        else:
            best = min(candidates, key=self._distance_from_target_abr)
        return best.get("url")

    def _distance_from_target_abr(self, fmt: dict) -> float:
        abr = fmt.get("abr") or 0
        return abs(float(abr) - float(self._target_abr_kbps))

    @staticmethod
    def _format_quality_key(fmt: dict) -> tuple:
        return (
            fmt.get("abr", 0) or 0,
            fmt.get("asr", 0) or 0,
            fmt.get("tbr", 0) or 0,
        )

    @staticmethod
    def _format_duration(duration_seconds: int) -> str:
        if not duration_seconds:
            return "unknown"
        minutes, seconds = divmod(duration_seconds, 60)
        hours, minutes = divmod(minutes, 60)
        if hours:
            return f"{hours}:{minutes:02d}:{seconds:02d}"
        return f"{minutes}:{seconds:02d}"
