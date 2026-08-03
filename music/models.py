"""Data structures describing a single track and per-guild playback state."""
from collections import deque
from dataclasses import dataclass
from typing import Deque, Optional


@dataclass
class Track:
    """A single resolved, playable track."""

    title: str
    url: str
    requester: str
    duration: str
    source_url: str


class GuildPlaybackState:
    """Queue and now-playing state tracked separately for each guild."""

    def __init__(self) -> None:
        self.queue: Deque[Track] = deque()
        self.current_track: Optional[Track] = None
        self.current_position_seconds: int = 0
        self.ignore_next_after: bool = False
        self.volume: float = 0.35  # linear gain applied to PCMVolumeTransformer
