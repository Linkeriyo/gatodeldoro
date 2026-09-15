"""Discord music bot entrypoint: bot lifecycle, cog loading, and slash-command sync."""
import asyncio
import os
from typing import Optional

import discord
from discord.ext import commands

from cogs.admin_commands import AdminCog
from cogs.music_commands import MusicCog
from music.manager import MusicManager
from music.ytdlp_updater import update_yt_dlp

TOKEN = os.getenv("DISCORD_TOKEN")
GUILD_ID = int(os.getenv("DISCORD_GUILD_ID", "0")) or None


def _parse_optional_int_env(name: str) -> Optional[int]:
    value = os.getenv(name)
    if not value:
        return None
    try:
        return int(value)
    except ValueError:
        print(f"Invalid {name}={value!r}; ignoring.")
        return None


def _parse_non_negative_int_env(name: str, default: int) -> int:
    value = os.getenv(name)
    if value is None:
        return default
    try:
        parsed = int(value)
    except ValueError:
        print(f"Invalid {name}={value!r}; using default {default}.")
        return default
    if parsed < 0:
        print(f"Invalid {name}={value!r}; value must be >= 0. Using default {default}.")
        return default
    return parsed


def _parse_bounded_int_env(name: str, default: int, minimum: int, maximum: int) -> int:
    parsed = _parse_non_negative_int_env(name, default)
    if parsed < minimum or parsed > maximum:
        print(f"Invalid {name}={parsed!r}; value must be between {minimum} and {maximum}. Using default {default}.")
        return default
    return parsed


IDLE_DISCONNECT_TIMEOUT_SECONDS = _parse_non_negative_int_env("IDLE_DISCONNECT_TIMEOUT_SECONDS", 120)
ALONE_DISCONNECT_TIMEOUT_SECONDS = _parse_non_negative_int_env("ALONE_DISCONNECT_TIMEOUT_SECONDS", 10)
AUDIO_TARGET_KBPS = _parse_bounded_int_env("AUDIO_TARGET_KBPS", 64, 16, 128)
ADMIN_USER_ID = _parse_optional_int_env("ADMIN_USER_ID")


class MusicBot(commands.Bot):
    """Wires together voice intents, the music cog, and slash-command sync."""

    def __init__(self) -> None:
        intents = discord.Intents.default()
        intents.message_content = True
        intents.voice_states = True
        super().__init__(command_prefix="!", intents=intents)
        self.music: Optional[MusicManager] = None
        self._commands_synced = False
        self._sync_task: Optional[asyncio.Task] = None

    async def setup_hook(self) -> None:
        success, output = await update_yt_dlp()
        if success:
            print(f"yt-dlp update check complete:\n{output}")
        else:
            print(f"yt-dlp update failed:\n{output}")

        self.music = MusicManager(
            asyncio.get_running_loop(),
            idle_disconnect_timeout_seconds=IDLE_DISCONNECT_TIMEOUT_SECONDS,
            alone_disconnect_timeout_seconds=ALONE_DISCONNECT_TIMEOUT_SECONDS,
            voice_bitrate_kbps=AUDIO_TARGET_KBPS,
            source_target_abr_kbps=AUDIO_TARGET_KBPS,
        )
        await self.add_cog(MusicCog(self, self.music))
        await self.add_cog(AdminCog(self, ADMIN_USER_ID))

    async def on_ready(self) -> None:
        print(f"Logged in as {self.user} (ID: {self.user.id})")
        if self._commands_synced or (self._sync_task and not self._sync_task.done()):
            return
        self._sync_task = self.loop.create_task(self._sync_commands_safely())

    async def on_command_error(self, ctx: commands.Context, error: Exception) -> None:
        if isinstance(error, commands.CommandNotFound):
            return
        await ctx.reply(f"An error occurred: {error}")

    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        if self.music is None:
            return
        await self.music.handle_voice_state_update(member, before, after)

    async def _sync_commands_safely(self) -> None:
        try:
            await self._sync_commands()
            self._commands_synced = True
        except Exception as exc:
            print(f"Command sync failed: {exc}")

    async def _sync_commands(self) -> None:
        """Publishes slash commands globally and clears any stale guild-specific overrides."""
        current_commands = list(self.tree.get_commands(guild=None))
        print(f"Preparing to sync {len(current_commands)} global commands: {[cmd.name for cmd in current_commands]}")

        synced = await self.tree.sync()
        print(f"Synced {len(synced)} global commands: {[cmd.name for cmd in synced]}")

        if not GUILD_ID:
            return

        guild = self.get_guild(GUILD_ID)
        if guild is None:
            print(f"Warning: Bot is not currently in guild {GUILD_ID}; using global commands only.")
            return

        # Remove stale guild-specific commands so Discord falls back to the
        # up-to-date global commands instead of an old, mismatched definition.
        self.tree.clear_commands(guild=guild)
        try:
            cleared = await asyncio.wait_for(self.tree.sync(guild=guild), timeout=15)
            print(f"Cleared guild-specific commands for {GUILD_ID} ({len(cleared)} remaining); using global commands.")
        except asyncio.TimeoutError:
            print(f"Clearing guild commands timed out for guild {GUILD_ID}; stale guild commands may still be present.")


if __name__ == "__main__":
    if not TOKEN:
        raise RuntimeError("DISCORD_TOKEN is required. Set it in your environment or .env file.")

    bot = MusicBot()
    bot.run(TOKEN)
