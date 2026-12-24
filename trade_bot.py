import os
import time
import aiohttp
import discord
from discord import app_commands

# HIER ANPASSEN:
GITHUB_RAW_BASE = "https://raw.githubusercontent.com/FreeSchok01/Dropdex-Tausch-B-rse/main/data"
PAGES_URL = "https://freeschok01.github.io/Dropdex-Tausch-B-rse/"
DISCORD_TOKEN = os.getenv("DISCORD_TOKEN", "HIER_BOT_TOKEN_EINTRAGEN")

intents = discord.Intents.default()
bot = discord.Client(intents=intents)
tree = app_commands.CommandTree(bot)

async def fetch_live_json(session: aiohttp.ClientSession, path: str) -> dict:
    # Zeitstempel verhindert Caching auf CDN/GitHub-Seite
    url = f"{GITHUB_RAW_BASE}/{path}?t={int(time.time() * 1000)}"
    headers = {"Cache-Control": "no-cache", "Pragma": "no-cache"}
    async with session.get(url, headers=headers) as resp:
        if resp.status != 200:
            raise FileNotFoundError(f"{path} konnte nicht geladen werden (HTTP {resp.status})")
        return await resp.json(content_type=None)

@tree.command(name="trade", description="Vergleicht zwei Dropdex-Sammlungen live mit Bildern")
@app_commands.describe(user1="z.B. freeschok", user2="z.B. ninjazocker")
async def trade(interaction: discord.Interaction, user1: str, user2: str):
    await interaction.response.defer(thinking=True)
    u1 = user1.strip().lower()
    u2 = user2.strip().lower()

    try:
        async with aiohttp.ClientSession() as session:
            cards = await fetch_live_json(session, "cards.json")
            data_a = await fetch_live_json(session, f"users/{u1}.json")
            data_b = await fetch_live_json(session, f"users/{u2}.json")
    except Exception as e:
        await interaction.followup.send(f"❌ Live-Daten konnten nicht geladen werden: `{e}`")
        return

    a_gets = [cid for cid in data_a.get("need", []) if cid in data_b.get("have_duplicates", [])]
    b_gets = [cid for cid in data_b.get("need", []) if cid in data_a.get("have_duplicates", [])]

    color = 0x22C55E if (a_gets and b_gets) else 0x38BDF8
    summary = discord.Embed(
        title=f"🔄 Trade-Ergebnis: {data_a['user']} ↔ {data_b['user']}",
        description=(
            f"**{data_a['user']} bekommt:** {len(a_gets)} Karte(n)\n"
            f"**{data_b['user']} bekommt:** {len(b_gets)} Karte(n)\n\n"
            f"[➡️ Direkt auf der Web-Tauschbörse öffnen]({PAGES_URL}?u1={u1}&u2={u2})"
        ),
        color=color
    )
    summary.set_footer(text="Daten live von GitHub geladen")

    embeds = [summary]

    # Bis zu 9 Karten-Embeds (Discord erlaubt max. 10 Embeds pro Nachricht)
    def add_card_embeds(card_ids, receiver_name, badge_color):
        for cid in card_ids:
            if len(embeds) >= 10:
                break
            c = cards.get(cid, {"name": cid, "deck": "Unbekannt", "rarity": "?", "number": "-", "image": ""})
            em = discord.Embed(
                title=f"{c['name']}  ({c['rarity']})",
                description=f"Für **{receiver_name}**\nDeck: {c['deck']} • #{c['number']}",
                color=badge_color
            )
            if c.get("image"):
                em.set_thumbnail(url=c["image"])
            embeds.append(em)

    add_card_embeds(a_gets, data_a["user"], 0x38BDF8)
    add_card_embeds(b_gets, data_b["user"], 0xF59E0B)

    await interaction.followup.send(embeds=embeds)

@bot.event
async def on_ready():
    await tree.sync()
    print(f"Bot online als {bot.user} – Slash-Command /trade bereit!")

if __name__ == "__main__":
    bot.run(DISCORD_TOKEN)
