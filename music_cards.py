"""Discord presentation for playback and queue snapshots."""

import discord

COLORS = {"YouTube": 0xFF3048, "SoundCloud": 0xFF6500}
ACCENT = 0x7867ED
PAGE_SIZE = 8


def clock(seconds):
    minutes, seconds = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02}:{seconds:02}" if hours else f"{minutes}:{seconds:02}"


def duration(track):
    if track.get("is_live"):
        return "LIVE"
    return clock(track["duration"]) if track.get("duration") else "—"


def clean(value, limit):
    value = " ".join(value.split())
    return value if len(value) <= limit else value[:limit - 1] + "…"


def link(track):
    title = discord.utils.escape_markdown(clean(track["title"], 72), ignore_links=False)
    url = track.get("webpage_url", "")
    if not url or len(url) > 240:
        return title
    return f"[{title}](<{url}>)"


def track_card(track, label, elapsed=None):
    source = track.get("source") or "Music"
    card = discord.Embed(
        title=clean(track["title"], 250), url=track.get("webpage_url"),
        color=COLORS.get(source, ACCENT),
    )
    card.set_author(name=label)
    artist = ", ".join(track.get("artists") or []) or track.get("uploader")
    if artist:
        card.description = discord.utils.escape_markdown(clean(artist, 160))
    if track.get("thumbnail"):
        card.set_thumbnail(url=track["thumbnail"])
    details = [source]
    if track.get("autoplay"):
        details.append("Autoplay")
    if elapsed is None:
        details.append(duration(track))
    else:
        total = track.get("duration")
        if total and total > 0 and not track.get("is_live"):
            elapsed = min(elapsed, total)
            filled = int(16 * elapsed / total)
            bar = "━" * filled + "●" + "─" * (16 - filled)
            progress = f"{clock(elapsed)}  {bar}  {clock(total)}"
        else:
            progress = f"{clock(elapsed)} elapsed"
            if track.get("is_live"):
                details.append("LIVE")
        card.description = f"{card.description or ''}\n\n`{progress}`".strip()
    card.set_footer(text="  •  ".join(details))
    return card


def queue_card(tracks, current=None, page=0, paused=False):
    count = len(tracks)
    pages = max(1, (count + PAGE_SIZE - 1) // PAGE_SIZE)
    start = page * PAGE_SIZE
    card = discord.Embed(title="♫  Music queue", color=ACCENT)
    if current:
        card.add_field(name="Paused" if paused else "Now playing", value=link(current), inline=False)
        if current.get("thumbnail"):
            card.set_thumbnail(url=current["thumbnail"])
    rows = []
    for index, track in enumerate(tracks[start:start + PAGE_SIZE], start + 1):
        info = [duration(track), track.get("source") or "Music"]
        if track.get("autoplay"):
            info.append("Autoplay")
        rows.append(f"`{index:02}`  {link(track)}\n-# " + "  •  ".join(info))
    # Split long lists across fields to keep each field under Discord's limit.
    if rows:
        for offset in range(0, len(rows), 2):
            card.add_field(name="Up next" if not offset else "\u200b",
                           value="\n".join(rows[offset:offset + 2]), inline=False)
    else:
        card.add_field(name="Up next", value="Nothing queued yet. Use `/play` to add a song.")
    footer = [f"{count} track" if count == 1 else f"{count} tracks"]
    if count and all(t.get("duration") and not t.get("is_live") for t in tracks):
        footer.append(clock(sum(t["duration"] for t in tracks)) + " queued")
    if pages > 1:
        footer.append(f"Page {page + 1} of {pages}")
    card.set_footer(text="  •  ".join(footer))
    return card


class QueuePages(discord.ui.View):
    def __init__(self, interaction, tracks, current, paused):
        super().__init__(timeout=120)
        self.original = interaction
        self.tracks, self.current, self.paused = tracks, current, paused
        self.page = 0

    def render(self):
        self.previous.disabled = self.page == 0
        self.next_page.disabled = (self.page + 1) * PAGE_SIZE >= len(self.tracks)
        return queue_card(self.tracks, self.current, self.page, self.paused)

    @discord.ui.button(label="Previous", style=discord.ButtonStyle.secondary)
    async def previous(self, interaction, button):
        self.page = max(0, self.page - 1)
        await interaction.response.edit_message(embed=self.render(), view=self)

    @discord.ui.button(label="Next", style=discord.ButtonStyle.primary)
    async def next_page(self, interaction, button):
        self.page = min((len(self.tracks) - 1) // PAGE_SIZE, self.page + 1)
        await interaction.response.edit_message(embed=self.render(), view=self)

    async def on_timeout(self):
        try:
            await self.original.edit_original_response(view=None)
        except discord.HTTPException:
            pass
