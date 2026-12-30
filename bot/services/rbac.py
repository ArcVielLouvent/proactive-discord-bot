from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class PermissionCheckResult:
    allowed: bool
    reason: str = ""


def check_guild_permission(actor: Any, bot_member: Any, perm_name: str) -> PermissionCheckResult:
    """Verify both the requester and the bot hold the required Discord guild permission."""
    actor_perms = getattr(actor, "guild_permissions", None)
    bot_perms = getattr(bot_member, "guild_permissions", None)

    if actor_perms is None or not getattr(actor_perms, perm_name, False):
        pretty = perm_name.replace("_", " ").title()
        return PermissionCheckResult(
            allowed=False,
            reason=f"Kamu tidak memiliki izin `{pretty}` untuk menjalankan aksi ini.",
        )

    if bot_perms is None or not getattr(bot_perms, perm_name, False):
        pretty = perm_name.replace("_", " ").title()
        return PermissionCheckResult(
            allowed=False,
            reason=f"Bot tidak memiliki izin `{pretty}` di server ini. Periksa konfigurasi role bot.",
        )

    return PermissionCheckResult(allowed=True)


def check_hierarchy(actor: Any, bot_member: Any, target: Any, guild_owner_id: int) -> PermissionCheckResult:
    """Enforce Discord role hierarchy so moderation cannot target peers, superiors, self, or owner."""
    if actor.id == target.id:
        return PermissionCheckResult(allowed=False, reason="Kamu tidak bisa menjalankan aksi moderasi pada diri sendiri.")

    if bot_member.id == target.id:
        return PermissionCheckResult(allowed=False, reason="Bot tidak bisa memoderasi dirinya sendiri.")

    if target.id == guild_owner_id:
        return PermissionCheckResult(allowed=False, reason="Tidak bisa menjalankan aksi moderasi pada pemilik server.")

    if actor.id != guild_owner_id and actor.top_role <= target.top_role:
        return PermissionCheckResult(
            allowed=False,
            reason="Role kamu tidak lebih tinggi dari target, sehingga aksi ditolak.",
        )

    if bot_member.top_role <= target.top_role:
        return PermissionCheckResult(
            allowed=False,
            reason="Posisi role bot harus berada di atas role target untuk melakukan aksi ini.",
        )

    return PermissionCheckResult(allowed=True)


def check_role_manageable(actor: Any, bot_member: Any, role: Any, guild_owner_id: int) -> PermissionCheckResult:
    """Ensure a role can be safely assigned or removed by both actor and bot."""
    if getattr(role, "managed", False):
        return PermissionCheckResult(
            allowed=False,
            reason=f"Role `{role.name}` dikelola otomatis oleh integrasi/bot dan tidak bisa diubah manual.",
        )

    if getattr(role, "is_default", None) and role.is_default():
        return PermissionCheckResult(
            allowed=False,
            reason="Role `@everyone` tidak bisa ditambahkan atau dicabut.",
        )

    if actor.id != guild_owner_id and actor.top_role <= role:
        return PermissionCheckResult(
            allowed=False,
            reason=f"Role kamu harus lebih tinggi dari role `{role.name}`.",
        )

    if bot_member.top_role <= role:
        return PermissionCheckResult(
            allowed=False,
            reason=f"Role bot harus berada di atas role `{role.name}` di pengaturan server.",
        )

    return PermissionCheckResult(allowed=True)
