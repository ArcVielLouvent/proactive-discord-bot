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


def _extract_id(raw: str) -> int | None:
    match = re.search(r"\d{15,22}", raw or "")
    return int(match.group(0)) if match else None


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
        for ch in guild.channels:
            if clean in ch.name.lower():
                return ch
        return None

    def resolve_category(self, guild: discord.Guild, query: str) -> discord.CategoryChannel | None:
        cat_id = _extract_id(query)
        if cat_id:
            ch = guild.get_channel(cat_id)
            if isinstance(ch, discord.CategoryChannel):
                return ch

        clean = (query or "").strip().lstrip("#").lower()
        if not clean:
            return None
        for cat in guild.categories:
            if cat.name.lower() == clean:
                return cat
        for cat in guild.categories:
            if clean in cat.name.lower() or cat.name.lower() in clean:
                return cat
        return None

    def _pick_default_category(
        self,
        guild: discord.Guild,
        *,
        channel_type: str,
        source_channel: discord.abc.Messageable | None,
    ) -> discord.CategoryChannel | None:
        """Pick the most sensible category so newly created channels don't float ungrouped at the top."""
        if channel_type == "category":
            return None

        # 1. Match source channel's category if it fits the same channel type
        src_cat = getattr(source_channel, "category", None)
        if isinstance(src_cat, discord.CategoryChannel):
            if channel_type == "text" and isinstance(source_channel, discord.TextChannel):
                return src_cat
            if channel_type == "voice" and isinstance(source_channel, (discord.VoiceChannel, discord.StageChannel)):
                return src_cat

        # 2. Look for standard category names ("Text Channels" / "Voice Channels")
        keywords = ("voice", "suara") if channel_type == "voice" else ("text", "teks", "chat", "general", "umum")
        for cat in guild.categories:
            cname = cat.name.lower()
            if any(kw in cname for kw in keywords):
                return cat

        # 3. Fallback to source channel's category or first available category
        if isinstance(src_cat, discord.CategoryChannel):
            return src_cat
        return guild.categories[0] if guild.categories else None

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
        source_channel: discord.abc.Messageable | None = None,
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
            if cat_raw.lower() in {"none", "root", "tanpa kategori", "no category"}:
                target_category = None
            elif cat_raw:
                target_category = self.resolve_category(guild, cat_raw)
                if target_category is None:
                    avail = ", ".join(f"`{c.name}`" for c in guild.categories[:10]) or "(belum ada kategori)"
                    return (
                        f"Kategori `{cat_raw}` tidak ditemukan di server ini. "
                        f"Kategori tersedia: {avail}"
                    ), None
            else:
                target_category = self._pick_default_category(
                    guild,
                    channel_type=channel_type,
                    source_channel=source_channel,
                )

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
                loc = f" di kategori **{target_category.name}**" if target_category else ""
                return f"Voice channel **{vc.name}** berhasil dibuat{loc}."

            slug = re.sub(r"\s+", "-", clean_name.lower())
            tc = await guild.create_text_channel(
                name=slug,
                category=target_category,
                topic=topic or None,
                reason=f"Diminta oleh {actor}",
            )
            loc = f" di kategori **{target_category.name}**" if target_category else ""
            return f"Text channel {tc.mention} berhasil dibuat{loc}."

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
        channel_name_or_id: str,
        new_name: str = "",
        topic: str | None = None,
        category_name: str | None = None,
        slowmode_delay: int | None = None,
        source_channel: discord.abc.Messageable | None = None,
    ) -> tuple[str, ConfirmActionView | None]:
        perm = check_guild_permission(actor, guild.me, "manage_channels")
        if not perm.allowed:
            return perm.reason, None

        target: discord.abc.GuildChannel | None = None
        if (channel_name_or_id or "").strip().lower() in {"", "this", "ini", "current", "sekarang"}:
            if isinstance(source_channel, discord.abc.GuildChannel):
                target = source_channel
        else:
            target = self.resolve_channel(guild, channel_name_or_id)

        if target is None:
            return f"Channel `{channel_name_or_id}` tidak ditemukan di server ini.", None

        edit_kwargs: dict[str, object] = {}
        changes_desc: list[str] = []

        if new_name and new_name.strip():
            clean_new = new_name.strip()
            if isinstance(target, discord.TextChannel):
                clean_new = re.sub(r"\s+", "-", clean_new.lower())
            edit_kwargs["name"] = clean_new
            changes_desc.append(f"nama -> `{clean_new}`")

        if topic is not None and isinstance(target, discord.TextChannel):
            edit_kwargs["topic"] = topic.strip() or None
            changes_desc.append(f"topik -> `{topic.strip()[:60] or '(dihapus)'}`")

        if slowmode_delay is not None and isinstance(target, discord.TextChannel):
            clamped_slow = max(0, min(21600, int(slowmode_delay)))
            edit_kwargs["slowmode_delay"] = clamped_slow
            changes_desc.append(f"slowmode -> `{clamped_slow}s`")

        if category_name is not None and not isinstance(target, discord.CategoryChannel):
            cat_raw = category_name.strip()
            if cat_raw.lower() in {"none", "root", "tanpa kategori", "no category"}:
                edit_kwargs["category"] = None
                changes_desc.append("kategori -> `(tanpa kategori)`")
            elif cat_raw:
                cat_obj = self.resolve_category(guild, cat_raw)
                if cat_obj is None:
                    avail = ", ".join(f"`{c.name}`" for c in guild.categories[:10]) or "(belum ada kategori)"
                    return (
                        f"Kategori `{cat_raw}` tidak ditemukan di server ini. "
                        f"Kategori tersedia: {avail}"
                    ), None
                edit_kwargs["category"] = cat_obj
                changes_desc.append(f"kategori -> `{cat_obj.name}`")

        if not edit_kwargs:
            return (
                f"Belum ada perubahan yang ditentukan untuk channel `#{target.name}`. "
                "Sebutkan nama baru, topik baru, kategori tujuan, atau slowmode ya."
            ), None

        async def _execute() -> str:
            await target.edit(reason=f"Diedit oleh {actor}", **edit_kwargs)  # type: ignore[arg-type]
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

        clamped_minutes = max(1, min(40320, duration_minutes))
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
        categories = [c.name for c in guild.categories[:20]]
        text_chs = [
            f"#{c.name} ({c.category.name})" if c.category else f"#{c.name}"
            for c in guild.text_channels[:25]
        ]
        voice_chs = [
            f"{c.name} ({c.category.name})" if c.category else c.name
            for c in guild.voice_channels[:15]
        ]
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
