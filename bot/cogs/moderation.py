from __future__ import annotations

import datetime
import re
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from bot.services.rbac import check_guild_permission, check_hierarchy, check_role_manageable
from bot.ui.confirm_view import ConfirmActionView

if TYPE_CHECKING:
    from bot.main import ProactiveBot

_NO_CATEGORY_VALUES = {"none", "null", "top", "root", "tanpa kategori", "tidak ada", "no category"}


def _extract_id(raw: str) -> int | None:
    match = re.search(r"\d{15,22}", raw or "")
    return int(match.group(0)) if match else None


def _normalize_label(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


class ModerationCog(commands.Cog):
    """RBAC-enforced server management & moderation with mandatory confirmation buttons."""

    def __init__(self, bot: ProactiveBot) -> None:
        self.bot = bot

    async def _send_audit_log(self, guild: discord.Guild, actor: discord.Member, detail: str) -> None:
        log_channel_id = self.bot.settings.audit_log_channel_id
        if not log_channel_id:
            return
        channel = guild.get_channel(log_channel_id)
        if isinstance(channel, discord.TextChannel):
            try:
                await channel.send(f"**[Audit Log]** Oleh {actor.mention} (`{actor.id}`): {detail}")
            except discord.HTTPException:
                pass

    def resolve_member(self, guild: discord.Guild, query: str) -> discord.Member | None:
        member_id = _extract_id(query)
        if member_id:
            member = guild.get_member(member_id)
            if member:
                return member

        clean = (query or "").strip().lstrip("@").lower()
        if not clean:
            return None

        for member in guild.members:
            if member.name.lower() == clean or member.display_name.lower() == clean:
                return member
        for member in guild.members:
            if clean in member.name.lower() or clean in member.display_name.lower():
                return member
        return None

    def resolve_channel(self, guild: discord.Guild, query: str) -> discord.abc.GuildChannel | None:
        ch_id = _extract_id(query)
        if ch_id:
            ch = guild.get_channel(ch_id)
            if ch:
                return ch

        clean = (query or "").strip().lstrip("#").lower()
        if not clean:
            return None
        for ch in guild.channels:
            if ch.name.lower() == clean:
                return ch
        norm = _normalize_label(clean)
        for ch in guild.channels:
            if _normalize_label(ch.name) == norm:
                return ch
        for ch in guild.channels:
            if norm and norm in _normalize_label(ch.name):
                return ch
        return None

    def resolve_category(self, guild: discord.Guild, query: str) -> discord.CategoryChannel | None:
        """Fuzzy-resolve a Discord CategoryChannel by ID, exact name, or partial name (e.g. 'text channel' -> 'Text Channels')."""
        raw = (query or "").strip()
        if not raw:
            return None

        cat_id = _extract_id(raw)
        if cat_id:
            ch = guild.get_channel(cat_id)
            if isinstance(ch, discord.CategoryChannel):
                return ch

        lower = raw.lower()
        for cat in guild.categories:
            if cat.name.lower() == lower:
                return cat

        norm = _normalize_label(raw)
        if not norm:
            return None
        for cat in guild.categories:
            if _normalize_label(cat.name) == norm:
                return cat
        for cat in guild.categories:
            cat_norm = _normalize_label(cat.name)
            if norm in cat_norm or cat_norm in norm:
                return cat
        return None

    def _default_category_for_type(
        self,
        guild: discord.Guild,
        channel_type: str,
        current_channel: discord.abc.Messageable | None = None,
    ) -> discord.CategoryChannel | None:
        """Pick a sensible category so newly created channels don't float uncategorized at the top."""
        if channel_type == "category":
            return None

        # 1. Prefer the category of the channel where the user invoked the command (when type aligns)
        current_cat = getattr(current_channel, "category", None)
        if current_cat is not None and channel_type == "text":
            return current_cat

        # 2. Match standard Discord category names by channel type (e.g. 'Text Channels' / 'Voice Channels')
        hints = ("voice", "suara") if channel_type == "voice" else ("text", "teks", "chat", "umum", "general")
        for cat in guild.categories:
            cat_norm = _normalize_label(cat.name)
            if any(h in cat_norm for h in hints):
                return cat

        # 3. Fallback to current channel's category if present
        if current_cat is not None:
            return current_cat
        return None

    def resolve_role(self, guild: discord.Guild, query: str) -> discord.Role | None:
        role_id = _extract_id(query)
        if role_id:
            role = guild.get_role(role_id)
            if role:
                return role

        clean = (query or "").strip().lstrip("@").lower()
        for role in guild.roles:
            if role.name.lower() == clean:
                return role
        return None

    def prepare_create_channel(
        self,
        *,
        guild: discord.Guild,
        actor: discord.Member,
        name: str,
        channel_type: str = "text",
        category_name: str = "",
        topic: str = "",
        current_channel: discord.abc.Messageable | None = None,
    ) -> tuple[str, ConfirmActionView | None]:
        perm = check_guild_permission(actor, guild.me, "manage_channels")
        if not perm.allowed:
            return perm.reason, None

        clean_name = name.strip()
        if not clean_name:
            return "Nama channel tidak boleh kosong.", None

        target_category: discord.CategoryChannel | None = None
        cat_raw = (category_name or "").strip()
        if channel_type != "category":
            if cat_raw.lower() in _NO_CATEGORY_VALUES:
                target_category = None
            elif cat_raw:
                target_category = self.resolve_category(guild, cat_raw)
                if target_category is None:
                    avail = ", ".join(f"`{c.name}`" for c in guild.categories[:10]) or "(belum ada kategori)"
                    return (
                        f"Kategori `{cat_raw}` tidak ditemukan di server ini. Kategori yang tersedia: {avail}.",
                        None,
                    )
            else:
                target_category = self._default_category_for_type(guild, channel_type, current_channel)

        async def _execute() -> str:
            if channel_type == "category":
                cat = await guild.create_category(name=clean_name, reason=f"Diminta oleh {actor}")
                return f"Kategori **{cat.name}** berhasil dibuat."
            if channel_type == "voice":
                vc = await guild.create_voice_channel(
                    name=clean_name,
                    category=target_category,
                    reason=f"Diminta oleh {actor}",
                )
                cat_note = f" di kategori **{target_category.name}**" if target_category else ""
                return f"Voice channel **{vc.name}** berhasil dibuat{cat_note}."

            slug = re.sub(r"\s+", "-", clean_name.lower())
            tc = await guild.create_text_channel(
                name=slug,
                category=target_category,
                topic=topic or None,
                reason=f"Diminta oleh {actor}",
            )
            cat_note = f" di kategori **{target_category.name}**" if target_category else ""
            return f"Text channel {tc.mention} berhasil dibuat{cat_note}."

        summary = f"Buat {channel_type} channel `{clean_name}`"
        if target_category:
            summary += f" di kategori `{target_category.name}`"

        view = ConfirmActionView(
            requester_id=actor.id,
            summary=summary,
            action_coro=_execute,
            audit_callback=lambda detail: self._send_audit_log(guild, actor, detail),
        )
        return f"Konfirmasi tindakan server: **{summary}**?", view

    def prepare_edit_channel(
        self,
        *,
        guild: discord.Guild,
        actor: discord.Member,
        channel_name_or_id: str = "",
        current_channel: discord.abc.Messageable | None = None,
        new_name: str = "",
        new_topic: str | None = None,
        category_name: str = "",
        slowmode_delay: int | None = None,
        nsfw: bool | None = None,
    ) -> tuple[str, ConfirmActionView | None]:
        """Edit an existing channel (rename, topic, move to category/group, slowmode, nsfw) with RBAC & confirmation."""
        perm = check_guild_permission(actor, guild.me, "manage_channels")
        if not perm.allowed:
            return perm.reason, None

        raw_target = (channel_name_or_id or "").strip()
        target: discord.abc.GuildChannel | None = None
        if not raw_target or raw_target.lower() in {"current", "this", "ini", "channel ini", "disini"}:
            if isinstance(current_channel, discord.abc.GuildChannel):
                target = current_channel
        else:
            target = self.resolve_channel(guild, raw_target)

        if target is None:
            return f"Channel `{channel_name_or_id or 'saat ini'}` tidak ditemukan di server ini.", None

        edit_kwargs: dict[str, object] = {}
        changes_desc: list[str] = []

        if new_name and new_name.strip():
            formatted_name = (
                re.sub(r"\s+", "-", new_name.strip().lower())
                if isinstance(target, discord.TextChannel)
                else new_name.strip()
            )
            edit_kwargs["name"] = formatted_name
            changes_desc.append(f"nama -> `{formatted_name}`")

        if new_topic is not None and isinstance(target, discord.TextChannel):
            edit_kwargs["topic"] = new_topic.strip() or None
            changes_desc.append(f"topik -> `{new_topic.strip() or '(kosong)'}`")

        cat_raw = (category_name or "").strip()
        if cat_raw and not isinstance(target, discord.CategoryChannel):
            if cat_raw.lower() in _NO_CATEGORY_VALUES:
                edit_kwargs["category"] = None
                changes_desc.append("kategori -> `(tanpa kategori)`")
            else:
                target_cat = self.resolve_category(guild, cat_raw)
                if target_cat is None:
                    avail = ", ".join(f"`{c.name}`" for c in guild.categories[:10]) or "(belum ada kategori)"
                    return (
                        f"Kategori `{cat_raw}` tidak ditemukan di server ini. Kategori yang tersedia: {avail}.",
                        None,
                    )
                edit_kwargs["category"] = target_cat
                changes_desc.append(f"pindah ke kategori `{target_cat.name}`")

        if slowmode_delay is not None and isinstance(target, discord.TextChannel):
            clamped_sm = max(0, min(21600, int(slowmode_delay)))
            edit_kwargs["slowmode_delay"] = clamped_sm
            changes_desc.append(f"slowmode -> `{clamped_sm} detik`")

        if nsfw is not None and isinstance(target, discord.TextChannel):
            edit_kwargs["nsfw"] = bool(nsfw)
            changes_desc.append(f"NSFW -> `{'ON' if nsfw else 'OFF'}`")

        if not edit_kwargs:
            return (
                "Belum ada perubahan yang ditentukan untuk mengedit channel. "
                "Sebutkan nama baru, topik baru, kategori/grup tujuan, atau slowmode ya.",
                None,
            )

        async def _execute() -> str:
            await target.edit(**edit_kwargs, reason=f"Diedit oleh {actor}")  # type: ignore[arg-type]
            return f"Channel **#{target.name}** berhasil diperbarui ({', '.join(changes_desc)})."

        summary = f"Edit channel `#{target.name}`: {', '.join(changes_desc)}"
        view = ConfirmActionView(
            requester_id=actor.id,
            summary=summary,
            action_coro=_execute,
            audit_callback=lambda detail: self._send_audit_log(guild, actor, detail),
        )
        return f"Konfirmasi tindakan server: **{summary}**?", view

    def prepare_delete_channel(
        self,
        *,
        guild: discord.Guild,
        actor: discord.Member,
        channel_name_or_id: str,
        reason: str = "",
    ) -> tuple[str, ConfirmActionView | None]:
        perm = check_guild_permission(actor, guild.me, "manage_channels")
        if not perm.allowed:
            return perm.reason, None

        target = self.resolve_channel(guild, channel_name_or_id)
        if not target:
            return f"Channel `{channel_name_or_id}` tidak ditemukan di server ini.", None

        async def _execute() -> str:
            ch_name = target.name
            await target.delete(reason=f"{reason or 'Permintaan moderator'} (oleh {actor})")
            return f"Channel `#{ch_name}` berhasil dihapus."

        summary = f"Hapus channel `#{target.name}` (alasan: {reason or '-'})"
        view = ConfirmActionView(
            requester_id=actor.id,
            summary=summary,
            action_coro=_execute,
            audit_callback=lambda detail: self._send_audit_log(guild, actor, detail),
        )
        return f"Peringatan permanen! Konfirmasi: **{summary}**?", view

    def prepare_moderate_member(
        self,
        *,
        guild: discord.Guild,
        actor: discord.Member,
        action: str,
        member_query: str,
        duration_minutes: int = 10,
        reason: str = "",
    ) -> tuple[str, ConfirmActionView | None]:
        perm_map = {
            "timeout": "moderate_members",
            "kick": "kick_members",
            "ban": "ban_members",
        }
        req_perm = perm_map.get(action)
        if not req_perm:
            return f"Aksi moderasi `{action}` tidak didukung.", None

        perm = check_guild_permission(actor, guild.me, req_perm)
        if not perm.allowed:
            return perm.reason, None

        target = self.resolve_member(guild, member_query)
        if not target:
            return f"Member `{member_query}` tidak ditemukan di server.", None

        hier = check_hierarchy(actor, guild.me, target, guild.owner_id or 0)
        if not hier.allowed:
            return hier.reason, None

        clamped_minutes = max(1, min(40320, duration_minutes))  # Max 28 days Discord limit
        clean_reason = reason or f"Aksi {action} oleh {actor}"

        async def _execute() -> str:
            if action == "timeout":
                until = discord.utils.utcnow() + datetime.timedelta(minutes=clamped_minutes)
                await target.timeout(until, reason=clean_reason)
                return f"{target.mention} di-timeout selama **{clamped_minutes} menit**."
            if action == "kick":
                await target.kick(reason=clean_reason)
                return f"**{target}** (`{target.id}`) telah dikeluarkan (kick) dari server."
            await target.ban(reason=clean_reason, delete_message_seconds=0)
            return f"**{target}** (`{target.id}`) telah diblokir (ban) dari server."

        extra = f" selama {clamped_minutes} menit" if action == "timeout" else ""
        summary = f"{action.upper()} member {target.mention}{extra} (alasan: {reason or '-'})"
        view = ConfirmActionView(
            requester_id=actor.id,
            summary=summary,
            action_coro=_execute,
            audit_callback=lambda detail: self._send_audit_log(guild, actor, detail),
        )
        return f"Konfirmasi tindakan moderasi: **{summary}**?", view

    def prepare_purge_messages(
        self,
        *,
        guild: discord.Guild,
        channel: discord.abc.Messageable,
        actor: discord.Member,
        count: int,
        reason: str = "",
    ) -> tuple[str, ConfirmActionView | None]:
        perm = check_guild_permission(actor, guild.me, "manage_messages")
        if not perm.allowed:
            return perm.reason, None

        if not isinstance(channel, (discord.TextChannel, discord.Thread)):
            return "Pembersihan pesan hanya didukung di Text Channel atau Thread.", None

        clamped = max(1, min(100, count))

        async def _execute() -> str:
            deleted = await channel.purge(limit=clamped, reason=reason or f"Purge oleh {actor}")
            return f"**{len(deleted)} pesan** terakhir di {channel.mention} berhasil dihapus."

        summary = f"Hapus {clamped} pesan terakhir di #{channel.name}"
        view = ConfirmActionView(
            requester_id=actor.id,
            summary=summary,
            action_coro=_execute,
            audit_callback=lambda detail: self._send_audit_log(guild, actor, detail),
        )
        return f"Konfirmasi: **{summary}**?", view

    def prepare_manage_role(
        self,
        *,
        guild: discord.Guild,
        actor: discord.Member,
        action: str,
        member_query: str,
        role_name: str,
    ) -> tuple[str, ConfirmActionView | None]:
        perm = check_guild_permission(actor, guild.me, "manage_roles")
        if not perm.allowed:
            return perm.reason, None

        target = self.resolve_member(guild, member_query)
        if not target:
            return f"Member `{member_query}` tidak ditemukan.", None

        role = self.resolve_role(guild, role_name)
        if not role:
            return f"Role `{role_name}` tidak ditemukan.", None

        role_check = check_role_manageable(actor, guild.me, role, guild.owner_id or 0)
        if not role_check.allowed:
            return role_check.reason, None

        async def _execute() -> str:
            if action == "add":
                await target.add_roles(role, reason=f"Ditambahkan oleh {actor}")
                return f"Role **{role.name}** ditambahkan ke {target.mention}."
            await target.remove_roles(role, reason=f"Dicabut oleh {actor}")
            return f"Role **{role.name}** dicabut dari {target.mention}."

        verb = "Tambahkan" if action == "add" else "Cabut"
        summary = f"{verb} role `{role.name}` pada {target.mention}"
        view = ConfirmActionView(
            requester_id=actor.id,
            summary=summary,
            action_coro=_execute,
            audit_callback=lambda detail: self._send_audit_log(guild, actor, detail),
        )
        return f"Konfirmasi: **{summary}**?", view

    def get_server_overview(self, guild: discord.Guild) -> str:
        categories = [c.name for c in guild.categories[:15]]
        text_chs = [f"#{c.name} ({c.category.name if c.category else 'tanpa kategori'})" for c in guild.text_channels[:25]]
        voice_chs = [f"{c.name} ({c.category.name if c.category else 'tanpa kategori'})" for c in guild.voice_channels[:15]]
        roles = [r.name for r in guild.roles if not r.is_default()][:20]
        return (
            f"Server: {guild.name} (ID: {guild.id})\n"
            f"Total Member: {guild.member_count}\n"
            f"Categories ({len(guild.categories)}): {', '.join(categories) or '-'}\n"
            f"Text Channels ({len(guild.text_channels)}): {', '.join(text_chs)}\n"
            f"Voice Channels ({len(guild.voice_channels)}): {', '.join(voice_chs)}\n"
            f"Roles ({len(roles)}): {', '.join(roles)}"
        )

    @app_commands.command(name="purge", description="Hapus sejumlah pesan terakhir di channel ini (dengan konfirmasi).")
    @app_commands.describe(count="Jumlah pesan (1-100)", reason="Alasan opsional")
    async def slash_purge(self, interaction: discord.Interaction, count: int, reason: str = "") -> None:
        if not interaction.guild or not isinstance(interaction.user, discord.Member) or not interaction.channel:
            return
        text, view = self.prepare_purge_messages(
            guild=interaction.guild,
            channel=interaction.channel,
            actor=interaction.user,
            count=count,
            reason=reason,
        )
        await interaction.response.send_message(content=text, view=view or discord.utils.MISSING)
        if view:
            view.message = await interaction.original_response()


async def setup(bot: ProactiveBot) -> None:
    await bot.add_cog(ModerationCog(bot))
