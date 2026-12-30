from __future__ import annotations

from collections.abc import Awaitable, Callable
import discord

from bot.services.music_resolver import MusicCandidate, format_duration


class _TrackSelect(discord.ui.Select):
    def __init__(
        self,
        candidates: list[MusicCandidate],
        parent_view: TrackDisambiguationView,
    ) -> None:
        options = []
        for idx, cand in enumerate(candidates[:5]):
            label = (cand.title or "Tanpa Judul")[:95]
            duration = format_duration(cand.length_ms)
            desc = f"{(cand.author or 'Unknown')[:70]} | {duration}"[:95]
            options.append(discord.SelectOption(label=label, description=desc, value=str(idx)))

        super().__init__(
            placeholder="Pilih lagu yang paling sesuai...",
            min_values=1,
            max_values=1,
            options=options,
        )
        self.candidates = candidates[:5]
        self.parent_view = parent_view

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.parent_view.requester_id:
            await interaction.response.send_message(
                "Hanya peminta lagu yang bisa memilih kandidat ini.",
                ephemeral=True,
            )
            return

        if self.parent_view.resolved:
            await interaction.response.send_message("Pilihan sudah diproses.", ephemeral=True)
            return

        self.parent_view.resolved = True
        self.parent_view.disable_all()
        chosen = self.candidates[int(self.values[0])]
        await interaction.response.defer()

        try:
            result_msg = await self.parent_view.on_select_coro(chosen)
        except Exception as exc:
            result_msg = f"Gagal memutar lagu pilihan: {exc}"

        await interaction.edit_original_response(content=result_msg, view=self.parent_view)
        self.parent_view.stop()


class TrackDisambiguationView(discord.ui.View):
    """Select Menu shown when an NLP music request is ambiguous or low-confidence."""

    def __init__(
        self,
        *,
        requester_id: int,
        candidates: list[MusicCandidate],
        on_select_coro: Callable[[MusicCandidate], Awaitable[str]],
        timeout: float = 30.0,
    ) -> None:
        super().__init__(timeout=timeout)
        self.requester_id = requester_id
        self.on_select_coro = on_select_coro
        self.resolved = False
        self.message: discord.Message | None = None
        self.add_item(_TrackSelect(candidates, self))

    def disable_all(self) -> None:
        for child in self.children:
            if isinstance(child, (discord.ui.Select, discord.ui.Button)):
                child.disabled = True

    @discord.ui.button(label="Batal", style=discord.ButtonStyle.secondary, row=1)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if interaction.user.id != self.requester_id:
            await interaction.response.send_message("Hanya peminta lagu yang bisa membatalkan.", ephemeral=True)
            return
        self.resolved = True
        self.disable_all()
        await interaction.response.edit_message(content="Pemilihan lagu dibatalkan.", view=self)
        self.stop()

    async def on_timeout(self) -> None:
        if self.resolved:
            return
        self.disable_all()
        if self.message is not None:
            try:
                await self.message.edit(content="Waktu pemilihan lagu habis.", view=self)
            except discord.HTTPException:
                pass
