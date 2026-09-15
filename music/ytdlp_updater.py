"""Shared helper for upgrading yt-dlp via pip, used at bot startup and by the /fixytdlp command."""
import asyncio
import sys
from typing import Tuple


async def update_yt_dlp() -> Tuple[bool, str]:
    """Runs `pip install --upgrade yt-dlp` and returns (success, combined output)."""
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
    return process.returncode == 0, output
