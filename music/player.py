"""Manages the track queue and FFmpeg-backed voice playback for a single guild."""
from typing import Callable, List, Optional

import discord

from .models import GuildPlaybackState, Track

FFMPEG_RECONNECT_OPTIONS = (
    "-reconnect 1 "
    "-reconnect_streamed 1 "
    "-reconnect_delay_max 5 "
    "-user_agent \"Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36\" "
    "-headers \"Referer: https://www.youtube.com/\\r\\nOrigin: https://www.youtube.com\\r\\n\""
)
FFMPEG_OUTPUT_OPTIONS = "-vn -bufsize 2048k"

MIN_VOLUME_DB = -40.0
MAX_VOLUME_DB = 6.0
MIN_VOICE_BITRATE_KBPS = 16
MAX_VOICE_BITRATE_KBPS = 128


def percentage_to_gain(percentage: int) -> float:
    """Converts a 0-200% volume level into a linear gain using a dB (logarithmic) taper.

    100% maps to 0 dB (unity gain), 0% to -40 dB (near-silent), 200% to +6 dB (~2x amplitude).
    """
    percentage = max(0, min(percentage, 200))
    if percentage == 0:
        return 0.0
    if percentage <= 100:
        db = MIN_VOLUME_DB * (1 - percentage / 100)
    else:
        db = MAX_VOLUME_DB * (percentage - 100) / 100
    return 10 ** (db / 20)


class GuildPlayer:
    """Owns the queue and voice playback lifecycle for one guild."""

    def __init__(
        self,
        guild: discord.Guild,
        after_playback: Callable[[Optional[Exception]], None],
        voice_bitrate_kbps: int = 64,
    ) -> None:
        self.guild = guild
        self.state = GuildPlaybackState()
        self._after_playback = after_playback
        self._voice_bitrate_kbps = max(MIN_VOICE_BITRATE_KBPS, min(voice_bitrate_kbps, MAX_VOICE_BITRATE_KBPS))

    @property
    def voice_client(self) -> Optional[discord.VoiceClient]:
        return self.guild.voice_client

    def is_busy(self) -> bool:
        vc = self.voice_client
        return vc is not None and (vc.is_playing() or vc.is_paused())

    def enqueue(self, track: Track) -> None:
        self.state.queue.append(track)

    def queue_snapshot(self) -> List[Track]:
        return list(self.state.queue)

    def move_track(self, from_position: int, to_position: int) -> Optional[Track]:
        """Moves the queued track at 1-based `from_position` to 1-based `to_position`.

        Returns the moved track, or None if either position is out of range.
        """
        queue = self.state.queue
        if not (1 <= from_position <= len(queue)) or not (1 <= to_position <= len(queue)):
            return None
        track = queue[from_position - 1]
        del queue[from_position - 1]
        queue.insert(to_position - 1, track)
        return track

    def play_now(self, track: Track, start_seconds: int = 0) -> None:
        """Starts playing `track` immediately, interrupting anything already playing."""
        voice_client = self.voice_client
        if voice_client is None:
            return

        if voice_client.is_playing() or voice_client.is_paused():
            # Interrupting a track (e.g. for /seek) shouldn't trigger queue auto-advance.
            self.state.ignore_next_after = True
            voice_client.stop()

        self.state.current_track = track
        self.state.current_position_seconds = start_seconds

        before_options = FFMPEG_RECONNECT_OPTIONS
        if start_seconds:
            before_options = f"-ss {start_seconds} {FFMPEG_RECONNECT_OPTIONS}"

        source = discord.FFmpegPCMAudio(
            track.source_url,
            executable="ffmpeg",
            before_options=before_options,
            options=FFMPEG_OUTPUT_OPTIONS,
        )
        audio = discord.PCMVolumeTransformer(source, volume=self.state.volume)
        self._set_voice_encoder_bitrate(voice_client)
        voice_client.play(audio, after=self._after_playback)
        self._set_voice_encoder_bitrate(voice_client)

    def _set_voice_encoder_bitrate(self, voice_client: discord.VoiceClient) -> None:
        """Attempts to reduce outbound Discord voice bandwidth by targeting a lower Opus bitrate."""
        encoder = getattr(voice_client, "encoder", None)
        if encoder is None:
            return
        set_bitrate = getattr(encoder, "set_bitrate", None)
        if callable(set_bitrate):
            try:
                set_bitrate(self._voice_bitrate_kbps)
            except Exception:
                # Non-fatal: playback still works even if the encoder rejects bitrate tuning.
                pass

    def play_next_in_queue(self) -> bool:
        """Plays the next queued track, if any. Returns True if playback started."""
        if not self.state.queue:
            self.state.current_track = None
            self.state.current_position_seconds = 0
            return False
        self.play_now(self.state.queue.popleft())
        return True

    def consume_ignore_flag(self) -> bool:
        """Returns True (and resets it) if the next playback-finished event should be ignored."""
        if self.state.ignore_next_after:
            self.state.ignore_next_after = False
            return True
        return False

    def pause(self) -> bool:
        vc = self.voice_client
        if vc is None or not vc.is_playing():
            return False
        vc.pause()
        return True

    def resume(self) -> bool:
        vc = self.voice_client
        if vc is None or not vc.is_paused():
            return False
        vc.resume()
        return True

    def skip(self) -> bool:
        vc = self.voice_client
        if vc is None:
            return False
        vc.stop()
        return True

    def seek(self, seconds: int) -> bool:
        if self.state.current_track is None:
            return False
        self.play_now(self.state.current_track, start_seconds=max(seconds, 0))
        return True

    def stop_and_clear(self) -> None:
        self.state.queue.clear()
        self.state.current_track = None
        self.state.current_position_seconds = 0
        vc = self.voice_client
        if vc is not None:
            vc.stop()

    def set_volume(self, percentage: int) -> float:
        """Sets playback volume (0-200%, logarithmic); applies immediately if a track is playing."""
        gain = percentage_to_gain(percentage)
        self.state.volume = gain
        vc = self.voice_client
        if vc is not None and isinstance(vc.source, discord.PCMVolumeTransformer):
            vc.source.volume = gain
        return gain
