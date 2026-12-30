from __future__ import annotations

from collections.abc import Awaitable, Callable
import discord


class ConfirmActionView(discord.ui.View):
    """Mandatory interactive confirmation prompt for destructive/server-changing actions."""

    def __init__(
        self,
        *,
        requester_id: int,
        summary: str,
        action_coro: Callable[[], Awaitable[str]],
        audit_callback: Callable[[str], Awaitable[None]] | None = None,
        timeout: float = 30.0,
    ) -> None:
        super().__init__(timeout=timeout)
        self.requester_id = requester_id
        self.summary = summary
        self.action_coro = action_coro
        self.audit_callback = audit_callback
        self.executed = False
        self.message: discord.Message | None = None

    def _disable_all(self) -> None:
        for child in self.children:
            if isinstance(child, discord.ui.Button):
                child.disabled = True

    @discord.ui.button(label="Eksekusi", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if interaction.user.id != self.requester_id:
            await interaction.response.send_message(
                "Hanya peminta aksi asli yang dapat mengonfirmasi tindakan ini.",
                ephemeral=True,
            )
            return

        if self.executed:
            await interaction.response.send_message("Aksi ini sudah diproses.", ephemeral=True)
            return

        self.executed = True
        self._disable_all()
        await interaction.response.defer()

        try:
            result = await self.action_coro()
            content = f"Berhasil: {result}"
            if self.audit_callback:
                await self.audit_callback(f"{self.summary} -> {result}")
        except discord.Forbidden:
            content = "Gagal: Bot tidak memiliki izin yang cukup di Discord untuk menyelesaikan aksi ini."
        except Exception as exc:
            content = f"Gagal mengeksekusi aksi: {exc}"

        await interaction.edit_original_response(content=content, view=self)
        self.stop()

    @discord.ui.button(label="Batal", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if interaction.user.id != self.requester_id:
            await interaction.response.send_message(
                "Hanya peminta aksi asli yang dapat membatalkan tindakan ini.",
                ephemeral=True,
            )
            return

        self.executed = True
        self._disable_all()
        await interaction.response.edit_message(content=f"Dibatalkan: {self.summary}", view=self)
        self.stop()

    async def on_timeout(self) -> None:
        if self.executed:
            return
        self._disable_all()
        if self.message is not None:
            try:
                await self.message.edit(content=f"Waktu konfirmasi habis (dibatalkan): {self.summary}", view=self)
            except discord.HTTPException:
                pass
