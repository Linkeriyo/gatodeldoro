# Implementation Notes — gatodeldoro Discord Music Bot

This file is a working log of what was built, what broke, and why, so an LLM (or human)
picking this project up later has full context without re-deriving it. The original
feature spec is in [context.md](context.md); this file covers everything that happened
*after* that spec was handed off, including decisions and gotchas that aren't obvious
from reading the code alone.

## Project structure

```
bot.py                      # Entrypoint: bot lifecycle, cog loading, slash-command sync
requirements.txt            # Pinned Python deps
Dockerfile                  # python:3.12-slim + ffmpeg, non-root user
docker-compose.yml           # Single `musicbot` service, reads .env
context.md                  # Original spec prompt this project was built from
cogs/
  __init__.py               # Empty — just makes `cogs` a package
  music_commands.py         # All 8 slash commands, as a commands.Cog
music/
  __init__.py               # Empty — just makes `music` a package
  manager.py                 # MusicManager: one GuildPlayer per guild, resolves queries
  player.py                  # GuildPlayer: queue + FFmpeg/voice playback for one guild
  resolver.py                 # TrackResolver: yt-dlp wrapper, query/URL -> Track
  models.py                   # Track dataclass + GuildPlaybackState
```

**Note:** `cogs/__init__.py` and `music/__init__.py` are intentionally empty — they exist
only so Python treats these directories as packages. Don't expect logic in them.

## Architecture / non-obvious behavior

- **Threading model for playback completion**: `discord.VoiceClient.play(source, after=...)`
  invokes the `after` callback on an internal FFmpeg/audio thread, *not* the asyncio event
  loop. `MusicManager._make_after_playback_callback` hops back onto the bot's event loop via
  `asyncio.run_coroutine_threadsafe(...)`. If you ever see "attached to a different loop"
  errors, this is the place to look.

- **`ignore_next_after` flag** (`music/models.py` / `music/player.py`): When a track is
  deliberately interrupted (e.g. `/seek` restarting the same track via `play_now`), the
  `after` callback would otherwise fire and auto-advance the queue as if the track ended
  naturally. `GuildPlayer.play_now` sets `state.ignore_next_after = True` before calling
  `voice_client.stop()` in that case, and `MusicManager._advance_queue` checks
  `player.consume_ignore_flag()` before advancing. This is the mechanism that makes
  `/seek` "restart the track at a new position" instead of "skip to the next queued song".

- **Command sync clears guild-specific commands on every startup** (`bot.py`,
  `_sync_commands`): The bot syncs commands **globally**, then explicitly clears any
  **guild-scoped** command overrides for `DISCORD_GUILD_ID`. This exists to prevent
  duplicate/stale slash commands showing up in Discord (a leftover guild-specific command
  definition can shadow or duplicate the global one and get out of sync after code changes).
  This runs on every `on_ready`, guarded by `_commands_synced` / `_sync_task` so it only
  actually executes once per process lifetime, not on every reconnect.

- **Docker rebuilds are required for code AND dependency changes** — `docker compose up
  -d --force-recreate` alone only restarts the existing image; you must run
  `docker compose build` (or `build musicbot`) first whenever `requirements.txt`, `bot.py`,
  `music/`, or `cogs/` change. This project has no bind-mounts / live-reload.

- **No local Python env has discord.py installed.** Local "syntax check only" validation
  was done with `python -m py_compile` on the host Python (3.13). Real behavioral
  validation always requires a Docker rebuild + restart + log inspection.

## Bug #1 (fixed in a prior session): command registration issues

The bot's commands were originally registered in a less structured way and had
issues with duplicate/stale command bindings. This was resolved by refactoring the
monolithic `bot.py` into:
- `music/` — pure playback/queue/resolution logic, no Discord command surface.
- `cogs/music_commands.py` — a proper `discord.ext.commands.Cog` (`MusicCog`) holding all
  slash commands, added via `bot.add_cog(...)` in `setup_hook`.

The guild-command-clearing logic described above (in `bot.py`) is part of this fix and is
still active — it's not legacy code to be removed.

## Bug #2 (fixed this session): bot joins voice channel and immediately disconnects

**Symptom**: Docker logs showed the bot completing the voice handshake (endpoint found),
then immediately failing:
```
discord.errors.ConnectionClosed: Shard ID None WebSocket closed with 4006
```
repeated 5 times with discord.py's internal backoff (1s, 3s, 5s, 7s, 9s) — this backoff is
**internal to a single `channel.connect()` call**, not evidence of application code calling
connect multiple times.

**Root cause**: Voice close code `4006` = "Session no longer valid" (per Discord's official
Voice Close Event Codes docs). `requirements.txt` had `discord.py[voice]==2.5.2` pinned.
discord.py's official changelog for **v2.6.0** lists: *"Fix voice connection issues and
upgrade the voice version to 8 (GH-10210)"* — a fix that postdates 2.5.2.

**Fix applied**: Bumped `requirements.txt` to `discord.py[voice]==2.7.1`, then
`docker compose build --no-cache musicbot` (full rebuild, not incremental) and
`docker compose up -d --force-recreate`. Confirmed clean startup logs afterward.
Upgrading to 2.7.1 pulled in a new transitive dependency, **`davey`** (DAVE protocol /
end-to-end voice encryption support) — this is expected and not something we configured
directly; if you see it in `pip install` output, that's why.

**If 4006 recurs after this fix**, secondary hypotheses (not yet needed, but noted for
future debugging): a stale Discord-side voice session for this bot/guild pairing from
repeated `--force-recreate` cycles (try removing/re-adding the bot from the guild), or
Docker networking/UDP issues (less likely — failure happens at the websocket handshake
stage, before UDP is established).

## Feature: `/volume` command (added this session)

Added a logarithmic (dB-based) volume control, replacing the old hardcoded constant.

- **`music/models.py`**: `GuildPlaybackState` now has `self.volume: float = 0.35` — a
  **linear gain** value (not a percentage), defaulting to the same loudness the bot always
  had (the old module-level `PLAYBACK_VOLUME = 0.35` constant in `player.py` was removed).
- **`music/player.py`**: New `percentage_to_gain(percentage: int) -> float` helper maps a
  0–200% input to linear gain via a dB taper:
  - `100%` → `0 dB` → gain `1.0` (unity, "normal" volume)
  - `0%`   → `-40 dB` → gain `~0.01` (near-silent; note it's *not* exactly 0.0 gain by the
    formula, but the function special-cases `percentage == 0` to return exactly `0.0`)
  - `200%` → `+6 dB` → gain `~2.0` (roughly double amplitude)
  - Between 0–100% and 100–200% the dB value is interpolated linearly, then converted to
    linear gain via `10 ** (db / 20)`. This is why it "feels" perceptually linear to a
    listener even though the underlying multiplier is not.
  - `GuildPlayer.set_volume(percentage)` stores the resulting gain in `state.volume` and,
    **if a track is currently playing**, also mutates `voice_client.source.volume` directly
    (since `discord.PCMVolumeTransformer.volume` is a live-mutable attribute) — so volume
    changes apply instantly without interrupting/restarting playback. New tracks started
    via `play_now` pick up `self.state.volume` automatically.
- **`cogs/music_commands.py`**: `/volume percentage:<0-200>` using
  `app_commands.Range[int, 0, 200]` for built-in Discord-side input validation (Discord
  will reject out-of-range values client-side before the interaction even reaches the bot).

Current command list (8 total at the time, registered in this order in `music_commands.py`):
`play, pause, resume, seek, skip, volume, stop, queue`. See the `/move` section further down
for the current full list.

## Things that could look "strange at first" (quick reference)

- Empty `__init__.py` files — intentional, just package markers.
- `percentage_to_gain(0)` doesn't literally follow the `-40dB` formula — it's special-cased
  to return `0.0` exactly, for a true mute.
- `GuildPlaybackState.volume` is a **gain** (0.0–~2.0), not a percentage — conversion only
  happens at the `/volume` command boundary via `percentage_to_gain`.
- The bot clears guild-scoped slash commands on every startup even though it only actually
  runs the sync logic once per process (`_commands_synced` guard) — this is deliberate, not
  a bug.
- `after_playback` callbacks run off the asyncio loop (FFmpeg thread) — always dispatched
  back via `asyncio.run_coroutine_threadsafe`.
- discord.py version is pinned; bumping it pulled in `davey` as a new transitive dependency
  automatically (DAVE/voice E2E encryption support in 2.7.x) — harmless, expected.
- Local machine cannot run/import discord.py at all (only syntax-checked via `py_compile`
  with the host's Python 3.13) — all real verification happens through Docker rebuild +
  `docker compose logs`.

## Feature: auto-disconnect on idle queue / empty voice channel (added this session)

Added two `.env`-driven timeouts so the bot leaves voice automatically in common idle states.

- **New env vars** (wired through `docker-compose.yml` and read in `bot.py`):
  - `IDLE_DISCONNECT_TIMEOUT_SECONDS` (default `120`): when playback ends and the queue is
    empty, a timer starts. If no new track is queued/playing before it expires, the bot
    disconnects.
  - `ALONE_DISCONNECT_TIMEOUT_SECONDS` (default `10`): when the bot becomes the only member
    in its current voice channel, a timer starts. If still alone when it expires, the bot
    disconnects.
  - Both values must be non-negative integers. `0` means immediate disconnect for that rule.
    Invalid values fall back to defaults with a startup log warning.

- **`music/manager.py` changes**:
  - `MusicManager` now owns per-guild async timer tasks for idle-queue and alone-in-channel
    disconnect behavior.
  - `MusicManager._advance_queue` now schedules/cancels the idle timer based on whether a
    next track exists.
  - New voice-state hooks (`handle_voice_state_update`, `refresh_voice_state`) evaluate
    channel occupancy and schedule/cancel the "alone" timer.
  - New `disconnect_guild(...)` centralizes stop+disconnect cleanup so manual `/stop` and
    automatic timeouts share the same path.

- **`bot.py` changes**:
  - Parses timeout env vars at startup and injects them into `MusicManager`.
  - Adds `on_voice_state_update(...)` and forwards events to `MusicManager` so "bot is
    alone" detection reacts to users joining/leaving/moving.

- **`cogs/music_commands.py` changes**:
  - `/play` notifies `MusicManager` when tracks are queued/started so pending idle disconnect
    timers are canceled.
  - `/stop` now calls `MusicManager.disconnect_guild(...)` for consistent cleanup with auto
    disconnects.

## Bug #3 (investigated this chat): playback source failures after voice connect

After upgrading and auto-disconnect work, voice connection was healthy, but playback failed
at the media source stage.

- **Observed errors** (from `docker compose logs`):
  - FFmpeg input failure on a YouTube `googlevideo.com` URL with `403 Forbidden`.
  - yt-dlp extraction error: `Requested format is not available. Use --list-formats...`.
  - These happened *after* successful Discord voice handshake, so root cause was source
    resolution/fetching, not Discord voice session state.

- **Changes made**:
  - `music/player.py`: FFmpeg input options now include a browser-like user-agent and
    YouTube referer/origin headers in `FFMPEG_RECONNECT_OPTIONS` to reduce request
    rejection by upstream.
  - `music/resolver.py`: reverted an overly strict format constraint (`ext=m4a`) that caused
    format-unavailable errors on videos without that variant; format selection remains
    `bestaudio/best`.

- **Note about FFmpeg log line**:
  - `No trailing CRLF found in HTTP header. Adding it.` may appear once from FFmpeg header
    parsing; this is non-fatal and not by itself an error condition.

## Feature: 64 kbps lightweight voice tuning (added this chat)

Added a single configuration knob to keep the bot lightweight for Discord voice channels,
defaulting to 64 kbps.

- **New env var**:
  - `AUDIO_TARGET_KBPS` (default `64`, allowed range `16-128`) in `.env`/`docker-compose.yml`.
  - Parsed in `bot.py` via bounded integer validation (invalid values fall back to default
    with a startup warning).

- **How it is applied**:
  - **Outbound Discord voice bitrate** (`music/player.py`): `GuildPlayer` now attempts to set
    the Opus encoder bitrate with `voice_client.encoder.set_bitrate(...)` (kbps) around
    playback start. Failures are treated as non-fatal so playback still proceeds.
  - **Inbound source stream choice** (`music/resolver.py`): `TrackResolver` now receives a
    target ABR and prefers audio-only formats with `abr <= target`, falling back to the
    closest available ABR if lower/equal options do not exist.
  - **Wiring** (`music/manager.py`): `MusicManager` receives both source and voice bitrate
    targets and passes them into `TrackResolver` and each `GuildPlayer`.

- **Operational guidance**:
  - `64` is the intended default for lightweight Discord VC usage.
  - Lower values (e.g., `48`) reduce bandwidth further; higher values (e.g., `96`) can improve
    quality at the cost of bitrate.

## Feature: `/fixytdlp` admin command (added this session)

Added an admin-only slash command that updates `yt-dlp` and restarts the bot process, for
quickly recovering when YouTube changes break extraction faster than a manual redeploy.

- **New env var**: `ADMIN_USER_ID` (`.env`/`docker-compose.yml`/`bot.py`) — the Discord user
  ID allowed to run admin commands. Parsed via `_parse_optional_int_env` in `bot.py`; if
  unset or invalid, it's `None` and the command is unusable by anyone (fails closed).
- **`cogs/admin_commands.py`** (new file): `AdminCog` holds the `/fixytdlp` command.
  - Authorization check compares `interaction.user.id` to `ADMIN_USER_ID`; anyone else gets an
    ephemeral "not authorized" reply and nothing else happens.
  - Runs `python -m pip install --upgrade yt-dlp` via `asyncio.create_subprocess_exec` (not
    `pip` directly, so it uses the same interpreter/venv the bot is already running under).
    On failure, replies with the exit code and the tail of the captured output.
  - On success, replies then calls `self.bot.close()` to stop the bot, which ends `bot.run()`
    and exits the process. A `loop.call_later(5, lambda: os._exit(0))` is scheduled first as a
    safety net in case `close()` hangs.
  - **Actual "restart" relies on the process manager**: this bot ships with
    `docker-compose.yml` set to `restart: unless-stopped`, so the container automatically
    comes back up after the process exits — that's what performs the restart. Running
    `python bot.py` directly with no supervisor means the process will just exit and *not*
    come back on its own.
- **`bot.py`**: added `_parse_optional_int_env`, reads `ADMIN_USER_ID`, and registers
  `AdminCog(self, ADMIN_USER_ID)` in `setup_hook` alongside `MusicCog`.

## Feature: `/move` command (added this session)

Added a slash command to reorder the queue: `/move from_position:<n> to_position:<n>`,
using the same 1-based positions shown by `/queue`.

- **`music/player.py`**: New `GuildPlayer.move_track(from_position, to_position)` — validates
  both positions are within `1..len(queue)` (returns `None` if not, e.g. empty queue or
  out-of-range index), then removes the track at `from_position` and re-inserts it at
  `to_position` in `state.queue` (a `deque`). Returns the moved `Track` on success.
- **`cogs/music_commands.py`**: `/move` calls `move_track` and replies ephemerally with
  either the moved track's title and new position, or an error naming the current queue
  length if the positions were invalid. Registered next to `/queue`.

Command list is now 9 total: `play, pause, resume, seek, skip, volume, stop, move, queue`.

