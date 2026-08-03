"""Slash commands for bot administration, restricted to a configured admin user."""
import asyncio
import os
import sys
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands


class AdminCog(commands.Cog):
    """Implements the /fixytdlp admin-only command to update yt-dlp and restart the bot."""

    def __init__(self, bot: commands.Bot, admin_user_id: Optional[int]) -> None:
        self.bot = bot
        self.admin_user_id = admin_user_id

    def _is_admin(self, interaction: discord.Interaction) -> bool:
        return self.admin_user_id is not None and interaction.user.id == self.admin_user_id

    @app_commands.command(
        name="fixytdlp", description="(Admin only) Update yt-dlp to the latest version and restart the bot."
    )
    async def fixytdlp(self, interaction: discord.Interaction) -> None:
        if not self._is_admin(interaction):
            await interaction.response.send_message("You are not authorized to use this command.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)

        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "pip",
            "install",
            "--upgrade",
            "yt-dlp",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        stdout, _ = await process.communicate()
        output = stdout.decode(errors="replace").strip()

        if process.returncode != 0:
            truncated = output[-1500:] if output else "No output."
            await interaction.followup.send(
                f"Failed to update yt-dlp (exit code {process.returncode}):\n```\n{truncated}\n```",
                ephemeral=True,
            )
            return

        await interaction.followup.send(
            "yt-dlp updated successfully. Restarting the bot now...", ephemeral=True
        )

        # Closing the bot ends bot.run()'s blocking loop, which exits the process. In
        # deployments where the bot runs under a process manager with an auto-restart
        # policy (e.g. Docker Compose's `restart: unless-stopped`), the process coming
        # back up is what performs the "restart". If close() hangs for any reason, force
        # the process to exit shortly after so the restart still happens.
        loop = asyncio.get_running_loop()
        loop.call_later(5, lambda: os._exit(0))
        await self.bot.close()
