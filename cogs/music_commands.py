"""Slash commands for controlling music playback: play, pause, resume, seek, skip, stop, queue."""
import asyncio
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from music.manager import PAUSE_EMOJI, SKIP_EMOJI, STOP_EMOJI, MusicManager


class MusicCog(commands.Cog):
    """Implements the user-facing /play, /pause, /resume, /seek, /skip, /stop, and /queue commands."""

    def __init__(self, bot: commands.Bot, music: MusicManager) -> None:
        self.bot = bot
        self.music = music

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent) -> None:
        """Handles clicks on the pause/skip/stop reactions of a "now playing" message."""
        if payload.guild_id is None or payload.member is None or payload.member.bot:
            return
        if not self.music.is_now_playing_message(payload.guild_id, payload.message_id):
            return

        emoji = str(payload.emoji)
        if emoji not in (PAUSE_EMOJI, SKIP_EMOJI, STOP_EMOJI):
            return

        guild = self.bot.get_guild(payload.guild_id)
        if guild is None:
            return

        player = self.music.get_player(guild)
        if emoji == PAUSE_EMOJI:
            if player.voice_client is not None and player.voice_client.is_paused():
                player.resume()
            else:
                player.pause()
        elif emoji == SKIP_EMOJI:
            player.skip()
        elif emoji == STOP_EMOJI:
            await self.music.disconnect_guild(guild.id, reason="stop reaction")

        await self._remove_user_reaction(payload)

    async def _remove_user_reaction(self, payload: discord.RawReactionActionEvent) -> None:
        """Removes the clicking user's reaction so the control can be clicked again."""
        channel = self.bot.get_channel(payload.channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(payload.channel_id)
            except discord.HTTPException:
                return
        try:
            message = await channel.fetch_message(payload.message_id)
            await message.remove_reaction(payload.emoji, payload.member)
        except discord.HTTPException:
            pass

    async def _ensure_voice_connection(self, interaction: discord.Interaction) -> Optional[discord.VoiceClient]:
        """Joins (or moves to) the invoking user's voice channel, if possible."""
        if not interaction.user.voice or not interaction.user.voice.channel:
            await interaction.response.send_message(
                "You need to be in a voice channel to use this command.", ephemeral=True
            )
            return None

        channel = interaction.user.voice.channel
        voice_client = interaction.guild.voice_client
        if voice_client is None:
            voice_client = await channel.connect()
            await self.music.refresh_voice_state(interaction.guild.id)
        elif voice_client.channel != channel:
            await voice_client.move_to(channel)
            await self.music.refresh_voice_state(interaction.guild.id)

        return voice_client

    @app_commands.command(name="play", description="Play a song or add it to the queue.")
    async def play(self, interaction: discord.Interaction, query: str) -> None:
        voice_client = await self._ensure_voice_connection(interaction)
        if voice_client is None:
            return

        await interaction.response.defer(ephemeral=True)

        try:
            track = await asyncio.to_thread(self.music.resolve_track, query, "slash-command")
        except RuntimeError as exc:
            await interaction.followup.send(str(exc), ephemeral=True)
            return

        self.music.set_text_channel(interaction.guild.id, interaction.channel)

        player = self.music.get_player(interaction.guild)
        if player.is_busy():
            player.enqueue(track)
            self.music.notify_track_enqueued(interaction.guild.id)
            await interaction.followup.send(f"Queued: {track.title}", ephemeral=True)
            return

        player.play_now(track)
        self.music.notify_playback_started(interaction.guild.id)
        await self.music.announce_now_playing(interaction.guild.id, track)
        await interaction.followup.send(f"Now playing: {track.title}", ephemeral=True)

    @app_commands.command(name="pause", description="Pause the current track.")
    async def pause(self, interaction: discord.Interaction) -> None:
        player = self.music.get_player(interaction.guild)
        if not player.pause():
            await interaction.response.send_message("There is no track playing right now.", ephemeral=True)
            return
        await interaction.response.send_message("Playback paused.", ephemeral=True)

    @app_commands.command(name="resume", description="Resume playback.")
    async def resume(self, interaction: discord.Interaction) -> None:
        player = self.music.get_player(interaction.guild)
        if not player.resume():
            await interaction.response.send_message("Playback is not paused.", ephemeral=True)
            return
        await interaction.response.send_message("Playback resumed.", ephemeral=True)

    @app_commands.command(name="seek", description="Seek the current track by a number of seconds.")
    async def seek(self, interaction: discord.Interaction, seconds: int) -> None:
        player = self.music.get_player(interaction.guild)
        if player.voice_client is None:
            await interaction.response.send_message("The bot is not connected to a voice channel.", ephemeral=True)
            return
        if not player.seek(seconds):
            await interaction.response.send_message("There is no current track to seek.", ephemeral=True)
            return
        await interaction.response.send_message(f"Seeked to {seconds} seconds.", ephemeral=True)

    @app_commands.command(name="skip", description="Skip the current track.")
    async def skip(self, interaction: discord.Interaction) -> None:
        player = self.music.get_player(interaction.guild)
        if not player.skip():
            await interaction.response.send_message("The bot is not connected to a voice channel.", ephemeral=True)
            return
        await interaction.response.send_message("Skipped the current track.", ephemeral=True)

    @app_commands.command(name="volume", description="Set the playback volume (0-200%, logarithmic scale).")
    async def volume(self, interaction: discord.Interaction, percentage: app_commands.Range[int, 0, 200]) -> None:
        player = self.music.get_player(interaction.guild)
        player.set_volume(percentage)
        await interaction.response.send_message(f"Volume set to {percentage}%.", ephemeral=True)

    @app_commands.command(name="stop", description="Stop playback, clear the queue, and disconnect the bot.")
    async def stop(self, interaction: discord.Interaction) -> None:
        player = self.music.get_player(interaction.guild)
        voice_client = player.voice_client
        if voice_client is None:
            await interaction.response.send_message("The bot is not connected to a voice channel.", ephemeral=True)
            return

        await self.music.disconnect_guild(interaction.guild.id, reason="manual stop command")
        await interaction.response.send_message("Stopped playback and disconnected.", ephemeral=True)

    @app_commands.command(name="move", description="Move a queued song from one position to another.")
    async def move(self, interaction: discord.Interaction, from_position: int, to_position: int) -> None:
        player = self.music.get_player(interaction.guild)
        track = player.move_track(from_position, to_position)
        if track is None:
            await interaction.response.send_message(
                f"Invalid position. The queue currently has {len(player.queue_snapshot())} song(s).",
                ephemeral=True,
            )
            return
        await interaction.response.send_message(
            f"Moved '{track.title}' from position {from_position} to {to_position}.", ephemeral=True
        )

    @app_commands.command(name="queue", description="Show the next songs in the queue.")
    async def queue(self, interaction: discord.Interaction) -> None:
        player = self.music.get_player(interaction.guild)
        upcoming = player.queue_snapshot()
        if not upcoming and player.state.current_track is None:
            await interaction.response.send_message("The queue is empty.", ephemeral=True)
            return

        now_playing = player.state.current_track.title if player.state.current_track else "Nothing"
        lines = [f"Now playing: {now_playing}"]
        for index, track in enumerate(upcoming, start=1):
            lines.append(f"{index}. {track.title} ({track.duration}) - requested by {track.requester}")
        await interaction.response.send_message("\n".join(lines), ephemeral=True)
