"""Kora: la cita que el cliente aparta en la página de reservas.

Con la página guardando citas (el CRM manda `paginaReservas` en el contexto),
el cliente recibe un botón «Agendar cita» con su enlace personal, elige día y
hora en la página y la cita queda guardada SIN pasar por el chat. Aquí vive lo
que el agente necesita para no perderse:

- `recordar`: suma a su memoria la confirmación que mandó el CRM. Sin eso, el
  historial termina en el botón y el agente seguiría ofreciendo agendar.
- `confirma`: el cliente tocó «Sí, así está bien» (o contestó que sí a esa pregunta).
  Se le manda su tarjeta sin preguntarle al modelo.
- `pide_enlace` / `ya_dijo_cuando`: a quién se le manda el botón y a quién no.

Apagada (sin `paginaReservas`), nada de esto corre.
"""
from __future__ import annotations

import logging
import re
import unicodedata
from datetime import datetime, timedelta
from typing import Any

from app.crm import CrmError
from app.state import AppContext, Conversation, InboundMessage, utcnow

logger = logging.getLogger("nea.cita_pagina")

# Los tres textos los escribe el CRM (reserva-mensajes.ts y bot/enlace).
# Las segundas son las de antes del 31 dic: quien ya las recibió puede tocarlas.
PREGUNTAS_CITA = ("¿Así está bien tu cita?", "¿Nos confirmas que vienes?")
BOTONES_CITA = ("Sí, así está bien", "Confirmado")
MARCA_ENLACE = "[Agendar cita]"
MARCA_RESERVADA = "quedó agendada"

_AFIRMA = re.compile(
    r"^\W*(?:(?:s[ií]+|claro|ok(?:ay)?|dale|va|vaya|listo|perfecto|cabal|por supuesto|de una)\W+)*"
    r"(?:(?:as[ií] )?est[aá] (?:bien|perfecta?|correcta?)|as[ií] (?:es|mero)|as[ií]|correcta?|confirmad[oa]|confirmo|s[ií]+|claro(?: que si)?|ok(?:ay)?|dale|va|vaya|listo|perfecto|cabal|"
    r"por supuesto|de una|ah[ií] (?:estare|llego|voy)|si (?:voy|llego|vengo))(?:\W+gracias)?\W*$"
)
_PIDE_ENLACE = re.compile(r"\b(?:link|enlace|boton)\b")


def _plano(texto: str) -> str:
    sin = unicodedata.normalize("NFKD", texto or "")
    return "".join(c for c in sin if not unicodedata.combining(c)).lower()


def activa(context: dict[str, Any] | None) -> bool:
    return isinstance((context or {}).get("paginaReservas"), dict)


def cita_vigente(context: dict[str, Any] | None) -> dict[str, Any] | None:
    booking = (context or {}).get("booking")
    nxt = booking.get("next") if isinstance(booking, dict) else None
    return nxt if isinstance(nxt, dict) else None


async def recordar(ctx: AppContext, conv: Conversation, context: dict[str, Any]) -> bool:
    """Suma la confirmación de la página al historial, una sola vez."""
    if not activa(context) or cita_vigente(context) is None:
        return False
    ultima = context["paginaReservas"].get("ultima")
    texto = ultima.get("mensaje") if isinstance(ultima, dict) else None
    if not isinstance(texto, str) or not texto.strip():
        return False
    try:
        cuando = datetime.fromisoformat(str(ultima.get("en")).replace("Z", "+00:00"))
        if utcnow() - cuando > timedelta(days=30):
            return False
    except (ValueError, TypeError):
        return False
    previos = await ctx.store.recent_messages(conv.id, 300)
    if any(m.role == "assistant" and m.content == texto for m in previos):
        return False
    await ctx.store.add_message(conv.id, "assistant", texto)
    # Lo que se le ofreció por chat ya no aplica, y no hay nada que perseguir.
    await ctx.store.clear_offered_slots(conv.id)
    await ctx.store.update_conversation(
        conv.id, phase="cerrada", followup_due_at=None, greeted=True
    )
    conv.phase = "cerrada"
    conv.followup_due_at = None
    conv.greeted = True
    logger.info("conversación %s: apartó su cita desde la página", conv.id)
    return True


def confirma(inbound: list[InboundMessage], previos: list[Any]) -> bool:
    """¿Este mensaje contesta que sí a «¿Así está bien tu cita?»?

    El botón vale aunque lo toque días después; escrito, solo si esa pregunta
    fue lo último que se le dijo.
    """
    textos = [(m.text or "").strip() for m in inbound]
    if not textos or not all(textos):
        return False
    if all(m.type in ("interactive", "button") and t in BOTONES_CITA for m, t in zip(inbound, textos)):
        return True
    ultimo = next((m.content or "" for m in reversed(previos) if m.role == "assistant"), "")
    return any(p in ultimo for p in PREGUNTAS_CITA) and all(_AFIRMA.match(_plano(t)) for t in textos)


async def solo_tarjeta(ctx: AppContext, crm_conv_id: str, pie: str) -> bool:
    """La cita recién hecha por el chat: la imagen con todo el texto debajo. ¿Salió?"""
    try:
        await ctx.crm.mandar_tarjeta(crm_conv_id, pie)
        return True
    except CrmError as exc:
        logger.warning("no salió la imagen de la cita del chat (%s) — va en texto", exc)
        return False


async def mandar_tarjeta(ctx: AppContext, crm_conv_id: str, cita: dict[str, Any]) -> str | None:
    """La tarjeta de la cita. Devuelve lo que recibió, o None si no salió nada."""
    try:
        return await ctx.crm.mandar_tarjeta(crm_conv_id)
    except CrmError as exc:
        logger.warning("no salió la tarjeta de la cita (%s) — va en texto", exc)
    texto = (
        f"¡Listo! Te esperamos: {cita.get('label') or 'tu cita sigue en pie'}. "
        "Si necesitas moverla o cancelarla, escríbenos por aquí."
    )
    try:
        await ctx.crm.send_message(crm_conv_id, texto)
    except CrmError as exc:
        logger.warning("tampoco salió el texto (%s)", exc)
        return None
    return texto


_DE_LA_LISTA = re.compile(r"\?|👇|\b(?:toca|toque|elige|elegir|escoge|lista|menu|servicios?|barberos?|boton)\b")


def solo_saludo(saludo: str | None) -> str | None:
    """El saludo sin las frases de la lista («¿Qué servicio quieres? Toca…»).

    El modelo escribe la bienvenida para el menú; encima del botón de la página
    esas frases mandarían al cliente a tocar algo que no está.
    """
    frases = re.findall(r"[^.!?\n]+[.!?]*(?:\s*[^\w\s¿¡.!?]+)?", saludo or "")
    quedan = [f.strip() for f in frases if f.strip() and not _DE_LA_LISTA.search(_plano(f))]
    return " ".join(quedan) or None


def pide_enlace(texto: str | None) -> bool:
    return bool(_PIDE_ENLACE.search(_plano(texto or "")))


def enlace_en_flujo(mensajes: list[Any], cierres: tuple[str, ...]) -> bool:
    """¿Ya le mandamos el botón en este pedido (desde la última cita cerrada)?"""
    for m in reversed(mensajes):
        if m.role != "assistant":
            continue
        contenido = m.content or ""
        if any(f in contenido for f in cierres):
            return False
        if MARCA_ENLACE in contenido:
            return True
    return False


PAUSA_PLATICA = timedelta(hours=6)


def de_ahora(mensajes: list[Any]) -> list[Any]:
    """Los mensajes de ESTA plática: desde el último silencio de 6 horas.

    Kora (31 dic, en vivo): el «viernes» que dijo la semana pasada, o el botón
    de aquel día (dura 23 horas), no deciden si hoy le toca el botón.
    """
    i = len(mensajes) - 1
    while i > 0 and mensajes[i].created_at - mensajes[i - 1].created_at < PAUSA_PLATICA:
        i -= 1
    return mensajes[max(i, 0):]


NOTA_ENLACE = (
    "Al cliente ya le llegó el botón «Agendar cita», que abre la página donde aparta su cita él "
    "solo. NUNCA escribas una dirección ni un enlace, y no digas que su cita quedó guardada: "
    "cuando la aparte ahí, aparece en CONTEXTO ACTUAL. Si sigue escribiendo por aquí (dice un "
    "servicio, un día o una hora), agéndalo por este chat como siempre, sin insistirle con el botón. "
    "Si saluda otra vez, pregunta qué servicios hay o los precios de todo, pide el enlace o dice que "
    "no le abre, llama show_services: le manda el botón de nuevo."
)
