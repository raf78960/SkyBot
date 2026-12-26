"""
/credits, /stats, /classement : données lues en direct sur le site SkyCommunity Radar.
"""

from __future__ import annotations

import logging

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from cogs.site_outbox import SITE_API_SECRET, SITE_API_URL

log = logging.getLogger(__name__)
SKY_COLOR = 0x1E90FF
MEDALS = ("🥇", "🥈", "🥉")


class SiteError(Exception):
    """Message à montrer à la personne."""


async def _get(path: str) -> dict:
    if not SITE_API_URL or not SITE_API_SECRET:
        raise SiteError("Le bot n'est pas relié au site (SITE_API_URL / BOT_API_SECRET).")
    headers = {"Authorization": f"Bearer {SITE_API_SECRET}", "User-Agent": "SkyCommunityBot/1.0",
               "ngrok-skip-browser-warning": "true"}
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(f"{SITE_API_URL}{path}", headers=headers,
                                   timeout=aiohttp.ClientTimeout(total=20)) as resp:
                body = await resp.json(content_type=None)
                if resp.status == 200:
                    return body
                if resp.status == 404 and isinstance(body, dict) and "compte" in str(body.get("detail")):
                    raise SiteError(str(body["detail"]))
                log.warning("Site %s → HTTP %s", path, resp.status)
    except SiteError:
        raise
    except Exception as e:
        log.warning("Site %s : %s", path, e)
    raise SiteError("Le site ne répond pas pour le moment. Réessaie dans quelques instants.")


def _number(value) -> str:
    return f"{int(value or 0):,}".replace(",", " ")


def _rating(rating, reviews) -> str:
    if rating is None:
        return "Pas encore d'avis"
    stars = int(rating + 0.5)
    return f"{'★' * stars}{'☆' * (5 - stars)} **{str(rating).replace('.', ',')}/5** ({reviews} avis)"


def _hours(value) -> str:
    total = round((value or 0) * 60)
    return f"{total // 60} h {total % 60:02d}"


def _rank(entry: dict | None, ranked: int) -> str:
    if not entry or not entry.get("rank"):
        return "Non classé"
    return f"**{entry['rank']}ᵉ** sur {ranked}" if entry["rank"] > 1 else f"**1ᵉʳ** sur {ranked}"


class SiteStats(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @app_commands.command(name="credits", description="Mes crédits et ceux de ma compagnie")
    async def credits(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        try:
            data = await _get(f"/bot/members/{interaction.user.id}")
        except SiteError as e:
            await interaction.followup.send(f"❌ {e}", ephemeral=True)
            return
        embed = discord.Embed(title=f"💰 Crédits de {data['name']}", color=SKY_COLOR)
        embed.add_field(name="👤 Mon portefeuille", value=f"**{_number(data['wallet'])}** crédits", inline=False)
        company = data.get("company")
        embed.add_field(
            name=f"🏢 {company['name']}" if company else "🏢 Compagnie",
            value=f"**{_number(company['cash'])}** crédits sur le compte" if company else "Tu n'es dans aucune compagnie.",
            inline=False,
        )
        embed.set_thumbnail(url=interaction.user.display_avatar.url)
        await interaction.followup.send(embed=embed, ephemeral=True)

    @app_commands.command(name="stats", description="Mon classement, mes heures, mes étoiles et mon niveau")
    async def stats(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        try:
            data = await _get(f"/bot/members/{interaction.user.id}")
        except SiteError as e:
            await interaction.followup.send(f"❌ {e}", ephemeral=True)
            return
        embed = discord.Embed(title=f"📊 Statistiques de {data['name']}", color=SKY_COLOR)
        embed.add_field(name="⭐ Moyenne des avis", value=_rating(data["rating"], data["reviews"]), inline=False)
        pilot, atc = data.get("pilot"), data.get("atc")
        if pilot:
            embed.add_field(
                name="✈️ Pilote",
                value=(f"Classement : {_rank(pilot, data['pilots_ranked'])}\n"
                       f"Heures de vol : **{_hours(pilot['hours'])}** ({pilot['flights']} vols)\n"
                       f"Niveau : **{pilot.get('level') or '—'}**"),
                inline=True,
            )
        if atc:
            embed.add_field(
                name="🎧 Contrôleur",
                value=(f"Classement : {_rank(atc, data['atc_ranked'])}\n"
                       f"Heures de contrôle : **{_hours(atc['hours'])}**\n"
                       f"Niveau : **{data.get('atc_grade') or atc.get('level') or '—'}**"),
                inline=True,
            )
        embed.set_thumbnail(url=interaction.user.display_avatar.url)
        await interaction.followup.send(embed=embed, ephemeral=True)

    @app_commands.command(name="classement", description="Les 3 premiers du classement général")
    async def classement(self, interaction: discord.Interaction):
        await interaction.response.defer()
        try:
            data = await _get("/bot/leaderboard")
        except SiteError as e:
            await interaction.followup.send(f"❌ {e}")
            return
        embed = discord.Embed(title="🏆 Classement SkyCommunity", color=0xF5B301)
        for key, title, hours_label in (("pilots", "✈️ Pilotes", "de vol"), ("atc", "🎧 Contrôleurs", "de contrôle")):
            lines = []
            for medal, e in zip(MEDALS, data.get(key) or []):
                flights = f" · {e['flights']} vols" if key == "pilots" else ""
                lines.append(
                    f"{medal} **{discord.utils.escape_markdown(e['name'])}** — {e.get('level') or '—'}\n"
                    f"⏱️ {_hours(e['hours'])} {hours_label}{flights}\n"
                    f"{_rating(e.get('rating'), e.get('reviews'))}"
                )
            embed.add_field(name=title, value="\n\n".join(lines) or "Personne de classé pour l'instant.", inline=False)
        await interaction.followup.send(embed=embed)


async def setup(bot: commands.Bot):
    await bot.add_cog(SiteStats(bot))