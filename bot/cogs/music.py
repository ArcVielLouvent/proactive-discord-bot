from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import TYPE_CHECKING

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
IDLE_DISCONNECT_SECONDS = 120.0
ERROR_IDLE_DISCONNECT_SECONDS = 20.0
FALLBACK_TTL_SECONDS = 300.0


def count_human_members(channel: discord.VoiceChannel | discord.StageChannel | None) -> int:
    """Count non-bot members currently inside a Discord voice/stage channel."""
    if channel is None:
        return 0
    return sum(1 for member in channel.members if not member.bot)


def is_youtube_track(track: wavelink.Playable) -> bool:
    source = str(getattr(track, "source", "") or "").lower()
    uri = str(getattr(track, "uri", "") or "").lower()
    return "youtube" in source or "youtu.be" in uri or "youtube.com" in uri


def _clean_author(author: str) -> str:
    return re.sub(r"\s*-\s*topic\s*$", "", (author or "").strip(), flags=re.IGNORECASE).strip()


class MusicCog(commands.Cog):
    """Multi-platform Lavalink + LavaSrc music engine with anti-mismatch NLP, SoundCloud fallback, and auto-leave."""

    def __init__(self, bot: ProactiveBot) -> None:
        self.bot = bot
        self._node_connected = False
        self._connect_task: asyncio.Task[None] | None = None
        self._text_channels: dict[int, discord.abc.Messageable] = {}
        self._alone_tasks: dict[int, asyncio.Task[None]] = {}
        self._idle_tasks: dict[int, asyncio.Task[None]] = {}
        self._fallback_tried: dict[tuple[int, str], float] = {}

    async def cog_unload(self) -> None:
        if self._connect_task and not self._connect_task.done():
            self._connect_task.cancel()
        for task in list(self._alone_tasks.values()) + list(self._idle_tasks.values()):
            if not task.done():
                task.cancel()
        self._alone_tasks.clear()
        self._idle_tasks.clear()

    def _cancel_timer(self, mapping: dict[int, asyncio.Task[None]], guild_id: int) -> None:
        task = mapping.pop(guild_id, None)
        if task is not None and not task.done():
            task.cancel()

    def _clear_guild_fallbacks(self, guild_id: int) -> None:
        stale = [key for key in self._fallback_tried if key[0] == guild_id]
        for key in stale:
            self._fallback_tried.pop(key, None)

    def _mark_fallback_attempted(self, guild_id: int, track_key: str) -> bool:
        """Return True if fallback has not yet been tried for this track recently, and mark it tried."""
        now = time.monotonic()
        expired = [k for k, ts in self._fallback_tried.items() if now - ts > FALLBACK_TTL_SECONDS]
        for k in expired:
            self._fallback_tried.pop(k, None)

        key = (guild_id, track_key.lower().strip()[:160])
        if key in self._fallback_tried:
            return False
        self._fallback_tried[key] = now
        return True

    async def _safe_disconnect(self, guild: discord.Guild, reason_message: str = "") -> bool:
        self._cancel_timer(self._alone_tasks, guild.id)
        self._cancel_timer(self._idle_tasks, guild.id)
        self._clear_guild_fallbacks(guild.id)

        vc = guild.voice_client
        if vc is None:
            return False

        if isinstance(vc, wavelink.Player):
            vc.queue.clear()

        try:
            await vc.disconnect(force=True)
        except Exception as exc:
            logger.warning("Gagal disconnect dari voice di guild %s: %s", guild.id, exc)
            return False

        if reason_message:
            channel = self._text_channels.get(guild.id)
            if channel is not None:
                try:
                    await channel.send(reason_message)
                except discord.HTTPException:
                    pass
        return True

    def _schedule_alone_leave(self, guild: discord.Guild, delay: float = ALONE_DISCONNECT_SECONDS) -> None:
        self._cancel_timer(self._alone_tasks, guild.id)

        async def _worker() -> None:
            try:
                await asyncio.sleep(delay)
                vc = guild.voice_client
                if vc is None or vc.channel is None:
                    return
                if count_human_members(vc.channel) > 0:
                    return
                await self._safe_disconnect(
                    guild,
                    "Semua orang sudah keluar dari voice channel, jadi aku ikut keluar ya.",
                )
            except asyncio.CancelledError:
                return
            finally:
                if self._alone_tasks.get(guild.id) is asyncio.current_task():
                    self._alone_tasks.pop(guild.id, None)

        self._alone_tasks[guild.id] = asyncio.create_task(_worker())

    def _schedule_idle_leave(self, guild: discord.Guild, delay: float = IDLE_DISCONNECT_SECONDS) -> None:
        self._cancel_timer(self._idle_tasks, guild.id)

        async def _worker() -> None:
            try:
                await asyncio.sleep(delay)
                vc = guild.voice_client
                if vc is None:
                    return
                if isinstance(vc, wavelink.Player) and (vc.playing or not vc.queue.is_empty):
                    return
                await self._safe_disconnect(
                    guild,
                    "Tidak ada lagu yang diputar lagi, aku izin keluar dari voice channel dulu ya.",
                )
            except asyncio.CancelledError:
                return
            finally:
                if self._idle_tasks.get(guild.id) is asyncio.current_task():
                    self._idle_tasks.pop(guild.id, None)

        self._idle_tasks[guild.id] = asyncio.create_task(_worker())

    def is_lavalink_connected(self) -> bool:
        for node in wavelink.Pool.nodes.values():
            if node.status == wavelink.NodeStatus.CONNECTED:
                self._node_connected = True
                return True
        self._node_connected = False
        return False

    def start_lavalink_background(self) -> None:
        """Kick off Lavalink connection asynchronously so Discord startup never blocks."""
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

    async def _try_soundcloud_fallback(
        self,
        player: wavelink.Player,
        failed_track: wavelink.Playable,
    ) -> wavelink.Playable | None:
        if not player.guild or not is_youtube_track(failed_track):
            return None

        track_key = failed_track.identifier or failed_track.title or failed_track.uri or ""
        if not track_key or not self._mark_fallback_attempted(player.guild.id, track_key):
            return None

        clean_title = (failed_track.title or "").strip()
        clean_author = _clean_author(failed_track.author or "")
        queries: list[str] = []
        if clean_title and clean_author and clean_author.lower() not in clean_title.lower():
            queries.append(f"scsearch:{clean_title} {clean_author}")
        if clean_title:
            queries.append(f"scsearch:{clean_title}")

        found: list[wavelink.Playable] = []
        for sq in queries:
            try:
                res = await wavelink.Playable.search(sq, source=None)
                if isinstance(res, wavelink.Playlist):
                    found = list(res.tracks[:8])
                elif res:
                    found = list(res[:8])
                if found:
                    break
            except Exception as exc:
                logger.debug("SoundCloud fallback search '%s' gagal: %s", sq, exc)

        if not found:
            return None

        intent = MusicIntent(artist=clean_author, track=clean_title, fallback_query=clean_title)
        candidates = [
            MusicCandidate(
                title=t.title,
                author=t.author,
                uri=t.uri or "",
                length_ms=t.length,
                source=str(t.source),
                raw=t,
            )
            for t in found
        ]
        ranked = rank_candidates(candidates, intent, original_query=clean_title)
        best_cand, best_score = ranked[0]
        if best_score < 0.35 or not isinstance(best_cand.raw, wavelink.Playable):
            return None

        if player.channel is None or count_human_members(player.channel) == 0:
            return None

        await player.play(best_cand.raw)
        return best_cand.raw

    @commands.Cog.listener()
    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        guild = member.guild
        if self.bot.user is None:
            return

        # Case 1: Bot itself disconnected or moved to another voice channel
        if member.id == self.bot.user.id:
            if after.channel is None:
                self._cancel_timer(self._alone_tasks, guild.id)
                self._cancel_timer(self._idle_tasks, guild.id)
                self._clear_guild_fallbacks(guild.id)
                return
            if count_human_members(after.channel) == 0:
                self._schedule_alone_leave(guild, ALONE_DISCONNECT_SECONDS)
            else:
                self._cancel_timer(self._alone_tasks, guild.id)
            return

        # Case 2: Human member joined/left the bot's current voice channel
        if member.bot:
            return

        vc = guild.voice_client
        if vc is None or vc.channel is None:
            return

        bot_channel = vc.channel
        if before.channel != bot_channel and after.channel != bot_channel:
            return

        if count_human_members(bot_channel) == 0:
            self._schedule_alone_leave(guild, ALONE_DISCONNECT_SECONDS)
        else:
            self._cancel_timer(self._alone_tasks, guild.id)

    @commands.Cog.listener()
    async def on_wavelink_node_ready(self, payload: wavelink.NodeReadyEventPayload) -> None:
        self._node_connected = True
        logger.info("Lavalink node siap: %s (resumed=%s)", payload.node.identifier, payload.resumed)

    @commands.Cog.listener()
    async def on_wavelink_track_start(self, payload: wavelink.TrackStartEventPayload) -> None:
        player = payload.player
        if player is None or player.guild is None:
            return
        self._cancel_timer(self._idle_tasks, player.guild.id)
        if player.channel is not None and count_human_members(player.channel) == 0:
            self._schedule_alone_leave(player.guild, ALONE_DISCONNECT_SECONDS)

    @commands.Cog.listener()
    async def on_wavelink_track_end(self, payload: wavelink.TrackEndEventPayload) -> None:
        player = payload.player
        if player is None or player.guild is None:
            return

        reason = str(getattr(payload, "reason", "") or "").lower()
        if reason == "loadfailed":
            # TrackException handler decides whether to run SoundCloud fallback or leave quickly
            if player.guild.id not in self._idle_tasks and not player.playing and player.queue.is_empty:
                self._schedule_idle_leave(player.guild, ERROR_IDLE_DISCONNECT_SECONDS)
            return

        if not player.playing and player.queue.is_empty:
            self._schedule_idle_leave(player.guild, IDLE_DISCONNECT_SECONDS)

    @commands.Cog.listener()
    async def on_wavelink_track_exception(self, payload: wavelink.TrackExceptionEventPayload) -> None:
        player = payload.player
        if player is None or player.guild is None:
            return

        guild = player.guild
        exc_info = payload.exception
        if isinstance(exc_info, dict):
            err_msg = str(exc_info.get("message") or exc_info.get("cause") or exc_info)
        else:
            err_msg = str(getattr(exc_info, "message", None) or exc_info)
        short_err = err_msg.splitlines()[0][:240]

        logger.error("TrackException di guild %s untuk '%s': %s", guild.id, payload.track.title, short_err)
        channel = self._text_channels.get(guild.id) or player.channel

        # If everyone already left, disconnect instead of retrying fallback
        if player.channel is not None and count_human_members(player.channel) == 0:
            await self._safe_disconnect(guild)
            return

        # Attempt one automatic SoundCloud fallback for blocked/SABR YouTube tracks
        fallback_track = await self._try_soundcloud_fallback(player, payload.track)
        if fallback_track is not None:
            self._cancel_timer(self._idle_tasks, guild.id)
            if channel is not None:
                try:
                    await channel.send(
                        f"YouTube menolak pemutaran **{payload.track.title}** di IP server ini, "
                        f"jadi aku putar versi SoundCloud-nya ya: **{fallback_track.title}** — "
                        f"{fallback_track.author} (`{format_duration(fallback_track.length)}`)"
                    )
                except discord.HTTPException:
                    pass
            return

        if channel is not None:
            try:
                await channel.send(
                    f"Maaf ya, gagal memutar **{payload.track.title}** dari sumber audio.\n"
                    f"Alasan: `{short_err}`\n"
                    "Coba pakai link **SoundCloud**, judul lagu lain, atau aktifkan **YouTube OAuth** "
                    "di `lavalink/application.yml` jika IP server dibatasi YouTube."
                )
            except discord.HTTPException:
                pass

        if not player.playing and player.queue.is_empty:
            self._schedule_idle_leave(guild, ERROR_IDLE_DISCONNECT_SECONDS)

    @commands.Cog.listener()
    async def on_wavelink_track_stuck(self, payload: wavelink.TrackStuckEventPayload) -> None:
        player = payload.player
        if player is None or player.guild is None:
            return

        channel = self._text_channels.get(player.guild.id) or player.channel
        if channel is not None:
            try:
                await channel.send(
                    f"Audio untuk **{payload.track.title}** sempat macet di server, "
                    "aku coba lanjut ke antrean berikutnya ya."
                )
            except discord.HTTPException:
                pass
        if player.queue.is_empty:
            self._schedule_idle_leave(player.guild, ERROR_IDLE_DISCONNECT_SECONDS)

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

        if vc is not None:
            try:
                await vc.disconnect(force=True)
            except Exception:
                pass

        player: wavelink.Player = await voice_channel.connect(cls=wavelink.Player)
        player.autoplay = wavelink.AutoPlayMode.partial
        return player

    async def _enqueue_playable(
        self,
        guild: discord.Guild,
        voice_channel: discord.VoiceChannel | discord.StageChannel,
        playable: wavelink.Playable,
    ) -> str:
        try:
            player = await self._ensure_player(guild, voice_channel)
        except Exception as exc:
            logger.exception("Gagal terhubung ke Voice Channel")
            return f"Maaf, aku gagal masuk ke Voice Channel `{voice_channel.name}`: `{exc}`"

        self._cancel_timer(self._alone_tasks, guild.id)
        self._cancel_timer(self._idle_tasks, guild.id)

        duration = format_duration(playable.length)
        if not player.playing:
            await player.play(playable)
            return f"Oke, aku putarkan sekarang: **{playable.title}** — {playable.author} (`{duration}`)"

        await player.queue.put_wait(playable)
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
                player = await self._ensure_player(guild, voice_channel)
                self._cancel_timer(self._alone_tasks, guild.id)
                self._cancel_timer(self._idle_tasks, guild.id)
                added = await player.queue.put_wait(tracks)
                if not player.playing and not player.queue.is_empty:
                    await player.play(player.queue.get())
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

        # Add SoundCloud as final search option if official YouTube/Spotify searches return empty
        base = " ".join(p for p in (intent.artist, intent.track) if p) or intent.fallback_query
        if base and not any(sq.startswith("scsearch:") for sq in search_queries):
            search_queries.append(f"scsearch:{base}")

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
            return f"Maaf, aku belum ketemu lagu untuk `{query}` di YouTube Music, YouTube, maupun SoundCloud.", None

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
        if action == "stop":
            if vc is None:
                return "Aku sedang tidak berada di Voice Channel nih."
            await self._safe_disconnect(guild)
            return "Musik sudah aku hentikan, antrean dibersihkan, dan aku izin keluar dari Voice Channel ya."

        if not isinstance(vc, wavelink.Player):
            return "Aku sedang tidak berada di Voice Channel nih."

        if action == "pause":
            await vc.pause(True)
            return "Sip, lagunya sudah aku jeda ya."
        if action == "resume":
            await vc.pause(False)
            return "Oke, aku lanjutkan lagi lagunya!"
        if action == "skip":
            current = vc.current
            await vc.skip(force=True)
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
