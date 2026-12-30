from __future__ import annotations

import asyncio
import logging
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
IDLE_DISCONNECT_SECONDS = 180.0


def count_human_members(channel: discord.VoiceChannel | discord.StageChannel | None) -> int:
    """Count non-bot members currently present in a Discord voice/stage channel."""
    if channel is None:
        return 0
    return sum(1 for member in channel.members if not member.bot)


class MusicCog(commands.Cog):
    """Multi-platform Lavalink + LavaSrc music engine with anti-mismatch NLP resolver and auto-leave."""

    def __init__(
        self,
        bot: ProactiveBot,
        *,
        alone_timeout_seconds: float = ALONE_DISCONNECT_SECONDS,
        idle_timeout_seconds: float = IDLE_DISCONNECT_SECONDS,
    ) -> None:
        self.bot = bot
        self._node_connected = False
        self._connect_task: asyncio.Task[None] | None = None
        self._text_channels: dict[int, discord.abc.Messageable] = {}
        self._leave_tasks: dict[int, asyncio.Task[None]] = {}
        self._leave_reasons: dict[int, str] = {}
        self.alone_timeout_seconds = alone_timeout_seconds
        self.idle_timeout_seconds = idle_timeout_seconds

    async def cog_unload(self) -> None:
        if self._connect_task is not None and not self._connect_task.done():
            self._connect_task.cancel()
        for task in list(self._leave_tasks.values()):
            if not task.done():
                task.cancel()
        self._leave_tasks.clear()
        self._leave_reasons.clear()

    def _cancel_leave_task(self, guild_id: int) -> None:
        task = self._leave_tasks.pop(guild_id, None)
        self._leave_reasons.pop(guild_id, None)
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()

    def _schedule_auto_leave(self, guild: discord.Guild, *, delay: float, reason: str) -> None:
        existing_reason = self._leave_reasons.get(guild.id)
        existing_task = self._leave_tasks.get(guild.id)
        # Keep a shorter "alone" timer instead of overwriting it with a longer "idle" timer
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
        guild = member.guild
        if self.bot.user is not None and member.id == self.bot.user.id:
            if after.channel is None:
                self._cancel_leave_task(guild.id)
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
        # If the bot was left in an empty VC before reconnect, schedule cleanup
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

    @commands.Cog.listener()
    async def on_wavelink_track_end(self, payload: wavelink.TrackEndEventPayload) -> None:
        player = payload.player
        if player is None or player.guild is None:
            return
        if count_human_members(getattr(player, "channel", None)) == 0:
            self._schedule_auto_leave(player.guild, delay=self.alone_timeout_seconds, reason="alone")
        elif player.queue.is_empty and not player.playing:
            self._schedule_auto_leave(player.guild, delay=self.idle_timeout_seconds, reason="idle")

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
                self._cancel_leave_task(guild.id)
                player = await self._ensure_player(guild, voice_channel)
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
