"""Kora — modo dueño.

Los números de OWNER_WA_IDS no son clientes. Cuando el dueño le escribe al
número del negocio:

- «hola» / «buenos días» → el resumen de la agenda de HOY (quién viene, qué
  se canceló, qué está bloqueado). Texto fijo armado aquí, no por el modelo.
- «agenda de mañana», «¿qué tengo el sábado?» → el resumen de ese día.
- «no voy a estar el martes de 2 a 3», «José no viene el sábado» → bloquea
  esa franja; nadie la puede agendar. «ya voy a estar el martes» la libera.

Y cada vez que un cliente agenda, mueve o cancela, se le avisa al dueño si
su ventana de 24 h está abierta (escribió en las últimas 24 h): ese mensaje
no se cobra aparte. Con la ventana cerrada no se manda nada (haría falta una
plantilla pagada); lo ve igual en la agenda o al saludar.
"""
from __future__ import annotations

import json
import logging
import re
import unicodedata
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo

from app.config import canonical_identity
from app.crm import CrmError
from app.formato import a_whatsapp
from app.llm import LlmExhausted
from app.prompt import calendario
from app.state import AppContext, Conversation, utcnow

logger = logging.getLogger("nea.dueno")

Enviar = Callable[[AppContext, int, str, str], Awaitable[bool]]

_DIAS = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
_MESES = [
    "enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto",
    "septiembre", "octubre", "noviembre", "diciembre",
]

# Ventana de WhatsApp: 24 h desde el último mensaje del dueño; margen de 10 min.
VENTANA = timedelta(hours=23, minutes=50)


def es_dueno(settings: Any, identity: str) -> bool:
    duenos = getattr(settings, "owner_identities", frozenset())
    return bool(duenos) and canonical_identity(identity) in duenos


_PALABRAS_SALUDO = {
    "hola", "ola", "holaa", "buenos", "buenas", "buen", "dia", "dias", "tarde", "tardes",
    "noche", "noches", "que", "tal", "onda", "hey", "saludos", "kora", "cora",
}


def en_modo_cliente(ctx: AppContext, identity: str) -> bool:
    return canonical_identity(identity) in getattr(ctx, "modo_cliente", set())


MODO_CLIENTE_DURA = timedelta(hours=12)


async def modo_cliente_vigente(ctx: AppContext, identity: str, conversation_id: int) -> bool:
    """¿Está probando como cliente? Lo dice su último /cliente o /dueno del historial.

    Así un redeploy no lo regresa a modo dueño a media prueba. El modo cliente
    dura 12 horas desde el /cliente: al otro día su «buenos días» vuelve a
    darle la agenda.
    """
    ident = canonical_identity(identity)
    modos = getattr(ctx, "modo_cliente", None)
    try:
        mensajes = await ctx.store.recent_messages(conversation_id, 200)
    except Exception:
        return en_modo_cliente(ctx, identity)
    ahora = datetime.now(timezone.utc)
    for m in reversed(mensajes):
        if m.role != "user":
            continue
        t = (m.content or "").strip().lower()
        if t in ("/dueno", "/dueño"):
            if modos is not None:
                modos.discard(ident)
            return False
        if t == "/cliente":
            creado = m.created_at if m.created_at.tzinfo else m.created_at.replace(tzinfo=timezone.utc)
            vigente = ahora - creado < MODO_CLIENTE_DURA
            if modos is not None:
                (modos.add if vigente else modos.discard)(ident)
            return vigente
    return en_modo_cliente(ctx, identity)


def cambiar_modo(ctx: AppContext, identity: str, texto: str) -> str | None:
    """«/cliente» → el dueño prueba como cliente; «/dueno» → vuelve. None si no es comando."""
    modos = getattr(ctx, "modo_cliente", None)
    if modos is None:
        return None
    t = (texto or "").strip().lower()
    ident = canonical_identity(identity)
    if t == "/cliente":
        modos.add(ident)
        return (
            "🧪 Modo cliente: desde ahora te atiendo como a un cliente, para que "
            "pruebes. Lo que agendes te llega también como aviso. Escribí /dueno para volver."
        )
    if t in ("/dueno", "/dueño"):
        modos.discard(ident)
        return "👔 Modo dueño otra vez. Escribí «hola» para ver tu agenda."
    return None


def es_saludo(texto: str) -> bool:
    """«hola», «Buenos días!», «buenas tardes Kora ☀️» → True; una pregunta o un pedido → False."""
    plano = unicodedata.normalize("NFD", (texto or "").lower())
    plano = "".join(c for c in plano if not unicodedata.combining(c))
    palabras = re.findall(r"[a-zñ]+", plano)
    return 0 < len(palabras) <= 5 and all(p in _PALABRAS_SALUDO for p in palabras)


def _zona(ctx: AppContext) -> ZoneInfo:
    try:
        return ZoneInfo(getattr(ctx.settings, "agent_timezone", "") or "America/Guatemala")
    except Exception:
        return ZoneInfo("America/Guatemala")


def _hora12(hhmm: str) -> str:
    try:
        h, m = (int(x) for x in hhmm.split(":")[:2])
    except ValueError:
        return hhmm
    if h == 24:
        h = 0
    sufijo = "a. m." if h < 12 else "p. m."
    return f"{h % 12 or 12}:{m:02d} {sufijo}"


def _fin(hhmm: str, minutos: int) -> str:
    h, m = (int(x) for x in hhmm.split(":")[:2])
    total = h * 60 + m + minutos
    return f"{min(total, 24 * 60) // 60:02d}:{total % 60:02d}"


def titulo_dia(fecha: str, hoy: str) -> str:
    d = datetime.fromisoformat(fecha).date()
    h = datetime.fromisoformat(hoy).date()
    nombre = f"{_DIAS[d.weekday()]} {d.day} de {_MESES[d.month - 1]}"
    if d == h:
        return f"hoy {nombre}"
    if (d - h).days == 1:
        return f"mañana {nombre}"
    return nombre


def el_dia(fecha: str, hoy: str) -> str:
    """Para una frase: «hoy martes 1 de diciembre», «mañana miércoles 2…», «el viernes 4…»."""
    t = titulo_dia(fecha, hoy)
    return t if t.startswith(("hoy ", "mañana ")) else f"el {t}"


def saludo_por_hora(ahora: datetime) -> str:
    if ahora.hour < 12:
        return "¡Buenos días! ☀️"
    if ahora.hour < 19:
        return "¡Buenas tardes! 👋"
    return "¡Buenas noches! 🌙"


def resumen(data: dict[str, Any]) -> str:
    """La agenda de uno o varios días, lista para WhatsApp."""
    hoy = str(data.get("hoy") or data.get("desde"))
    desde = str(data.get("desde"))
    hasta = str(data.get("hasta") or desde)
    citas = list(data.get("citas") or [])
    bloqueos = list(data.get("bloqueos") or [])
    dias: list[str] = []
    d = datetime.fromisoformat(desde).date()
    fin = datetime.fromisoformat(hasta).date()
    while d <= fin:
        dias.append(d.isoformat())
        d += timedelta(days=1)

    bloques: list[str] = []
    for dia in dias:
        lineas = [f"📅 *{titulo_dia(dia, hoy)[:1].upper() + titulo_dia(dia, hoy)[1:]}*"]
        del_dia = sorted((c for c in citas if c.get("fecha") == dia), key=lambda c: c.get("hora") or "")
        activas = [c for c in del_dia if c.get("estado") != "cancelada"]
        canceladas = [c for c in del_dia if c.get("estado") == "cancelada"]
        for c in activas:
            marca = {"realizada": "✔️", "no_show": "⚠️ No llegó:"}.get(str(c.get("estado")), "✅")
            lineas.append(f"{marca} {_hora12(str(c.get('hora')))} — {_quien(c)}")
        for c in canceladas:
            lineas.append(f"❌ Canceló: {_hora12(str(c.get('hora')))} — {_quien(c)}")
        for b in sorted((b for b in bloqueos if b.get("fecha") == dia), key=lambda b: b.get("hora") or ""):
            ini = str(b.get("hora"))
            fin_b = _fin(ini, int(b.get("duracionMin") or 0))
            tramo = "todo el día" if ini == "00:00" and fin_b == "24:00" else f"de {_hora12(ini)} a {_hora12(fin_b)}"
            quien = f" ({b['barbero']})" if b.get("barbero") else ""
            lineas.append(f"🚫 Bloqueado {tramo}{quien}")
        if len(lineas) == 1:
            lineas.append("Sin citas por ahora.")
        elif activas:
            lineas.append(f"Total: {len(activas)} cita{'s' if len(activas) != 1 else ''}.")
        elif canceladas:
            lineas.append("No queda ninguna cita activa.")
        bloques.append("\n".join(lineas))
    return "\n\n".join(bloques)


def _quien(c: dict[str, Any]) -> str:
    partes = [str(c.get("cliente") or "Cliente sin nombre")]
    if c.get("servicio"):
        partes.append(str(c["servicio"]))
    if c.get("barbero"):
        partes.append(f"con {c['barbero']}")
    return " · ".join(partes)


AYUDA = (
    "Podés escribirme «agenda de mañana», «¿qué tengo el sábado?» o "
    "«no voy a estar el martes de 2 a 3» y lo bloqueo."
)


AYUDA_LLEGADAS = " Y si entra alguien sin cita, decime «entró uno, corte»."


# --- Herramientas del modo dueño --------------------------------------------

TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "ver_agenda",
            "description": "Las citas, cancelaciones y bloqueos de uno o varios días (máximo 14).",
            "parameters": {
                "type": "object",
                "properties": {
                    "desde": {"type": "string", "description": "AAAA-MM-DD"},
                    "hasta": {"type": "string", "description": "AAAA-MM-DD; igual a desde para un día"},
                },
                "required": ["desde"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "bloquear_horario",
            "description": (
                "El dueño (o un barbero) NO va a estar: bloquea esa franja para que "
                "nadie agende. Sin desde/hasta = el día entero."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "fecha": {"type": "string", "description": "AAAA-MM-DD"},
                    "desde": {"type": "string", "description": "HH:MM en 24 h (14:00 = 2 p. m.)"},
                    "hasta": {"type": "string", "description": "HH:MM en 24 h; 24:00 = fin del día"},
                    "barbero": {"type": "string", "description": "solo si nombró a un barbero; sin él, se bloquea a todos"},
                    "motivo": {"type": "string"},
                },
                "required": ["fecha"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "desbloquear_horario",
            "description": "Quita los bloqueos de esa franja (ya va a estar). Sin desde/hasta = todo el día.",
            "parameters": {
                "type": "object",
                "properties": {
                    "fecha": {"type": "string", "description": "AAAA-MM-DD"},
                    "desde": {"type": "string", "description": "HH:MM en 24 h"},
                    "hasta": {"type": "string", "description": "HH:MM en 24 h"},
                    "barbero": {"type": "string"},
                },
                "required": ["fecha"],
            },
        },
    },
]

TOOLS_LLEGADAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "apuntar_llegada",
            "description": (
                "Entró un cliente SIN cita y lo está atendiendo (o lo atendió hace un rato): lo apunta en "
                "la agenda y ese rato queda ocupado. Solo para HOY."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "servicio": {"type": "string", "description": "qué se va a hacer, como lo dijo: «corte más barba», «cejas»; si es un niño, «corte de niño». Omitir si no lo dijo"},
                    "hora": {"type": "string", "description": "HH:MM en 24 h, SOLO si dijo a qué hora entró («entró a la 1 y cuarto» = 13:15). Omitir = ahorita"},
                    "nombre": {"type": "string", "description": "solo si dijo cómo se llama"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "quitar_llegada",
            "description": "Se equivocó o la persona se fue: quita a quien apuntó hoy sin cita. Sin hora = el último.",
            "parameters": {
                "type": "object",
                "properties": {"hora": {"type": "string", "description": "HH:MM en 24 h"}},
            },
        },
    },
]

PROMPT_LLEGADAS = """
- Apuntar a quien entra SIN cita («entró alguien a cortarse el pelo», «ingresó uno, corte más barba», «estoy atendiendo a uno de cejas»): apuntar_llegada, de una, sin pedirle confirmación. Si no dijo el servicio, llamala igual sin servicio y preguntale con las opciones que te devuelva. No le pidás el nombre.
- «Me equivoqué, no entró nadie» o «se fue»: quitar_llegada. Si cambió el servicio («al final fue solo corte»): quitar_llegada y luego apuntar_llegada con la misma hora.
- «Estoy ocupado hasta las 3» (sin decir servicio): bloquear_horario de hoy, desde la hora de ahora hasta las 15:00."""

PROMPT = """Sos Kora, la asistente del negocio, hablando con el DUEÑO (no con un cliente). Hablás de vos, corto y claro, como por WhatsApp.

Lo que podés hacer por él:
- Ver la agenda de un día o de varios: ver_agenda.
- Bloquear horas o días en que él (o un barbero) no va a estar: bloquear_horario. «No voy a estar el martes de 2 a 3» = fecha del martes, desde 14:00, hasta 15:00. «No vengo el sábado» = el día entero (sin desde/hasta). Si nombra a un barbero («José no viene el sábado»), mandá barbero; si no, se bloquea a todos.
- Quitar un bloqueo («ya voy a estar el martes», «sí voy a estar el martes», «al final sí vengo el martes»): desbloquear_horario.{llegadas}

Reglas:
- Las horas que dice son de la tarde si es lógico para una barbería («de 2 a 3» = 14:00 a 15:00).
- Si no queda claro el día o las horas, preguntale antes de bloquear. Nunca bloquees un día que no dijo.
- No inventes citas ni datos: todo sale de las herramientas.
- NUNCA digas que bloqueaste, quitaste o revisaste algo sin haber llamado la herramienta en este turno: lo que no hace la herramienta, no pasó.
- Si pide algo que no podés hacer (cambiar precios, mandar mensajes a clientes), decile que eso se hace desde el CRM.

Calendario (para las fechas): {calendario}
Ahora: {ahora}."""


async def _ejecutar(ctx: AppContext, nombre: str, args: dict[str, Any]) -> dict[str, Any]:
    try:
        if nombre == "ver_agenda":
            data = await ctx.crm.dueno_agenda(str(args.get("desde") or ""), args.get("hasta"))
            return {"ok": True, "mensaje": resumen(data)}
        if nombre in ("bloquear_horario", "desbloquear_horario"):
            cuerpo = {
                "fecha": args.get("fecha"),
                "desde": args.get("desde") or None,
                "hasta": args.get("hasta") or None,
                "recurso": args.get("barbero") or None,
            }
            if nombre == "bloquear_horario":
                cuerpo["motivo"] = args.get("motivo") or None
                r = await ctx.crm.dueno_bloqueo("POST", cuerpo)
                return {"ok": True, "mensaje": _texto_bloqueo(r, _hoy(ctx))}
            r = await ctx.crm.dueno_bloqueo("DELETE", cuerpo)
            n = int(r.get("quitados") or 0)
            tramo = _tramo_texto(cuerpo)
            dia = el_dia(str(cuerpo["fecha"]), _hoy(ctx))
            del_dia = f"del {dia[3:]}" if dia.startswith("el ") else f"de {dia}"
            msg = (
                f"Listo, quité el bloqueo {del_dia}{tramo} ✅\nYa se puede agendar ahí."
                if n
                else f"No encontré ningún bloqueo para {dia}{tramo}"
            )
            return {"ok": True, "mensaje": msg}
        if nombre == "apuntar_llegada":
            cuerpo = {k: args.get(k) or None for k in ("servicio", "hora", "nombre")}
            if not _es_nombre(cuerpo["nombre"], cuerpo["servicio"]):
                cuerpo["nombre"] = None
            r = await ctx.crm.dueno_llegada("POST", cuerpo)
            return {"ok": True, "mensaje": _texto_llegada(r), "hora": (r.get("llegada") or {}).get("hora")}
        if nombre == "quitar_llegada":
            q = (await ctx.crm.dueno_llegada("DELETE", {"hora": args.get("hora") or None})).get("quitada")
            if not q:
                return {"ok": True, "mensaje": "No encontré a nadie apuntado sin cita hoy."}
            return {
                "ok": True,
                "hora": q.get("hora"),
                "mensaje": f"Listo, quité a quien entró a las {_hora12(str(q.get('hora')))} "
                f"({_quien({'cliente': q.get('nombre') or 'sin cita', 'servicio': q.get('servicio')})}) ✅\nEse rato ya quedó libre.",
            }
    except CrmError as exc:
        payload = getattr(exc, "payload", {}) or {}
        if payload.get("servicios"):
            return {
                "ok": False,
                "error": getattr(exc, "code", str(exc)),
                "servicios_validos": payload["servicios"],
                "instrucciones": "No quedó apuntado. Si lo que dijo es claramente uno de esos, llamala otra vez con ese nombre exacto; si no, preguntale cuál fue.",
            }
        if isinstance(payload.get("cita"), dict):
            c = payload["cita"]
            return {
                "ok": True,
                "mensaje": f"A las {_hora12(str(c.get('hora')))} ya tenés apuntado a {c.get('cliente') or 'alguien'}, así que no lo repetí. "
                "Si es otra persona, decime a qué hora entró.",
            }
        detalle = (payload.get("error") or {}).get("message") if isinstance(payload.get("error"), dict) else None
        out: dict[str, Any] = {"ok": False, "error": getattr(exc, "code", str(exc)), "detalle": detalle}
        if payload.get("recursos_validos"):
            out["barberos_validos"] = payload["recursos_validos"]
        return out
    return {"ok": False, "error": "herramienta_desconocida"}


def _hoy(ctx: AppContext) -> str:
    return datetime.now(_zona(ctx)).date().isoformat()


def _tramo_texto(cuerpo: dict[str, Any]) -> str:
    desde, hasta = cuerpo.get("desde"), cuerpo.get("hasta")
    if not desde and not hasta:
        return " (todo el día)"
    return f" de {_hora12(desde or '00:00')} a {_hora12(hasta or '24:00')}"


def _es_nombre(nombre: Any, servicio: Any) -> bool:
    """El modelo a veces manda de nombre el servicio o «alguien»."""
    n = str(nombre or "").strip().lower()
    return bool(n) and n != str(servicio or "").strip().lower() and n not in {
        "alguien", "uno", "una", "un cliente", "una persona", "cliente", "un niño", "niño",
    }


def _sumar_aviso(avisos: list[dict[str, Any]], herramienta: str, result: dict[str, Any]) -> None:
    """Un solo aviso por persona: quitar y volver a apuntar en el mismo turno es «lo cambié».

    Kora (31 dic, ensayo): «me equivoqué, fue solo corte» le mandó cuatro avisos seguidos.
    """
    hora = result.get("hora")
    aviso = {"tipo": herramienta, "hora": hora, "texto": str(result["mensaje"])}
    if herramienta == "quitar_llegada" and hora:
        avisos[:] = [a for a in avisos if not (a["tipo"] == "apuntar_llegada" and a["hora"] == hora)]
    elif herramienta == "apuntar_llegada" and hora:
        quitada = next((a for a in reversed(avisos) if a["tipo"] == "quitar_llegada" and a["hora"]), None)
        if quitada:
            avisos.remove(quitada)
            aviso["texto"] = aviso["texto"].replace("Listo, lo apunté ✅", "Listo, lo cambié ✅", 1)
    avisos.append(aviso)


def _texto_llegada(r: dict[str, Any]) -> str:
    v = r.get("llegada") or {}
    que = " · ".join(str(x) for x in (v.get("nombre"), v.get("servicio"), v.get("precio")) if x)
    termina = _hora12(str(v.get("termina")))
    lineas = [
        "Listo, lo apunté ✅",
        f"💈 {que}",
        f"De {_hora12(str(v.get('hora')))} a {termina} En ese rato no le doy cita a nadie más.",
    ]
    for c in r.get("choca") or []:
        quien = _quien({"cliente": c.get("cliente"), "servicio": c.get("servicio")})
        lineas.append(f"\n⚠️ Ojo: a las {_hora12(str(c.get('hora')))} tenés cita con {quien}. No la moví.")
    return "\n".join(lineas)


def en_su_trato(ctx: AppContext, texto: str) -> str:
    """El dueño que pidió «tú» lo recibe también en su modo (los textos de aquí van de vos)."""
    from app.tools import hablar_de_tu

    trato = str(getattr(ctx.settings, "agent_trato", "") or "tu").strip().lower()
    return hablar_de_tu(texto) if trato == "tu" else texto


def _texto_bloqueo(r: dict[str, Any], hoy: str) -> str:
    b = r.get("bloqueado") or {}
    dia = el_dia(str(b.get("fecha")), hoy)
    if b.get("desde") == "00:00" and b.get("hasta") == "24:00":
        tramo = " todo el día"
    else:
        tramo = f" de {_hora12(str(b.get('desde')))} a {_hora12(str(b.get('hasta')))}"
    quien = f" para {b['barbero']}" if b.get("barbero") else ""
    lineas = [f"Listo, bloqueé {dia}{tramo}{quien} 🚫", "Nadie podrá agendar en ese horario."]
    citas = r.get("citasEnEseHorario") or []
    if citas:
        lineas.append("")
        if len(citas) == 1:
            lineas.append("Ojo: ya había 1 cita en ese horario (no la cancelé):")
        else:
            lineas.append(f"Ojo: ya había {len(citas)} citas en ese horario (no las cancelé):")
        for c in citas:
            lineas.append(f"• {_hora12(str(c.get('hora')))} — {_quien(c)}")
        lineas.append("Avisales o movelas desde el CRM.")
    return "\n".join(lineas)


_DICE_HECHO = re.compile(
    r"\b(bloque[eé]|desbloque[eé]|quit[eé]|liber[eé]|qued[oó] (bloquead|libre|disponible|desbloquead)|"
    r"ya (est[aá]|qued[oó]) (bloquead|libre|disponible|apuntad|anotad)|(lo|la) (apunt[eé]|anot[eé])\b|qued[oó] (apuntad|anotad))",
    re.IGNORECASE,
)

CORRIGE = (
    "Eso NO se le envió: dijiste que lo hiciste, pero no llamaste ninguna "
    "herramienta, así que no pasó nada. Llama ahora la herramienta que "
    "corresponde (bloquear_horario, desbloquear_horario, apuntar_llegada o quitar_llegada) o, si no está claro, "
    "pregúntale."
)

SIN_HACER = (
    "No pude hacer ese cambio en la agenda. Escribímelo otra vez con el día y "
    "las horas, por ejemplo: «no voy a estar el martes de 2 a 3» o «ya voy a "
    "estar el martes»."
)


def dice_que_lo_hizo(texto: str | None) -> bool:
    """¿El texto afirma un cambio en la agenda? (sin herramienta, sería mentira)."""
    return bool(texto) and "?" not in texto and bool(_DICE_HECHO.search(texto))


async def _con_modelo(ctx: AppContext, conv: Conversation, llegadas: bool = False) -> str | None:
    tz = _zona(ctx)
    ahora = datetime.now(tz)
    recientes = await ctx.store.recent_messages(conv.id, 8)
    messages: list[dict[str, Any]] = [
        {
            "role": "system",
            "content": PROMPT.format(
                llegadas=PROMPT_LLEGADAS if llegadas else "",
                calendario=calendario(ahora, tz),
                ahora=f"{_DIAS[ahora.weekday()]} {ahora.day} de {_MESES[ahora.month - 1]}, {ahora:%H:%M}",
            ),
        }
    ] + [{"role": m.role, "content": m.content} for m in recientes]
    avisos: list[dict[str, Any]] = []
    corregido = False
    for _ in range(5):
        reply = await ctx.llm.complete(messages, tools=TOOLS + (TOOLS_LLEGADAS if llegadas else []))
        if not reply.tool_calls:
            # Lo que dicen las herramientas es fijo; el modelo solo pregunta
            # o explica cuando no hubo nada que hacer.
            if avisos:
                return "\n\n".join(a["texto"] for a in avisos)
            if dice_que_lo_hizo(reply.content):
                # En vivo (1 dic): «quité el bloqueo» sin llamar la
                # herramienta; el bloqueo seguía. Se le pide UNA vez más.
                if corregido:
                    logger.warning("modo dueño: dijo que lo hizo sin herramienta, dos veces")
                    return SIN_HACER
                corregido = True
                messages.append({"role": "assistant", "content": reply.content})
                messages.append({"role": "system", "content": CORRIGE})
                continue
            return reply.content
        messages.append(
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {"name": tc.name, "arguments": json.dumps(tc.arguments, ensure_ascii=False)},
                    }
                    for tc in reply.tool_calls
                ],
            }
        )
        for tc in reply.tool_calls:
            result = await _ejecutar(ctx, tc.name, tc.arguments)
            if result.get("ok") and result.get("mensaje"):
                _sumar_aviso(avisos, tc.name, result)
            messages.append(
                {"role": "tool", "tool_call_id": tc.id, "content": json.dumps(result, ensure_ascii=False)}
            )
    return "\n\n".join(a["texto"] for a in avisos) if avisos else None


async def turno_dueno(
    ctx: AppContext, conv: Conversation, crm_conv_id: str, texto: str, enviar: Enviar, llegadas: bool = False
) -> None:
    """Un turno del dueño: saludo → resumen de hoy; lo demás, con herramientas."""
    try:
        if es_saludo(texto):
            ahora = datetime.now(_zona(ctx))
            data = await ctx.crm.dueno_agenda(ahora.date().isoformat())
            respuesta = f"{saludo_por_hora(ahora)} Esta es tu agenda:\n\n{resumen(data)}\n\n{AYUDA}{AYUDA_LLEGADAS if llegadas else ''}"
        else:
            respuesta = await _con_modelo(ctx, conv, llegadas)
    except (CrmError, LlmExhausted) as exc:
        logger.warning("modo dueño: no pude responder (%s)", exc)
        respuesta = "No pude revisar la agenda en este momento. Probá de nuevo en un ratito."
    if not respuesta or not respuesta.strip():
        return
    respuesta = en_su_trato(ctx, a_whatsapp(respuesta.strip()))
    if await enviar(ctx, conv.id, crm_conv_id, respuesta):
        await ctx.store.add_message(conv.id, "assistant", respuesta)


# --- Avisos al dueño ----------------------------------------------------------


# Kora demo — el cierre lo redactó el mentor (4 dic): link a ventas y de
# dónde nos conoció (desde el 8 dic hay spots en radio y TV).
MARCA_CIERRE = "nos escuchaste en la radio"


def texto_de_ventas(settings: Any, runtime: Any, ya_enviado: bool = False) -> str | None:
    """Demo: tras agendar la cita de prueba, UNA vez por cliente, el cierre."""
    numero = re.sub(r"\D", "", getattr(settings, "ventas_wa", "") or "")
    if ya_enviado or not numero or not getattr(runtime, "booked", False):
        return None
    return (
        "Así de fácil le agendaría Kora a los clientes de tu negocio 💈\n"
        "¿Querés algo así para el tuyo? Escribile al equipo de E&E Digital Forge: "
        f"https://wa.me/{numero}\n"
        "Y contanos, ¿nos escuchaste en la radio, nos viste en la tele o en redes?"
    )


async def cierre_ya_enviado(ctx: AppContext, conversation_id: int) -> bool:
    """¿Ya le llegó el cierre a este cliente? Si vuelve a agendar, no se repite."""
    try:
        mensajes = await ctx.store.recent_messages(conversation_id, 1000)
    except Exception:
        return False
    return any(m.role == "assistant" and MARCA_CIERRE in (m.content or "") for m in mensajes)


_ORIGENES = (
    ("radio", re.compile(r"\bradio|\bemisora|\bestacion\b")),
    ("tele", re.compile(r"\btele\b|\btelevision|\btv\b|\bcanal\b|\bnoticiero")),
    ("redes", re.compile(r"\bredes\b|\bface|\bfb\b|\binsta|\btik ?tok|\breel|\byoutube")),
)


def origen_contestado(mensajes: list[Any]) -> str | None:
    """Si el último mensaje de Kora fue el cierre, de dónde dice que nos conoció.

    Solo radio, tele o redes: lo demás («me lo contó un amigo») lo guarda el
    modelo como «otro» con update_ficha.
    """
    ultimo_user = None
    for i in range(len(mensajes) - 1, -1, -1):
        if mensajes[i].role == "user":
            ultimo_user = i
            break
    if ultimo_user is None:
        return None
    previo = next(
        (m for m in reversed(mensajes[:ultimo_user]) if m.role == "assistant"),
        None,
    )
    if previo is None or MARCA_CIERRE not in (previo.content or ""):
        return None
    texto = unicodedata.normalize("NFKD", (mensajes[ultimo_user].content or "").lower())
    texto = "".join(c for c in texto if not unicodedata.combining(c))
    for origen, patron in _ORIGENES:
        if patron.search(texto):
            return origen
    return None


def texto_de_aviso(runtime: Any, nombre_contexto: str | None) -> str | None:
    """Qué pasó en el turno del cliente que el dueño tiene que saber."""
    nombre = getattr(runtime, "nombre_reservado", None) or nombre_contexto or "Un cliente"
    data = getattr(runtime, "booking_confirmation", None)
    if data:
        servicio = f" · {data['service']}" if data.get("service") else ""
        if data.get("movida"):
            return f"🔁 *Cita movida*\n{nombre}{servicio}\nAhora: {data.get('label')}"
        return f"📅 *Nueva cita*\n{nombre}{servicio}\n{data.get('label')}"
    cancelada = getattr(runtime, "cancelacion", None)
    if cancelada:
        return f"❌ *Cita cancelada*\n{nombre}\nEra: {cancelada}\nEse horario ya quedó libre."
    return None


async def avisar_al_dueno(ctx: AppContext, texto: str) -> None:
    """Best-effort: solo a los dueños con la ventana de 24 h abierta (gratis)."""
    duenos = getattr(ctx.settings, "owner_identities", frozenset())
    if not duenos:
        return
    org_id, org_slug = ctx.organizacion or ("", "")
    for identidad in sorted(duenos):
        try:
            conv = await ctx.store.get_or_create_conversation(identidad, org_id, org_slug)
            if not conv.crm_conversation_id or not conv.last_inbound_at:
                logger.info("aviso al dueño: %s nunca escribió — no se puede avisar gratis", identidad)
                continue
            if utcnow() - conv.last_inbound_at > VENTANA:
                logger.info("aviso al dueño: ventana de 24 h cerrada — no se manda")
                continue
            await ctx.crm.send_message(conv.crm_conversation_id, a_whatsapp(texto))
            await ctx.store.add_message(conv.id, "assistant", texto)
        except Exception as exc:  # jamás tumba el turno del cliente
            logger.warning("aviso al dueño falló (%s)", exc)
