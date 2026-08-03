"""Coordinates per-guild playback state and resolves tracks for the music commands."""
import asyncio
from typing import Callable, Dict, Optional

import discord

from .models import Track
from .player import GuildPlayer
from .resolver import TrackResolver

# Reactions added to the "now playing" message; also used to recognize control clicks.
PAUSE_EMOJI = "\u23f8\ufe0f"  # ⏸️
SKIP_EMOJI = "\u23ed\ufe0f"  # ⏭️
STOP_EMOJI = "\u23f9\ufe0f"  # ⏹️
NOW_PLAYING_EMOJIS = (PAUSE_EMOJI, SKIP_EMOJI, STOP_EMOJI)


class MusicManager:
    """Owns one GuildPlayer per guild and resolves queries into Track objects."""

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        idle_disconnect_timeout_seconds: int = 120,
        alone_disconnect_timeout_seconds: int = 10,
        voice_bitrate_kbps: int = 64,
        source_target_abr_kbps: int = 64,
    ) -> None:
        self._loop = loop
        self._resolver = TrackResolver(target_abr_kbps=source_target_abr_kbps)
        self._players: Dict[int, GuildPlayer] = {}
        self._voice_bitrate_kbps = voice_bitrate_kbps
        self._idle_disconnect_timeout_seconds = max(0, idle_disconnect_timeout_seconds)
        self._alone_disconnect_timeout_seconds = max(0, alone_disconnect_timeout_seconds)
        self._idle_disconnect_tasks: Dict[int, asyncio.Task] = {}
        self._alone_disconnect_tasks: Dict[int, asyncio.Task] = {}
        self._text_channels: Dict[int, discord.abc.Messageable] = {}
        self._now_playing_messages: Dict[int, discord.Message] = {}

    def resolve_track(self, query: str, requester: str) -> Track:
        return self._resolver.resolve(query, requester)

    def set_text_channel(self, guild_id: int, channel: discord.abc.Messageable) -> None:
        """Remembers which text channel to post "now playing" announcements in for a guild."""
        self._text_channels[guild_id] = channel

    def is_now_playing_message(self, guild_id: int, message_id: int) -> bool:
        message = self._now_playing_messages.get(guild_id)
        return message is not None and message.id == message_id

    async def announce_now_playing(self, guild_id: int, track: Track) -> None:
        """Posts a "now playing" message with pause/skip/stop reactions, replacing any prior one."""
        channel = self._text_channels.get(guild_id)
        if channel is None:
            return

        await self._delete_now_playing_message(guild_id)

        try:
            message = await channel.send(
                f"\U0001f3b6 Now playing: **{track.title}** (requested by {track.requester})"
            )
        except discord.HTTPException as exc:
            print(f"Failed to send now-playing message in guild {guild_id}: {exc}")
            return

        self._now_playing_messages[guild_id] = message
        for emoji in NOW_PLAYING_EMOJIS:
            try:
                await message.add_reaction(emoji)
            except discord.HTTPException as exc:
                print(f"Failed to add reaction {emoji!r} in guild {guild_id}: {exc}")

    async def _delete_now_playing_message(self, guild_id: int) -> None:
        message = self._now_playing_messages.pop(guild_id, None)
        if message is None:
            return
        try:
            await message.delete()
        except discord.HTTPException:
            pass

    def get_player(self, guild: discord.Guild) -> GuildPlayer:
        player = self._players.get(guild.id)
        if player is None:
            player = GuildPlayer(
                guild,
                after_playback=self._make_after_playback_callback(guild.id),
                voice_bitrate_kbps=self._voice_bitrate_kbps,
            )
            self._players[guild.id] = player
        return player

    def notify_track_enqueued(self, guild_id: int) -> None:
        """Cancels idle disconnect while there is pending work in the queue."""
        self._cancel_idle_disconnect(guild_id)

    def notify_playback_started(self, guild_id: int) -> None:
        """Cancels idle disconnect once playback starts."""
        self._cancel_idle_disconnect(guild_id)

    async def refresh_voice_state(self, guild_id: int) -> None:
        """Re-evaluates whether this guild should auto-disconnect when left alone."""
        await self._evaluate_alone_disconnect(guild_id)

    async def handle_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        """Tracks occupancy changes in the bot's voice channel for auto-disconnect."""
        player = self._players.get(member.guild.id)
        if player is None:
            return

        voice_client = player.voice_client
        if voice_client is None:
            self._cleanup_guild_state(member.guild.id)
            return

        channel = voice_client.channel
        if channel is None:
            self._cleanup_guild_state(member.guild.id)
            return

        if before.channel != channel and after.channel != channel:
            return

        await self._evaluate_alone_disconnect(member.guild.id)

    async def disconnect_guild(self, guild_id: int, reason: str = "manual stop") -> bool:
        """Stops playback and disconnects from voice, returning True if a disconnect happened."""
        player = self._players.get(guild_id)
        if player is None or player.voice_client is None:
            self._cleanup_guild_state(guild_id)
            return False

        await self._disconnect_and_cleanup(guild_id, reason)
        return True

    def _make_after_playback_callback(self, guild_id: int) -> Callable[[Optional[Exception]], None]:
        def _after_playback(error: Optional[Exception]) -> None:
            # This runs on the FFmpeg playback thread; hop back onto the bot's event loop.
            future = asyncio.run_coroutine_threadsafe(self._advance_queue(guild_id, error), self._loop)
            future.add_done_callback(self._log_advance_errors(guild_id))

        return _after_playback

    @staticmethod
    def _log_advance_errors(guild_id: int):
        def _callback(task: "asyncio.Future") -> None:
            try:
                task.result()
            except Exception as exc:
                print(f"Playback completion handling failed in guild {guild_id}: {exc}")

        return _callback

    async def _advance_queue(self, guild_id: int, error: Optional[Exception]) -> None:
        if error:
            print(f"Playback error in guild {guild_id}: {error}")

        player = self._players.get(guild_id)
        if player is None:
            return

        if player.consume_ignore_flag():
            return

        if player.play_next_in_queue():
            self._cancel_idle_disconnect(guild_id)
            await self._evaluate_alone_disconnect(guild_id)
            if player.state.current_track is not None:
                await self.announce_now_playing(guild_id, player.state.current_track)
            return

        self._schedule_idle_disconnect(guild_id)
        await self._evaluate_alone_disconnect(guild_id)

    def _cancel_task(self, task_map: Dict[int, asyncio.Task], guild_id: int) -> None:
        task = task_map.pop(guild_id, None)
        if task is not None and not task.done():
            task.cancel()

    def _cancel_idle_disconnect(self, guild_id: int) -> None:
        self._cancel_task(self._idle_disconnect_tasks, guild_id)

    def _cancel_alone_disconnect(self, guild_id: int) -> None:
        self._cancel_task(self._alone_disconnect_tasks, guild_id)

    def _cleanup_guild_state(self, guild_id: int) -> None:
        self._cancel_idle_disconnect(guild_id)
        self._cancel_alone_disconnect(guild_id)
        self._players.pop(guild_id, None)
        self._now_playing_messages.pop(guild_id, None)

    def _schedule_idle_disconnect(self, guild_id: int) -> None:
        self._cancel_idle_disconnect(guild_id)
        self._idle_disconnect_tasks[guild_id] = self._loop.create_task(self._disconnect_for_idle_queue(guild_id))

    def _schedule_alone_disconnect(self, guild_id: int) -> None:
        if guild_id in self._alone_disconnect_tasks and not self._alone_disconnect_tasks[guild_id].done():
            return
        self._alone_disconnect_tasks[guild_id] = self._loop.create_task(self._disconnect_when_alone(guild_id))

    @staticmethod
    def _is_bot_alone(voice_client: discord.VoiceClient) -> bool:
        channel = voice_client.channel
        if channel is None:
            return False
        return all(member.id == voice_client.user.id for member in channel.members)

    async def _evaluate_alone_disconnect(self, guild_id: int) -> None:
        player = self._players.get(guild_id)
        if player is None:
            return

        voice_client = player.voice_client
        if voice_client is None or voice_client.channel is None:
            self._cleanup_guild_state(guild_id)
            return

        if self._is_bot_alone(voice_client):
            self._schedule_alone_disconnect(guild_id)
            return

        self._cancel_alone_disconnect(guild_id)

    async def _disconnect_for_idle_queue(self, guild_id: int) -> None:
        try:
            if self._idle_disconnect_timeout_seconds > 0:
                await asyncio.sleep(self._idle_disconnect_timeout_seconds)

            player = self._players.get(guild_id)
            if player is None:
                return
            if player.is_busy() or player.queue_snapshot():
                return

            await self._disconnect_and_cleanup(guild_id, "idle queue timeout")
        except asyncio.CancelledError:
            pass
        finally:
            self._idle_disconnect_tasks.pop(guild_id, None)

    async def _disconnect_when_alone(self, guild_id: int) -> None:
        try:
            if self._alone_disconnect_timeout_seconds > 0:
                await asyncio.sleep(self._alone_disconnect_timeout_seconds)

            player = self._players.get(guild_id)
            if player is None:
                return

            voice_client = player.voice_client
            if voice_client is None or voice_client.channel is None:
                self._cleanup_guild_state(guild_id)
                return
            if not self._is_bot_alone(voice_client):
                return

            await self._disconnect_and_cleanup(guild_id, "alone in voice channel")
        except asyncio.CancelledError:
            pass
        finally:
            self._alone_disconnect_tasks.pop(guild_id, None)

    async def _disconnect_and_cleanup(self, guild_id: int, reason: str) -> None:
        player = self._players.get(guild_id)
        if player is None:
            self._cleanup_guild_state(guild_id)
            return

        self._cancel_idle_disconnect(guild_id)
        self._cancel_alone_disconnect(guild_id)
        await self._delete_now_playing_message(guild_id)

        voice_client = player.voice_client
        player.stop_and_clear()

        if voice_client is not None and voice_client.is_connected():
            await voice_client.disconnect()

        self._players.pop(guild_id, None)
        print(f"Auto-disconnected from guild {guild_id}: {reason}")
