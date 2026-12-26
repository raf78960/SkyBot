"""Messages privés Discord : ce que la cloche du site affiche (et quelques alertes en plus) part aussi en MP.

Rien n'est envoyé directement : on dépose des messages « membre » dans l'outbox (lib/bot), que le bot distribue.
Chaque message a une clé unique (collection dm_sent) pour n'être envoyé qu'une fois. Rien d'antérieur à la première
mise en service n'est envoyé.
"""

import asyncio
import logging
import os
from datetime import timedelta

from lib import activity, atc_levels, badges, companies, meetings
from lib.bot import link, notify
from lib.db import db, world
from lib.discord_roles import access_of
from lib.engine import ABANDON_S, abandon_at, aware, utcnow

log = logging.getLogger(__name__)

SWEEP_S = float(os.environ.get("DM_SWEEP_SECONDS", "60"))
WARN_AFTER_S = 5 * 60  # posé et immobile depuis 5 min -> avertissement avant l'annulation (20 min)
# alertes des salons responsables recopiées en MP à chaque responsable concerné et aux administrateurs
LEAD_KINDS = {"absence_demande": "📝 Demande d'absence à valider", "absence_frequente": "⚠️ Absences fréquentes",
              "activite_demande": "🔁 Demande de réactivation à valider", "activite_suspension": "📉 Membre suspendu",
              "activite_inactif": "💤 Membre inactif"}
_PUBLIC = {"_id": 0, "password_hash": 0}


async def push(key: str, discord_id: str | None, title: str, body: str, path: str | None = None) -> None:
    """Un MP, une seule fois par `key` et par destinataire."""
    if not discord_id:
        return
    key = f"{discord_id}:{key}"
    if await db.dm_sent.find_one({"key": key}, {"_id": 1}):
        return
    await notify("mp", "membre", f"**{title}**\n{body}", {"title": title, "body": body}, str(discord_id), path=path)
    await db.dm_sent.insert_one({"key": key, "at": utcnow()})


async def _members() -> list[dict]:
    return await db.users.find({"discord_id": {"$nin": [None, ""]}, "disabled": {"$ne": True}}, _PUBLIC).to_list(5000)


async def to_leads(kind: str, payload: dict, text: str, path: str | None = None) -> None:
    """Responsables concernés (Pilotes / ATC) et administrateurs."""
    if kind not in LEAD_KINDS or world() is not None:
        return
    kinds = payload.get("kinds") or [payload.get("kind")]
    kinds = [k for k in kinds if k in activity.KINDS]
    ref = payload.get("absence_id") or payload.get("user_id")
    for u in await _members():
        if u.get("id") == payload.get("user_id"):
            continue
        if access_of(u)["admin"] or any(activity.can_manage(u, k) for k in kinds):
            await push(f"lead-{kind}-{ref}-{utcnow():%Y%m%d}", u["discord_id"], LEAD_KINDS[kind], text, path)


async def _bell(u: dict) -> list[dict]:
    """Les lignes de la cloche qui méritent un MP."""
    from routers.community import _interactions
    from routers.reports import report_notifications

    items: list[dict] = []
    for i in await _interactions(u):
        items.append({"id": f"review-{i.flight_id}-{i.target_id}", "title": f"Avis à laisser — {i.callsign}",
                      "body": f"{i.target_name} · avant le {i.deadline.strftime('%d/%m à %H:%M')} UTC",
                      "at": i.at, "href": "/profile"})
    async for r in db.reviews.find({"target_id": u["id"], "status": "accepted",
                                    "decided_at": {"$gte": utcnow() - timedelta(days=2)}}, {"_id": 0}):
        items.append({"id": f"review-received-{r['id']}", "title": "Nouvel avis reçu",
                      "body": f"{r['author_name']} · vol {r['callsign']} · {r['rating']}/5", "at": r["decided_at"],
                      "href": f"/pilotes/{u['id']}"})
    async for f in db.flights.find({"pilot_id": u["id"], "phase": "annule",
                                    "abandoned_at": {"$gte": utcnow() - timedelta(days=2)}},
                                   {"_id": 0, "id": 1, "callsign": 1, "abandoned_at": 1}):
        items.append({"id": f"abandoned-{f['id']}", "title": f"Vol {f['callsign']} annulé",
                      "body": "Posé mais sans aucun mouvement pendant 20 minutes : le vol a été annulé.",
                      "at": f["abandoned_at"], "href": f"/flights/{f['id']}"})
    items += badges.notifications(u)
    items += await companies.notifications(u)
    items += [e for e in await meetings.notifications(u) if not e["id"].startswith("event-new-")]
    items += await report_notifications(u)
    return items


async def _atc_level(u: dict) -> None:
    if not access_of(u)["atc"]:
        return
    lv = await atc_levels.level_of(u)
    before = u.get("dm_atc_level")
    if before == lv["level"]:
        return
    await db.users.update_one({"id": u["id"]}, {"$set": {"dm_atc_level": lv["level"]}})
    if before and lv["level"] > before and not lv["free"]:
        await push(f"atc-level-{lv['level']}", u["discord_id"], "🎖️ Nouveau niveau ATC",
                   f"Bravo, tu es maintenant contrôleur {lv['name']} !", "/profile")


async def _stopped_flights(members: dict[str, dict]) -> None:
    now = utcnow()
    async for f in db.flights.find({"phase": {"$in": ["atterrissage", "roulage_arrivee"]}}, {"_id": 0}):
        gone = abandon_at(f)
        u = members.get(f.get("pilot_id"))
        if not gone or not u or not (timedelta(0) < gone - now <= timedelta(seconds=ABANDON_S - WARN_AFTER_S)):
            continue
        minutes = max(1, round((gone - now).total_seconds() / 60))
        await push(f"stopped-{f['id']}-{int(gone.timestamp())}", u["discord_id"], f"⏱️ Vol {f['callsign']} à l'arrêt",
                   f"Ton avion est posé et ne bouge plus. Sans action de ta part, le vol sera annulé dans "
                   f"environ {minutes} min.", f"/flights/{f['id']}")


async def sweep() -> None:
    marker = await db.dm_sent.find_one({"key": "__start__"}, {"_id": 0})
    if not marker:
        marker = {"key": "__start__", "at": utcnow()}
        await db.dm_sent.insert_one(dict(marker))
    start = aware(marker["at"])
    users = await _members()
    members = {u["id"]: u for u in users}
    await _stopped_flights(members)
    pending = await db.reviews.find({"status": "pending"}, {"_id": 0}).to_list(100)
    for u in users:
        try:
            for it in await _bell(u):
                at = aware(it.get("at"))
                if at and at >= start:
                    body = it.get("body") or ""
                    await push(it["id"], u["discord_id"], it["title"], body, it.get("href"))
            if access_of(u)["admin"]:
                for r in pending:
                    if u["id"] in (r["author_id"], r["target_id"]) or aware(r["created_at"]) < start:
                        continue
                    await push(f"review-todo-{r['id']}", u["discord_id"], "⭐ Avis à valider",
                               f"{r['author_name']} → {r['target_name']} · {r['rating']}/5", "/admin")
            await _atc_level(u)
        except Exception:  # un membre en erreur ne doit pas priver les autres
            log.exception("MP : membre %s", u.get("id"))


async def run_forever() -> None:
    if not os.environ.get("BOT_API_SECRET"):
        return  # pas de bot relié : rien à déposer
    await asyncio.sleep(10)
    while True:
        try:
            await sweep()
        except Exception:
            log.exception("MP : balayage impossible")
        await asyncio.sleep(SWEEP_S)