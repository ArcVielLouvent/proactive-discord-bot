from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands
import wavelink

from bot.services.music_resolver import (
    MusicCandidate,
    MusicIntent,
    build_search_queries,
    extract_url,
    format_duration,
    is_direct_music_url,
    rank_candidates,
    should_disambiguate,
)
from bot.ui.music_view import TrackDisambiguationView

if TYPE_CHECKING:
    from bot.main import ProactiveBot

logger = logging.getLogger(__name__)

ALONE_DISCONNECT_SECONDS = 15.0
IDLE_DISCONNECT_SECONDS = 180.0
STATE_SNAPSHOT_INTERVAL_SECONDS = 8.0
MAX_RESUME_AGE_SECONDS = 600.0  # Auto-resume saved playback if restart completed within 10 minutes
DEFAULT_MUSIC_STATE_PATH = Path("data/music_state.json")


def count_human_members(channel: discord.VoiceChannel | discord.StageChannel | None) -> int:
    """Count non-bot members currently present in a Discord voice/stage channel."""
    if channel is None:
        return 0
    return sum(1 for member in channel.members if not member.bot)


def serialize_track(track: Any) -> dict[str, Any]:
    """Serialize a wavelink.Playable (or track-like object) safely to JSON."""
    raw_data = getattr(track, "raw_data", None)
    safe_raw: dict[str, Any] | None = None
    if isinstance(raw_data, dict):
        try:
            json.dumps(raw_data)
            safe_raw = raw_data
        except (TypeError, ValueError):
            safe_raw = None

    return {
        "title": str(getattr(track, "title", "") or ""),
        "author": str(getattr(track, "author", "") or ""),
        "uri": str(getattr(track, "uri", "") or ""),
        "length_ms": int(getattr(track, "length", 0) or 0),
        "is_stream": bool(getattr(track, "is_stream", False)),
        "raw_data": safe_raw,
    }


async def deserialize_track(entry: dict[str, Any]) -> wavelink.Playable | None:
    """Reconstruct a wavelink.Playable from saved raw_data (instant) or fallback URI/title search."""
    raw_data = entry.get("raw_data")
    if isinstance(raw_data, dict) and raw_data.get("encoded"):
        try:
            return wavelink.Playable(data=raw_data)
        except Exception as exc:
            logger.debug("Gagal rekonstruksi track dari raw_data, fallback ke search: %s", exc)

    uri = str(entry.get("uri") or "").strip()
    if uri:
        try:
            res = await wavelink.Playable.search(uri, source=None)
            if isinstance(res, wavelink.Playlist) and res.tracks:
                return res.tracks[0]
            if res:
                return res[0]
        except Exception as exc:
            logger.debug("Gagal memuat ulang URI '%s': %s", uri, exc)

    title = str(entry.get("title") or "").strip()
    author = str(entry.get("author") or "").strip()
    if title:
        try:
            res = await wavelink.Playable.search(f"ytsearch:{title} {author}".strip(), source=None)
            if isinstance(res, wavelink.Playlist) and res.tracks:
                return res.tracks[0]
            if res:
                return res[0]
        except Exception as exc:
            logger.debug("Gagal memuat ulang judul '%s': %s", title, exc)
    return None


class MusicCog(commands.Cog):
    """Multi-platform Lavalink + LavaSrc music engine with anti-mismatch NLP resolver, auto-leave, and restart auto-resume."""

    def __init__(
        self,
        bot: ProactiveBot,
        *,
        alone_timeout_seconds: float = ALONE_DISCONNECT_SECONDS,
        idle_timeout_seconds: float = IDLE_DISCONNECT_SECONDS,
        state_path: Path | str = DEFAULT_MUSIC_STATE_PATH,
        snapshot_interval_seconds: float = STATE_SNAPSHOT_INTERVAL_SECONDS,
    ) -> None:
        self.bot = bot
        self._node_connected = False
        self._connect_task: asyncio.Task[None] | None = None
        self._snapshot_task: asyncio.Task[None] | None = None
        self._restore_task: asyncio.Task[None] | None = None
        self._restore_started = False
        self._shutting_down = False
        self._text_channels: dict[int, discord.abc.Messageable] = {}
        self._leave_tasks: dict[int, asyncio.Task[None]] = {}
        self._leave_reasons: dict[int, str] = {}
        self.alone_timeout_seconds = alone_timeout_seconds
        self.idle_timeout_seconds = idle_timeout_seconds
        self.state_path = Path(state_path)
        self.snapshot_interval_seconds = max(1.0, snapshot_interval_seconds)

    async def cog_unload(self) -> None:
        self.prepare_shutdown()
        for task in (self._connect_task, self._snapshot_task, self._restore_task):
            if task is not None and not task.done():
                task.cancel()
        for task in list(self._leave_tasks.values()):
            if not task.done():
                task.cancel()
        self._leave_tasks.clear()
        self._leave_reasons.clear()

    # --- Persistent Playback State (Auto-Resume Across Bot Updates/Restarts) ---
    def _load_state_file(self) -> dict[str, dict[str, Any]]:
        if not self.state_path.is_file():
            return {}
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception as exc:
            logger.warning("Gagal membaca %s: %s", self.state_path, exc)
            return {}

    def _write_state_file(self, data: dict[str, dict[str, Any]]) -> None:
        try:
            if not data:
                if self.state_path.exists():
                    self.state_path.unlink()
                return
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = self.state_path.with_suffix(".json.tmp")
            tmp_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp_path, self.state_path)
        except OSError as exc:
            logger.warning("Gagal menulis %s: %s", self.state_path, exc)

    def _build_guild_snapshot(self, guild: discord.Guild) -> dict[str, Any] | None:
        vc = getattr(guild, "voice_client", None)
        if vc is None:
            return None
        vc_channel = getattr(vc, "channel", None)
        current = getattr(vc, "current", None)
        queue_obj = getattr(vc, "queue", None)
        queued_tracks = list(queue_obj)[:50] if queue_obj is not None else []

        if vc_channel is None or (current is None and not queued_tracks):
            return None
        if count_human_members(vc_channel) == 0:
            return None

        text_ch = self._text_channels.get(guild.id)
        position_ms = max(0, int(getattr(vc, "position", 0) or 0))
        return {
            "guild_id": guild.id,
            "voice_channel_id": vc_channel.id,
            "text_channel_id": getattr(text_ch, "id", None),
            "current": serialize_track(current) if current is not None else None,
            "position_ms": position_ms,
            "paused": bool(getattr(vc, "paused", False)),
            "queue": [serialize_track(t) for t in queued_tracks],
            "saved_at": time.time(),
        }

    def save_guild_state(self, guild: discord.Guild) -> None:
        if self._shutting_down:
            return
        snap = self._build_guild_snapshot(guild)
        state = self._load_state_file()
        key = str(guild.id)
        if snap is None:
            if key in state:
                del state[key]
                self._write_state_file(state)
            return
        state[key] = snap
        self._write_state_file(state)

    def clear_guild_state(self, guild_id: int) -> None:
        if self._shutting_down:
            return
        state = self._load_state_file()
        key = str(guild_id)
        if key in state:
            del state[key]
            self._write_state_file(state)

    def snapshot_all_players(self) -> int:
        """Persist every active guild's exact playback position & queue immediately."""
        snapshots: dict[str, dict[str, Any]] = {}
        for guild in getattr(self.bot, "guilds", []) or []:
            snap = self._build_guild_snapshot(guild)
            if snap is not None:
                snapshots[str(guild.id)] = snap
        self._write_state_file(snapshots)
        return len(snapshots)

    def prepare_shutdown(self) -> None:
        """Snapshot all active music sessions and freeze cleanup before Discord gateway disconnects."""
        if self._shutting_down:
            return
        count = self.snapshot_all_players()
        self._shutting_down = True
        if count > 0:
            logger.info("Menyimpan %d sesi musik aktif ke %s untuk auto-resume setelah restart.", count, self.state_path)

    def _start_snapshot_loop(self) -> None:
        if self._snapshot_task is not None and not self._snapshot_task.done():
            return
        self._snapshot_task = asyncio.create_task(self._snapshot_worker())

    async def _snapshot_worker(self) -> None:
        try:
            while not self._shutting_down:
                await asyncio.sleep(self.snapshot_interval_seconds)
                if self._shutting_down:
                    break
                any_active = any(
                    self._build_guild_snapshot(g) is not None
                    for g in (getattr(self.bot, "guilds", []) or [])
                )
                if any_active:
                    self.snapshot_all_players()
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.debug("Snapshot loop musik berhenti: %s", exc)

    async def _play_with_position(
        self,
        player: Any,
        track: wavelink.Playable,
        *,
        start_ms: int = 0,
        paused: bool = False,
    ) -> None:
        is_stream = bool(getattr(track, "is_stream", False)) or (int(getattr(track, "length", 0) or 0) <= 0)
        seek_ms = 0 if is_stream else max(0, start_ms)
        try:
            await player.play(track, start=seek_ms, paused=paused)
        except TypeError:
            await player.play(track)
            if seek_ms > 0 and hasattr(player, "seek"):
                await player.seek(seek_ms)
            if paused and hasattr(player, "pause"):
                await player.pause(True)

    async def restore_saved_sessions(self, *, max_age_seconds: float = MAX_RESUME_AGE_SECONDS) -> int:
        """Reconnect to voice channels and resume music from the exact last timestamp after a bot update/restart."""
        saved = self._load_state_file()
        if not saved:
            return 0

        if hasattr(self.bot, "wait_until_ready"):
            await self.bot.wait_until_ready()

        now = time.time()
        restored_count = 0

        for guild_key, entry in list(saved.items()):
            saved_at = float(entry.get("saved_at") or 0.0)
            if now - saved_at > max_age_seconds:
                logger.info("Melewati sesi musik lama untuk guild %s (> %.0fs)", guild_key, max_age_seconds)
                continue

            guild_id = int(entry.get("guild_id") or guild_key)
            vc_id = int(entry.get("voice_channel_id") or 0)
            text_id = entry.get("text_channel_id")

            guild = self.bot.get_guild(guild_id)
            if guild is None or not vc_id:
                continue

            vc_channel = guild.get_channel(vc_id)
            if not isinstance(vc_channel, (discord.VoiceChannel, discord.StageChannel)):
                # Support SimpleNamespace / mock voice channels in unit tests
                if vc_channel is None or not hasattr(vc_channel, "connect"):
                    continue

            if count_human_members(vc_channel) == 0:
                logger.info("Voice channel %s sudah kosong setelah restart; tidak auto-resume.", getattr(vc_channel, "name", vc_id))
                continue

            text_channel = guild.get_channel(int(text_id)) if text_id else None
            if text_channel is not None:
                self._text_channels[guild.id] = text_channel

            current_entry = entry.get("current")
            queue_entries = list(entry.get("queue") or [])
            position_ms = max(0, int(entry.get("position_ms") or 0))
            paused = bool(entry.get("paused", False))

            track_to_play: wavelink.Playable | None = None
            start_ms = position_ms

            if isinstance(current_entry, dict):
                cur_len = int(current_entry.get("length_ms") or 0)
                is_stream = bool(current_entry.get("is_stream", False))
                # If the song was within 2 seconds of ending, jump straight to the next queued track
                if cur_len > 0 and not is_stream and position_ms >= max(0, cur_len - 2000):
                    start_ms = 0
                else:
                    track_to_play = await deserialize_track(current_entry)

            if track_to_play is None and queue_entries:
                while queue_entries and track_to_play is None:
                    nxt = queue_entries.pop(0)
                    if isinstance(nxt, dict):
                        track_to_play = await deserialize_track(nxt)
                start_ms = 0
                paused = False

            if track_to_play is None:
                continue

            try:
                player = await self._ensure_player(guild, vc_channel)
                await self._play_with_position(player, track_to_play, start_ms=start_ms, paused=paused)

                requeued = 0
                for q_entry in queue_entries[:50]:
                    if not isinstance(q_entry, dict):
                        continue
                    q_track = await deserialize_track(q_entry)
                    if q_track is not None:
                        await player.queue.put_wait(q_track)
                        requeued += 1

                restored_count += 1
                pos_str = format_duration(start_ms) if start_ms > 0 else "awal"
                queue_note = f" (+{requeued} lagu di antrean)" if requeued > 0 else ""
                pause_note = " *(dalam kondisi jeda)*" if paused else ""
                logger.info(
                    "Auto-resume musik berhasil di guild %s: '%s' dari %s%s",
                    guild.id,
                    getattr(track_to_play, "title", "?"),
                    pos_str,
                    queue_note,
                )
                if text_channel is not None and hasattr(text_channel, "send"):
                    try:
                        await text_channel.send(
                            f"Aku sudah balik lagi setelah update! Melanjutkan **{track_to_play.title}** "
                            f"dari `{pos_str}`{queue_note}{pause_note}."
                        )
                    except discord.HTTPException:
                        pass
            except Exception as exc:
                logger.warning("Gagal auto-resume musik untuk guild %s: %s", guild_id, exc)

        # Clear consumed state file (periodic snapshot will immediately re-persist active players)
        self._write_state_file({})
        if restored_count > 0:
            self.snapshot_all_players()
        return restored_count

    def _cancel_leave_task(self, guild_id: int) -> None:
        task = self._leave_tasks.pop(guild_id, None)
        self._leave_reasons.pop(guild_id, None)
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()

    def _schedule_auto_leave(self, guild: discord.Guild, *, delay: float, reason: str) -> None:
        if self._shutting_down:
            return
        existing_reason = self._leave_reasons.get(guild.id)
        existing_task = self._leave_tasks.get(guild.id)
        if (
            existing_task is not None
            and not existing_task.done()
            and existing_reason == "alone"
            and reason == "idle"
        ):
            return
        if existing_task is not None and not existing_task.done() and existing_reason == reason:
            return

        self._cancel_leave_task(guild.id)
        self._leave_reasons[guild.id] = reason
        self._leave_tasks[guild.id] = asyncio.create_task(
            self._auto_leave_worker(guild, delay=delay, reason=reason)
        )

    async def _auto_leave_worker(self, guild: discord.Guild, *, delay: float, reason: str) -> None:
        try:
            await asyncio.sleep(delay)
            if self._shutting_down:
                return
            vc = guild.voice_client
            if vc is None:
                return

            vc_channel = getattr(vc, "channel", None)
            if reason == "alone":
                if count_human_members(vc_channel) > 0:
                    return
                notice = (
                    "Voice Channel sudah kosong nih, jadi aku izin keluar dulu ya. "
                    "Kalau mau putar musik lagi tinggal panggil aku!"
                )
            else:
                if isinstance(vc, wavelink.Player) and (vc.playing or not vc.queue.is_empty):
                    return
                if count_human_members(vc_channel) == 0:
                    notice = (
                        "Voice Channel sudah kosong nih, jadi aku izin keluar dulu ya. "
                        "Kalau mau putar musik lagi tinggal panggil aku!"
                    )
                else:
                    mins = max(1, int(round(self.idle_timeout_seconds / 60)))
                    notice = f"Sudah {mins} menit nggak ada lagu yang diputar, aku izin keluar dulu ya."

            await self._disconnect_and_cleanup(guild, notice=notice)
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.warning("Auto-leave gagal di guild %s: %s", guild.id, exc)
        finally:
            if self._leave_tasks.get(guild.id) is asyncio.current_task():
                self._leave_tasks.pop(guild.id, None)
                self._leave_reasons.pop(guild.id, None)

    async def _disconnect_and_cleanup(self, guild: discord.Guild, *, notice: str | None = None) -> bool:
        self._cancel_leave_task(guild.id)
        self.clear_guild_state(guild.id)
        vc = guild.voice_client
        if vc is None:
            return False

        if isinstance(vc, wavelink.Player):
            try:
                vc.queue.clear()
            except Exception:
                pass
            try:
                await vc.stop()
            except Exception:
                pass

        try:
            await vc.disconnect(force=True)
        except Exception as exc:
            logger.warning("Disconnect voice gagal di guild %s: %s", guild.id, exc)
            return False

        if notice:
            channel = self._text_channels.get(guild.id)
            if channel is not None:
                try:
                    await channel.send(notice)
                except discord.HTTPException:
                    pass
        logger.info("Keluar dari Voice Channel di guild %s", guild.id)
        return True

    def is_lavalink_connected(self) -> bool:
        for node in wavelink.Pool.nodes.values():
            if node.status == wavelink.NodeStatus.CONNECTED:
                self._node_connected = True
                return True
        self._node_connected = False
        return False

    def start_lavalink_background(self) -> None:
        """Kick off Lavalink connection asynchronously so Discord startup never blocks."""
        self._start_snapshot_loop()
        if self.is_lavalink_connected():
            return
        if self._connect_task is not None and not self._connect_task.done():
            return
        self._connect_task = asyncio.create_task(self._connect_lavalink_worker())

    async def _connect_lavalink_worker(self) -> None:
        try:
            await self.connect_lavalink()
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.warning("Background koneksi Lavalink berhenti: %s", exc)

    async def connect_lavalink(self) -> bool:
        try:
            if self.is_lavalink_connected():
                return True

            if "yume-lavalink" in wavelink.Pool.nodes:
                existing = wavelink.Pool.nodes["yume-lavalink"]
                if existing.status == wavelink.NodeStatus.CONNECTING:
                    return False

            node = wavelink.Node(
                identifier="yume-lavalink",
                uri=self.bot.settings.lavalink_uri,
                password=self.bot.settings.lavalink_password,
            )
            await wavelink.Pool.connect(nodes=[node], client=self.bot, cache_capacity=100)
            self._node_connected = self.is_lavalink_connected()
            if self._node_connected:
                logger.info("Terhubung ke Lavalink di %s", self.bot.settings.lavalink_uri)
            return self._node_connected
        except Exception as exc:
            self._node_connected = False
            logger.warning("Lavalink belum tersedia di %s: %s", self.bot.settings.lavalink_uri, exc)
            return False

    async def ensure_lavalink_ready(self, wait_timeout: float = 5.0) -> bool:
        """Ensure Lavalink is connected without hanging Discord commands."""
        if self.is_lavalink_connected():
            return True

        self.start_lavalink_background()
        deadline = asyncio.get_running_loop().time() + wait_timeout
        while asyncio.get_running_loop().time() < deadline:
            if self.is_lavalink_connected():
                return True
            await asyncio.sleep(0.5)
        return self.is_lavalink_connected()

    @commands.Cog.listener()
    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        if self._shutting_down:
            return
        guild = member.guild
        if self.bot.user is not None and member.id == self.bot.user.id:
            if after.channel is None:
                self._cancel_leave_task(guild.id)
                self.clear_guild_state(guild.id)
            elif count_human_members(after.channel) == 0:
                self._schedule_auto_leave(guild, delay=self.alone_timeout_seconds, reason="alone")
            else:
                if self._leave_reasons.get(guild.id) == "alone":
                    self._cancel_leave_task(guild.id)
            return

        vc = guild.voice_client
        if vc is None or vc.channel is None:
            return

        if before.channel == vc.channel or after.channel == vc.channel:
            if count_human_members(vc.channel) == 0:
                self._schedule_auto_leave(guild, delay=self.alone_timeout_seconds, reason="alone")
            elif self._leave_reasons.get(guild.id) == "alone":
                self._cancel_leave_task(guild.id)

    @commands.Cog.listener()
    async def on_wavelink_node_ready(self, payload: wavelink.NodeReadyEventPayload) -> None:
        self._node_connected = True
        logger.info("Lavalink node siap: %s (resumed=%s)", payload.node.identifier, payload.resumed)
        self._start_snapshot_loop()

        if not self._restore_started:
            self._restore_started = True
            self._restore_task = asyncio.create_task(self.restore_saved_sessions())

        for guild in self.bot.guilds:
            vc = guild.voice_client
            if vc is not None and count_human_members(getattr(vc, "channel", None)) == 0:
                self._schedule_auto_leave(guild, delay=self.alone_timeout_seconds, reason="alone")

    @commands.Cog.listener()
    async def on_wavelink_track_start(self, payload: wavelink.TrackStartEventPayload) -> None:
        player = payload.player
        if player is None or player.guild is None:
            return
        if self._leave_reasons.get(player.guild.id) == "idle":
            self._cancel_leave_task(player.guild.id)
        if count_human_members(getattr(player, "channel", None)) == 0:
            self._schedule_auto_leave(player.guild, delay=self.alone_timeout_seconds, reason="alone")
        else:
            self.save_guild_state(player.guild)

    @commands.Cog.listener()
    async def on_wavelink_track_end(self, payload: wavelink.TrackEndEventPayload) -> None:
        if self._shutting_down:
            return
        player = payload.player
        if player is None or player.guild is None:
            return
        if count_human_members(getattr(player, "channel", None)) == 0:
            self._schedule_auto_leave(player.guild, delay=self.alone_timeout_seconds, reason="alone")
        elif player.queue.is_empty and not player.playing:
            self.clear_guild_state(player.guild.id)
            self._schedule_auto_leave(player.guild, delay=self.idle_timeout_seconds, reason="idle")
        else:
            self.save_guild_state(player.guild)

    @commands.Cog.listener()
    async def on_wavelink_track_exception(self, payload: wavelink.TrackExceptionEventPayload) -> None:
        player = payload.player
        if player is None or player.guild is None:
            return

        exc_info = payload.exception
        if isinstance(exc_info, dict):
            err_msg = exc_info.get("message") or exc_info.get("cause") or str(exc_info)
        else:
            err_msg = getattr(exc_info, "message", None) or str(exc_info)

        err_text = str(err_msg)
        logger.error("TrackException di guild %s untuk '%s': %s", player.guild.id, payload.track.title, err_text)
        channel = self._text_channels.get(player.guild.id) or player.channel
        if channel is not None:
            lower_err = err_text.lower()
            hint = "Coba lagu lain atau pakai link SoundCloud kalau YouTube lagi membatasi IP server."
            if any(k in lower_err for k in ("all clients failed", "not a bot", "requires login")):
                hint = (
                    "IP server GCP sedang diminta login/verifikasi bot oleh YouTube. "
                    "Coba link SoundCloud dulu, atau aktifkan blok `oauth` (pakai akun Google cadangan) "
                    "di `lavalink/application.yml`."
                )
            try:
                await channel.send(
                    f"Maaf ya, gagal memutar **{payload.track.title}** dari sumber audio.\n"
                    f"Alasan: `{err_text[:220]}`\n"
                    f"{hint}"
                )
            except discord.HTTPException:
                pass

        if count_human_members(getattr(player, "channel", None)) == 0:
            self._schedule_auto_leave(player.guild, delay=self.alone_timeout_seconds, reason="alone")
        elif player.queue.is_empty and not player.playing:
            self.clear_guild_state(player.guild.id)
            self._schedule_auto_leave(player.guild, delay=self.idle_timeout_seconds, reason="idle")

    @commands.Cog.listener()
    async def on_wavelink_track_stuck(self, payload: wavelink.TrackStuckEventPayload) -> None:
        player = payload.player
        if player is None or player.guild is None:
            return

        channel = self._text_channels.get(player.guild.id) or player.channel
        if channel is not None:
            try:
                await channel.send(
                    f"Audio untuk **{payload.track.title}** sempat macet di server, aku coba lanjut ke antrean berikutnya ya."
                )
            except discord.HTTPException:
                pass

        if count_human_members(getattr(player, "channel", None)) == 0:
            self._schedule_auto_leave(player.guild, delay=self.alone_timeout_seconds, reason="alone")
        elif player.queue.is_empty and not player.playing:
            self.clear_guild_state(player.guild.id)
            self._schedule_auto_leave(player.guild, delay=self.idle_timeout_seconds, reason="idle")

    async def _ensure_player(
        self,
        guild: discord.Guild,
        voice_channel: discord.VoiceChannel | discord.StageChannel,
    ) -> wavelink.Player:
        vc = guild.voice_client
        if isinstance(vc, wavelink.Player):
            if vc.channel != voice_channel:
                await vc.move_to(voice_channel)
            vc.autoplay = wavelink.AutoPlayMode.partial
            return vc

        player: wavelink.Player = await voice_channel.connect(cls=wavelink.Player)
        player.autoplay = wavelink.AutoPlayMode.partial
        return player

    async def _enqueue_playable(
        self,
        guild: discord.Guild,
        voice_channel: discord.VoiceChannel | discord.StageChannel,
        playable: wavelink.Playable,
    ) -> str:
        self._cancel_leave_task(guild.id)
        try:
            player = await self._ensure_player(guild, voice_channel)
        except Exception as exc:
            logger.exception("Gagal terhubung ke Voice Channel")
            return f"Maaf, aku gagal masuk ke Voice Channel `{voice_channel.name}`: `{exc}`"

        duration = format_duration(playable.length)
        if not player.playing:
            await player.play(playable)
            self.save_guild_state(guild)
            return f"Oke, aku putarkan sekarang: **{playable.title}** — {playable.author} (`{duration}`)"

        await player.queue.put_wait(playable)
        self.save_guild_state(guild)
        return (
            f"Sudah aku masukkan ke antrean (#{len(player.queue)}): "
            f"**{playable.title}** — {playable.author} (`{duration}`)"
        )

    async def resolve_and_play(
        self,
        *,
        guild: discord.Guild,
        requester: discord.Member,
        query: str,
        raw_url: str | None = None,
        artist: str = "",
        track: str = "",
        ambiguous: bool = False,
        text_channel: discord.abc.Messageable | None = None,
    ) -> tuple[str, discord.ui.View | None]:
        if text_channel is not None:
            self._text_channels[guild.id] = text_channel

        if not requester.voice or not requester.voice.channel:
            return "Masuk ke Voice Channel dulu ya, baru nanti aku nyusul putarkan lagunya!", None

        voice_channel = requester.voice.channel
        if not await self.ensure_lavalink_ready(wait_timeout=5.0):
            return (
                "Server audio **Lavalink** masih booting atau belum bisa aku hubungi. "
                "Tunggu sebentar lalu coba lagi ya."
            ), None

        direct_url = (raw_url or "").strip() or (extract_url(query) if is_direct_music_url(query) else None)

        if direct_url:
            try:
                tracks = await wavelink.Playable.search(direct_url, source=None)
            except Exception as exc:
                return f"Maaf, aku gagal memuat link audio dari Lavalink: `{exc}`", None

            if not tracks:
                return f"Aku tidak menemukan audio dari link `{direct_url}` nih.", None

            if isinstance(tracks, wavelink.Playlist):
                self._cancel_leave_task(guild.id)
                player = await self._ensure_player(guild, voice_channel)
                added = await player.queue.put_wait(tracks)
                if not player.playing and not player.queue.is_empty:
                    await player.play(player.queue.get())
                self.save_guild_state(guild)
                return f"Playlist **{tracks.name}** ({added} lagu) sudah aku masukkan ke antrean!", None

            return await self._enqueue_playable(guild, voice_channel, tracks[0]), None

        intent = MusicIntent(
            raw_url=None,
            artist=artist.strip(),
            track=track.strip(),
            ambiguous=ambiguous,
            fallback_query=query.strip(),
        )
        search_queries = build_search_queries(intent)
        if not search_queries:
            return "Kasih tahu aku judul lagu atau link-nya dulu ya!", None

        found_playables: list[wavelink.Playable] = []
        for sq in search_queries:
            try:
                res = await wavelink.Playable.search(sq, source=None)
                if isinstance(res, wavelink.Playlist):
                    found_playables = list(res.tracks[:8])
                elif res:
                    found_playables = list(res[:8])
                if found_playables:
                    break
            except Exception as exc:
                logger.debug("Pencarian `%s` gagal: %s", sq, exc)

        if not found_playables:
            return f"Maaf, aku belum ketemu lagu untuk `{query}` di YouTube Music, Spotify, maupun YouTube.", None

        candidates = [
            MusicCandidate(
                title=t.title,
                author=t.author,
                uri=t.uri or "",
                length_ms=t.length,
                source=str(t.source),
                raw=t,
            )
            for t in found_playables
        ]
        ranked = rank_candidates(candidates, intent, original_query=query)

        if should_disambiguate(ranked, intent):
            top_candidates = [cand for cand, _ in ranked[:5]]

            async def _on_pick(chosen: MusicCandidate) -> str:
                if not isinstance(chosen.raw, wavelink.Playable):
                    return "Track tidak valid."
                return await self._enqueue_playable(guild, voice_channel, chosen.raw)

            view = TrackDisambiguationView(
                requester_id=requester.id,
                candidates=top_candidates,
                on_select_coro=_on_pick,
            )
            return (
                "Biar aku nggak salah putar lagu, pilih dulu kandidat yang paling pas di bawah ini ya:"
            ), view

        best_candidate, best_score = ranked[0]
        assert isinstance(best_candidate.raw, wavelink.Playable)
        msg = await self._enqueue_playable(guild, voice_channel, best_candidate.raw)
        return f"{msg}\n*(Match confidence: {int(best_score * 100)}%)*", None

    async def control_playback(self, guild: discord.Guild, action: str) -> str:
        vc = guild.voice_client
        if vc is None:
            return "Aku sedang tidak berada di Voice Channel nih."

        if action == "stop":
            await self._disconnect_and_cleanup(guild)
            return "Musik sudah aku hentikan, antrean dibersihkan, dan aku izin keluar dari Voice Channel ya."

        if not isinstance(vc, wavelink.Player):
            return "Aku terhubung ke Voice Channel, tapi player musik belum aktif."

        if action == "pause":
            await vc.pause(True)
            self.save_guild_state(guild)
            return "Sip, lagunya sudah aku jeda ya."
        if action == "resume":
            await vc.pause(False)
            self.save_guild_state(guild)
            return "Oke, aku lanjutkan lagi lagunya!"
        if action == "skip":
            current = vc.current
            await vc.skip(force=True)
            self.save_guild_state(guild)
            return f"Oke, aku skip lagu **{current.title}**." if current else "Lagu dilewati."
        if action == "now_playing":
            if not vc.current:
                return "Sekarang belum ada lagu yang diputar."
            pos = format_duration(vc.position)
            dur = format_duration(vc.current.length)
            return f"Sekarang lagi mutar: **{vc.current.title}** — {vc.current.author} (`{pos} / {dur}`)"
        if action == "queue":
            if vc.queue.is_empty:
                return "Antrean lagunya lagi kosong nih."
            lines = [
                f"{idx}. **{t.title}** — {t.author} (`{format_duration(t.length)}`)"
                for idx, t in enumerate(list(vc.queue)[:10], start=1)
            ]
            extra = f"\n...dan {len(vc.queue) - 10} lagu lainnya." if len(vc.queue) > 10 else ""
            return "**Antrean Lagu:**\n" + "\n".join(lines) + extra
        return f"Aksi musik `{action}` belum aku kenali."

    @app_commands.command(name="play", description="Minta Yume putar musik dari URL atau judul lagu.")
    @app_commands.describe(query="Link langsung atau judul + artis lagu")
    async def slash_play(self, interaction: discord.Interaction, query: str) -> None:
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message("Perintah ini cuma bisa dipakai di server ya.", ephemeral=True)
            return
        await interaction.response.defer()
        text, view = await self.resolve_and_play(
            guild=interaction.guild,
            requester=interaction.user,
            query=query,
            text_channel=interaction.channel,
        )
        msg = await interaction.followup.send(content=text, view=view or discord.utils.MISSING, wait=True)
        if isinstance(view, TrackDisambiguationView):
            view.message = msg

    @app_commands.command(name="skip", description="Lewati lagu yang sedang diputar.")
    async def slash_skip(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        await interaction.response.send_message(await self.control_playback(interaction.guild, "skip"))

    @app_commands.command(name="pause", description="Jeda pemutaran musik.")
    async def slash_pause(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        await interaction.response.send_message(await self.control_playback(interaction.guild, "pause"))

    @app_commands.command(name="resume", description="Lanjutkan pemutaran musik.")
    async def slash_resume(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        await interaction.response.send_message(await self.control_playback(interaction.guild, "resume"))

    @app_commands.command(name="stop", description="Hentikan musik dan keluarkan Yume dari voice channel.")
    async def slash_stop(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        await interaction.response.send_message(await self.control_playback(interaction.guild, "stop"))

    @app_commands.command(name="leave", description="Keluarkan Yume dari voice channel dan bersihkan antrean.")
    async def slash_leave(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        await interaction.response.send_message(await self.control_playback(interaction.guild, "stop"))

    @app_commands.command(name="queue", description="Lihat antrean lagu saat ini.")
    async def slash_queue(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        await interaction.response.send_message(await self.control_playback(interaction.guild, "queue"))

    @app_commands.command(name="nowplaying", description="Lihat lagu yang sedang diputar.")
    async def slash_nowplaying(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        await interaction.response.send_message(await self.control_playback(interaction.guild, "now_playing"))


async def setup(bot: ProactiveBot) -> None:
    await bot.add_cog(MusicCog(bot))
