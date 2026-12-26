"""
Demandes de validation ATC : un salon dédié, ping Responsable ATC + Administrateur uniquement.
Configurable via /config-panel → Fréquences ATC.
"""

from __future__ import annotations

import os

import discord

import database as db

_RESP_NAMES = ("responsable atc", "responsable-atc", "resp. atc", "resp atc")
_ADMIN_NAMES = ("administrateur", "administrateurs", "admin")


def _clean(name: str) -> str:
    """Nom de rôle sans emojis ni séparateurs décoratifs, en minuscules."""
    kept = "".join(c if c.isalnum() or c in " .-" else " " for c in name.lower())
    return " ".join(kept.split()).strip(" .-")


async def validation_roles(guild: discord.Guild) -> list[discord.Role]:
    """Rôles Responsable ATC et Administrateur (configurés, sinon retrouvés par leur nom)."""
    conf = await db.get_guild_config(guild.id) or {}
    roles: list[discord.Role] = []
    for key, names in (("responsable_atc_role_id", _RESP_NAMES), ("admin_role_id", _ADMIN_NAMES)):
        found = [r for r in (guild.get_role(i) for i in db.parse_id_list(conf.get(key))) if r]
        if not found:
            found = [r for r in guild.roles if not r.managed and _clean(r.name) in names]
        roles += [r for r in found if r not in roles]
    return roles


async def validation_mentions(guild: discord.Guild | None) -> str:
    if not guild:
        return ""
    return " ".join(r.mention for r in await validation_roles(guild))


async def validation_channel(guild: discord.Guild | None):
    """Salon des validations ATC, avec repli sur les anciens salons tant qu'il n'est pas configuré."""
    if not guild:
        return None
    conf = await db.get_guild_config(guild.id) or {}
    for raw in (
        conf.get("validation_atc_channel_id"),
        os.getenv("CHANNEL_VALIDATION_ATC"),
        conf.get("atc_planning_mod_channel_id"),
        os.getenv("CHANNEL_RESP_ATC"),
    ):
        if raw and str(raw).isdigit():
            channel = guild.get_channel(int(raw))
            if channel:
                return channel
    return None


async def is_validator(member) -> bool:
    if not isinstance(member, discord.Member):
        return False
    if member.guild_permissions.administrator:
        return True
    ids = {r.id for r in await validation_roles(member.guild)}
    return any(r.id in ids for r in member.roles)