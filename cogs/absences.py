"""
Absences du staff (Discord) et rôle « Absent ».

- /absence ou le bouton du panel : déclaration (dates + motif).
- Le rôle temporaire « Absent » est donné pendant toute l'absence et retiré dès qu'elle est terminée.
- /absence-fin : retour anticipé. /absences : liste. /absence-panel : publie le panel.
Les absences du site (cogs/site_outbox.py) sont enregistrées dans la même table et suivent la même règle.

Configuration : /config-panel → Absences.
"""

from __future__ import annotations

import logging
from datetime import date, datetime
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import commands, tasks

import database as db
from cogs.validation import _clean, validation_roles
from config import TIMEZONE

log = logging.getLogger(__name__)

MAX_DAYS = 90


def _today() -> date:
    return datetime.now(ZoneInfo(TIMEZONE)).date()


def _fr(iso: str) -> str:
    return date.fromisoformat(iso).strftime("%d/%m/%Y")


def _parse(text: str) -> date | None:
    for fmt in ("%d/%m/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(text.strip(), fmt).date()
        except ValueError:
            pass
    return None


async def _get_member(guild: discord.Guild, user_id: int) -> discord.Member | None:
    member = guild.get_member(user_id)
    if member:
        return member
    try:
        return await guild.fetch_member(user_id)
    except discord.HTTPException:
        return None


async def _apply_temp_role(guild: discord.Guild, user_id: int, conf: dict, add: bool) -> str | None:
    """Donne ou retire le rôle « Absent ». Retourne None si c'est fait, sinon la raison de l'échec."""
    role_id = conf.get("absence_temp_role_id")
    role = guild.get_role(int(role_id)) if role_id else None
    if role is None:  # pas configuré : on retrouve le rôle par son nom
        role = next((r for r in guild.roles if not r.managed and _clean(r.name) in ("absent", "absence", "en absence")), None)
    if role is None:
        return "Le rôle temporaire « Absent » n'est pas configuré (/config-panel → Absences)."
    member = await _get_member(guild, user_id)
    if member is None:
        return "Membre introuvable sur le serveur."
    if (role in member.roles) == add:
        return None
    try:
        if add:
            await member.add_roles(role, reason="Début d'absence")
        else:
            await member.remove_roles(role, reason="Fin d'absence")
    except discord.Forbidden:
        return (f"Le bot ne peut pas gérer le rôle {role.name} : il lui faut « Gérer les rôles » "
                "et son rôle doit être placé au-dessus.")
    except discord.HTTPException as e:
        return f"Discord a refusé : {e}"
    return None


async def refresh_member_absence(guild: discord.Guild, user_id: int) -> str | None:
    """Met le rôle « Absent » en accord avec les absences du membre, puis clôt celles qui sont passées."""
    today = _today().isoformat()
    rows = [a for a in await db.list_active_absences(guild.id) if a["user_id"] == user_id]
    absent = any(a["start_date"] <= today <= a["end_date"] for a in rows)
    ended = [a for a in rows if a["end_date"] < today]
    conf = await db.get_guild_config(guild.id) or {}
    error = await _apply_temp_role(guild, user_id, conf, add=absent)
    # En cas d'échec du retrait, l'absence reste active pour réessayer au tour suivant
    if not error or (ended and await _get_member(guild, user_id) is None):
        for a in ended:
            await db.expire_absence(a["id"])
    return error


async def _can_declare(member: discord.Member) -> bool:
    if member.guild_permissions.administrator:
        return True
    conf = await db.get_guild_config(member.guild.id) or {}
    allowed = set(db.parse_id_list(conf.get("absence_role_ids")))
    if not allowed:  # pas encore configuré : au moins les responsables
        allowed = {r.id for r in await validation_roles(member.guild)}
    return any(r.id in allowed for r in member.roles)


async def _log(guild: discord.Guild, embed: discord.Embed, ping: bool = False) -> None:
    conf = await db.get_guild_config(guild.id) or {}
    channel_id = conf.get("absence_log_channel_id")
    channel = guild.get_channel(int(channel_id)) if channel_id else None
    if channel is None:
        return
    content = None
    if ping:
        roles = [guild.get_role(i) for i in db.parse_id_list(conf.get("absence_ping_role_ids"))]
        content = " ".join(r.mention for r in roles if r) or None
    try:
        await channel.send(content=content, embed=embed,
                           allowed_mentions=discord.AllowedMentions(roles=True, users=False))
    except discord.HTTPException as e:
        log.warning("Log absence : %s", e)


class AbsenceModal(discord.ui.Modal, title="Déclarer une absence"):
    start = discord.ui.TextInput(label="Premier jour (JJ/MM/AAAA)", max_length=10)
    end = discord.ui.TextInput(label="Dernier jour (JJ/MM/AAAA)", max_length=10)
    reason = discord.ui.TextInput(label="Motif", style=discord.TextStyle.paragraph, min_length=3, max_length=300)

    def __init__(self):
        super().__init__()
        self.start.default = _today().strftime("%d/%m/%Y")

    async def on_submit(self, interaction: discord.Interaction):
        start, end = _parse(self.start.value), _parse(self.end.value)
        today = _today()
        if not start or not end:
            error = "Dates invalides : utilise le format JJ/MM/AAAA."
        elif start < today:
            error = "Une absence se déclare à partir d'aujourd'hui."
        elif end < start:
            error = "Le dernier jour doit être après le premier."
        elif (end - start).days + 1 > MAX_DAYS:
            error = f"Une absence dure {MAX_DAYS} jours au maximum."
        else:
            error = None
        if error:
            await interaction.response.send_message(f"❌ {error}", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)
        guild, user = interaction.guild, interaction.user
        for a in await db.list_active_absences(guild.id):
            if a["user_id"] == user.id and a["start_date"] <= end.isoformat() and a["end_date"] >= start.isoformat():
                await interaction.followup.send(
                    f"❌ Tu as déjà une absence du {_fr(a['start_date'])} au {_fr(a['end_date'])}.", ephemeral=True)
                return

        await db.create_absence(guild.id, user.id, self.reason.value.strip(), start.isoformat(), end.isoformat())
        role_error = await refresh_member_absence(guild, user.id)

        embed = discord.Embed(title="🏖️ Absence déclarée", color=discord.Color.orange(),
                              description=f"{user.mention} — du **{start:%d/%m/%Y}** au **{end:%d/%m/%Y}**")
        embed.add_field(name="Motif", value=self.reason.value.strip(), inline=False)
        if role_error:
            embed.add_field(name="⚠️ Rôle Absent", value=role_error, inline=False)
        await _log(guild, embed, ping=True)

        note = f"\n⚠️ {role_error}" if role_error else (
            "" if start <= today else "\nLe rôle Absent te sera donné automatiquement le premier jour.")
        await interaction.followup.send(
            f"✅ Absence enregistrée du {start:%d/%m/%Y} au {end:%d/%m/%Y}.{note}", ephemeral=True)


async def _open_modal(interaction: discord.Interaction) -> None:
    if not isinstance(interaction.user, discord.Member) or not await _can_declare(interaction.user):
        await interaction.response.send_message("🚫 Les absences sur Discord sont réservées au staff.", ephemeral=True)
        return
    await interaction.response.send_modal(AbsenceModal())


class AbsencePanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Déclarer une absence", emoji="🏖️", style=discord.ButtonStyle.primary,
                       custom_id="absence_panel:declare")
    async def declare(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _open_modal(interaction)


class Absences(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    async def cog_load(self):
        self.bot.add_view(AbsencePanelView())
        self.watch.start()

    def cog_unload(self):
        self.watch.cancel()

    @tasks.loop(minutes=1)
    async def watch(self):
        """Donne le rôle au début, le retire à la fin."""
        try:
            rows = await db.list_active_absences()
            for guild_id, user_id in {(a["guild_id"], a["user_id"]) for a in rows}:
                guild = self.bot.get_guild(guild_id)
                if guild:
                    error = await refresh_member_absence(guild, user_id)
                    if error:
                        log.warning("Rôle Absent (%s) : %s", user_id, error)
        except Exception:
            log.exception("Suivi des absences")

    @watch.before_loop
    async def before_watch(self):
        await self.bot.wait_until_ready()

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        if await db.get_active_absence_for_user(member.guild.id, member.id):
            await refresh_member_absence(member.guild, member.id)

    @app_commands.command(name="absence", description="Déclarer une absence (staff)")
    @app_commands.guild_only()
    async def absence(self, interaction: discord.Interaction):
        await _open_modal(interaction)

    @app_commands.command(name="absence-fin", description="Terminer ou annuler mon absence")
    @app_commands.guild_only()
    async def absence_end(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        guild, user = interaction.guild, interaction.user
        rows = [a for a in await db.list_active_absences(guild.id) if a["user_id"] == user.id]
        if not rows:
            await interaction.followup.send("Tu n'as aucune absence en cours ou prévue.", ephemeral=True)
            return
        today = _today().isoformat()
        current = [a for a in rows if a["start_date"] <= today] or rows
        for a in current:
            await db.cancel_absence(a["id"])
        error = await refresh_member_absence(guild, user.id)
        await _log(guild, discord.Embed(title="👋 Fin d'absence", color=discord.Color.green(),
                                        description=f"{user.mention} a mis fin à son absence."))
        await interaction.followup.send(
            f"⚠️ {error}" if error else "✅ Absence terminée, bon retour !", ephemeral=True)

    @app_commands.command(name="absences", description="Absences en cours et prévues (responsables)")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_roles=True)
    async def absences_list(self, interaction: discord.Interaction):
        rows = sorted(await db.list_active_absences(interaction.guild.id), key=lambda a: a["start_date"])
        text = "\n".join(f"<@{a['user_id']}> — du {_fr(a['start_date'])} au {_fr(a['end_date'])} · {a['motif'][:80]}"
                         for a in rows) or "Aucune absence."
        await interaction.response.send_message(
            embed=discord.Embed(title="🏖️ Absences", description=text[:4000], color=discord.Color.orange()),
            ephemeral=True)

    @app_commands.command(name="absence-panel", description="Publier le panel des absences")
    @app_commands.guild_only()
    @app_commands.default_permissions(administrator=True)
    async def absence_panel(self, interaction: discord.Interaction):
        embed = discord.Embed(title="🏖️ Absences du staff", color=discord.Color.orange(),
                              description="Clique sur le bouton pour déclarer une absence. "
                                          "Le rôle Absent est géré automatiquement.")
        message = await interaction.channel.send(embed=embed, view=AbsencePanelView())
        await db.set_absence_panel(interaction.guild.id, interaction.channel.id, message.id)
        await interaction.response.send_message("✅ Panel publié.", ephemeral=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(Absences(bot))