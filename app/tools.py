"""Herramientas del LLM: update_ficha, propose_slots, book_session, route_out, handoff.

Solo se reserva lo que se ofreció, y **quien manda sobre eso es el CRM**:
Vocero guarda la oferta contra la conversación y rechaza cualquier otro
instante. La tabla `offered_slots` de Nea es un ESPEJO de esa oferta, no una
segunda fuente de verdad: sirve para etiquetar con el día en palabras y para
frenar una alucinación antes de gastar un viaje de red. Si el CRM dice que un
horario no se ofreció, el espejo está viejo y se resincroniza con lo que él
mande.

Un fallo del CRM dentro de una tool regresa `{"ok": false, ...}` al LLM —
nunca tumba el turno.
"""
from __future__ import annotations

import logging
import re
import unicodedata
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from app import cita_pagina
from app.crm import (
    AgendaUnavailable,
    CatalogoRechazado,
    CrmConflict,
    CrmError,
    SlotNotOffered,
    SlotTaken,
)
from app.profile import BusinessProfile
from app.state import AppContext, Conversation, OfferedSlot

logger = logging.getLogger("nea.tools")

# Cuántos huecos quedan RESERVABLES tras un propose_slots. El agente muestra 3
# a la vez (regla del prompt), pero guardar solo 3 lo dejaba sin nada que
# ofrecer cuando el lead pedía otro día: el catálogo reservable es más ancho
# que el menú que se enseña.
MAX_OFFERED = 12
# Con `fecha`, el CRM ofrece TODAS las horas de ese día (hasta 24). El espejo
# tiene que guardarlas todas: si guardara 12, Nea rechazaría por su cuenta la
# hora 13 que el CRM sí ofreció.
MAX_OFFERED_DIA = 24
# Reparto pedido al CRM: hasta 3 huecos por día, en 5 días distintos.
OFFER_PER_DAY = 3
OFFER_DAYS = 5

# Kora: la cita no se reserva ni se mueve sin el nombre del cliente. Va en la
# MISMA llamada (no en una herramienta aparte que el modelo puede saltarse) y
# se guarda en el contacto: es el nombre que el barbero ve en su columna.
_NOMBRE_SCHEMA: dict[str, Any] = {
    "type": "string",
    "description": (
        "Nombre y apellido del cliente, tal como él los escribió en ESTA "
        "conversación. Si ya te los dio, úsalos: no se los vuelvas a pedir. Si "
        "todavía no, pídeselos antes de reservar; nunca uses el nombre de su "
        "perfil de WhatsApp ni lo inventes."
    ),
}

def _nombre_cliente(args: dict[str, Any]) -> str | None:
    nombre = " ".join(str(args.get("nombre") or "").split())
    return nombre or None


def _plano(texto: str) -> str:
    sin = unicodedata.normalize("NFKD", texto.lower())
    letras = "".join(c if c.isalnum() else " " for c in sin if not unicodedata.combining(c))
    return " ".join(letras.split())


def _nombre_dicho(nombre: str | None, textos: list[str]) -> bool:
    """¿El cliente escribió ESE nombre en esta conversación?

    Cada palabra del nombre (de 2 letras o más) tiene que aparecer en lo que
    el cliente escribió. Así el modelo no puede reservar con el nombre del
    perfil de WhatsApp ni con uno que recuerde de antes del /reset.
    """
    if not nombre:
        return False
    dicho = " " + " ".join(_plano(t or "") for t in textos) + " "
    palabras = [p for p in _plano(nombre).split() if len(p) >= 2]
    return bool(palabras) and all(f" {p} " in dicho for p in palabras)


TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "update_ficha",
            "description": (
                "Guarda o actualiza la ficha del lead en el CRM (merge: solo los "
                "campos que mandes). Llámala en cuanto descubras un dato nuevo."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "nombre": {
                        "type": "string",
                        "description": (
                            "Nombre y apellido que el cliente te dio, tal cual. "
                            "Guárdalo en cuanto lo diga: es el nombre con el que "
                            "el negocio ve al cliente en la agenda y la bandeja."
                        ),
                    },
                    "rubro": {"type": "string"},
                    "rol": {
                        "type": "string",
                        "description": "dueno | hijo_del_dueno | empleado | otro",
                    },
                    "tamano_aprox": {"type": "string"},
                    "sistemas": {"type": "string"},
                    "dolor_principal": {"type": "string"},
                    "geo": {"type": "string"},
                    "calificado": {"type": "boolean"},
                    "resultado": {
                        "type": "string",
                        "description": "agendo | dio_diy | handoff | sin_respuesta",
                    },
                    "notas": {"type": "string"},
                    "origen": {
                        "type": "string",
                        "enum": ["radio", "tele", "redes", "otro"],
                        "description": "Demo: de dónde nos conoció, si lo contó tras el cierre.",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "propose_slots",
            "description": (
                "Consulta la disponibilidad real de la agenda del negocio. Sin "
                "fecha te regresa un REPARTO: unas horas de cada uno de los "
                "próximos días, con su día en palabras (hoy/mañana/nombre del "
                "día). Con fecha te regresa TODAS las horas libres de ese día, "
                "o por qué no hay (cerrado, lleno, aún sin agenda). Si el lead "
                "pide un día u hora que no viene en el reparto, consúltalo con "
                "fecha antes de contestar. SOLO los horarios de la última "
                "consulta con resultados serán reservables. Si el negocio "
                "agenda por servicio (su conocimiento trae un catálogo de "
                "servicios), manda servicio; y recurso solo si el lead pidió "
                "a alguien en particular. Kora: si el cliente PREGUNTA QUÉ HORAS "
                "hay, llámala de una aunque no haya escogido servicio ni "
                "barbero: le llegan las horas de ese día y luego el menú."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "fecha": {
                        "type": "string",
                        "description": (
                            "Opcional. Día concreto en AAAA-MM-DD, calculado con "
                            "la fecha de hoy del contexto (\"el jueves de la "
                            "próxima semana\" → su fecha)."
                        ),
                    },
                    "servicio": {
                        "type": "string",
                        "description": (
                            "El servicio que quiere el lead, con su nombre EXACTO "
                            "del catálogo del negocio (\"Corte clásico\"). "
                            "Obligatorio si el negocio tiene catálogo de "
                            "servicios: si no sabes cuál quiere, pregúntaselo "
                            "antes de consultar."
                        ),
                    },
                    "recurso": {
                        "type": "string",
                        "description": (
                            "Solo si el lead pidió a alguien en particular (p. ej. "
                            "el barbero \"Luis\"): su nombre. Omítelo si le da "
                            "igual o si el negocio asigna automáticamente."
                        ),
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "book_session",
            "description": (
                "Reserva la cita en uno de los horarios previamente ofrecidos. "
                "start_utc debe ser EXACTAMENTE el start_utc de un slot ofrecido "
                "en esta conversación. Llámala SOLO después de haber nombrado el "
                "día completo y de que el lead lo aceptara sin ambigüedad."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "start_utc": {
                        "type": "string",
                        "description": "ISO 8601 UTC del slot elegido, tal cual se ofreció",
                    },
                    "dia_confirmado": {
                        "type": "string",
                        "description": (
                            "Lo que el lead escribió para aceptar ESE día concreto. "
                            "Si no puedes citarlo, todavía no confirmó: pregunta "
                            "en vez de reservar."
                        ),
                    },
                    "nombre": _NOMBRE_SCHEMA,
                },
                "required": ["start_utc", "dia_confirmado", "nombre"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "reschedule_session",
            "description": (
                "Mueve la cita YA agendada del lead a otro horario ofrecido. "
                "Mismo protocolo que book_session: primero propose_slots, luego "
                "confirmas el día completo, y hasta entonces mueves."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "start_utc": {
                        "type": "string",
                        "description": "ISO 8601 UTC del nuevo slot, tal cual se ofreció",
                    },
                    "dia_confirmado": {
                        "type": "string",
                        "description": "Lo que el lead escribió para aceptar ESE día",
                    },
                    "nombre": _NOMBRE_SCHEMA,
                },
                "required": ["start_utc", "dia_confirmado"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "show_barbers",
            "description": (
                "Le manda al cliente una tarjeta por barbero, con su foto, dónde "
                "atiende y un botón «Elegir a …». Si toca el botón te llega "
                "«Elegir a <nombre>»: esa es su elección."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "servicio": {
                        "type": "string",
                        "description": (
                            "SOLO si el cliente ya escogió el servicio de la lista: "
                            "salen únicamente los barberos que lo hacen. Si no lo "
                            "escogió, omítelo y salen todos."
                        ),
                    },
                    "saludo": {
                        "type": "string",
                        "description": (
                            "Opcional: tu mensaje para el cliente, que sale ANTES de "
                            "las tarjetas (p. ej. el saludo de un cliente que vuelve). "
                            "Si lo mandas, no escribas nada más en este turno."
                        ),
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "show_services",
            "description": (
                "Le manda al cliente una lista de servicios con un botón para "
                "escoger uno; la fila que toque te llega como texto: ese es el "
                "servicio. Con recurso: los servicios de ese barbero con precio y "
                "lo que incluye. Sin recurso: el menú de todos los servicios, "
                "también con precio y lo que incluye."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "recurso": {
                        "type": "string",
                        "description": "El barbero que eligió, tal cual (p. ej. «Carlos»). Omítelo para el menú general.",
                    },
                    "saludo": {
                        "type": "string",
                        "description": (
                            "Opcional: tu saludo, que sale arriba de la lista en el "
                            "mismo mensaje. Si lo mandas, no escribas nada más en "
                            "este turno."
                        ),
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "cancel_booking",
            "description": (
                "Cancela la PRÓXIMA cita activa del cliente en cuanto él pida "
                "cancelarla o diga que no podrá ir: no le pidas confirmación "
                "extra. No es handoff: después sigues atendiendo y le ofreces "
                "agendar otra fecha."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "confirmacion": {
                        "type": "string",
                        "description": (
                            "Lo que el cliente escribió para pedir la cancelación "
                            "(«quiero cancelar», «no voy a poder ir»…). Si no puedes "
                            "citarlo, no la pidió: no canceles."
                        ),
                    },
                },
                "required": ["confirmacion"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "route_out",
            "description": (
                "Marca al lead como no calificado (hoy). Después despídete con "
                "honestidad, compartiendo los recursos alternativos del negocio "
                "si existen, puerta abierta."
            ),
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "handoff",
            "description": (
                "Pasa la conversación a un humano del negocio y pausa la IA. Tu "
                "mensaje de despedida se envía ANTES de la pausa — salvo en el "
                "handoff por hostilidad, donde cierras sobrio sin anunciarlo."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "reason": {
                        "type": "string",
                        "description": "Motivo breve (p.ej. 'pidió humano', 'duda fuera del conocimiento')",
                    }
                },
            },
        },
    },
]


# Recordatorios de la cita: SOLO los manda la agenda v2 de Vocero Cloud. El
# CRM raíz no tiene recordatorios, y con este campo obligatorio en su
# book_session el modelo, para llenarlo, le preguntaba al lead «¿te mando un
# recordatorio antes de la sesión?» — una promesa que nadie iba a cumplir
# (e2e contra raíz, escenario 4). Sin la capacidad, el campo no existe.
RECORDATORIOS_ACEPTADOS = {
    "type": "boolean",
    "description": (
        "true SOLO si el lead autorizó explícitamente recibir "
        "recordatorios de ESTA cita. Reservar o confirmar el "
        "horario no implica permiso. Si no lo dijo o lo rechazó, false."
    ),
}

AGENDA_V2_SCHEMAS = [
    {"type": "function", "function": {"name": "list_bookings", "description": "Consulta las citas activas de esta conversación. Muestra sus etiquetas y pide elegir y confirmar antes de mover o cancelar. Nunca inventes una selección.", "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {"name": "cancel_session", "description": "Cancela la cita seleccionada SOLO después de confirmación explícita del cliente. Usa el selectionToken devuelto por list_bookings.", "parameters": {"type": "object", "properties": {"selection_token": {"type": "string"}, "confirmation": {"type": "boolean"}}, "required": ["selection_token", "confirmation"]}}},
]

# Herramientas que solo tienen sentido si el CRM agenda.
AGENDA_TOOLS = frozenset({"propose_slots", "book_session", "reschedule_session", "cancel_booking", "show_barbers", "show_services"})


def tool_schemas(agenda_enabled: bool = True, agenda_v2: bool = False, coordination: bool = False) -> list[dict[str, Any]]:
    """El catálogo que se le ofrece al modelo en ESTE turno.

    Contra un CRM sin agenda no se le enseñan las herramientas de agendar: si
    se le enseñan, las llama, fallan todas y el lead recibe evasivas en vez de
    un handoff limpio. Que no exista la herramienta es más claro que pedirle al
    prompt que se acuerde de no usarla.
    """
    if agenda_enabled:
        if agenda_v2:
            import copy
            # La v2 cancela con su propia herramienta (cancel_session).
            schemas = [t for t in copy.deepcopy(TOOL_SCHEMAS) if t["function"]["name"] != "cancel_booking"]
            for tool in schemas:
                if tool["function"]["name"] == "book_session":
                    params = tool["function"]["parameters"]
                    params["properties"]["recordatorios_aceptados"] = dict(RECORDATORIOS_ACEPTADOS)
                    params["required"].append("recordatorios_aceptados")
                if tool["function"]["name"] == "reschedule_session":
                    params = tool["function"]["parameters"]
                    params["properties"]["selection_token"] = {"type": "string", "description": "Token de list_bookings de la cita elegida y confirmada por el cliente"}
                    params["required"].append("selection_token")
            return schemas + AGENDA_V2_SCHEMAS + ([{"type": "function", "function": {"name": "coordination_consent", "description": "Registra consentimiento EXPLÍCITO para un único recordatorio de coordinación tras 24 horas sin reservar. Nunca deduzcas consentimiento por pedir una cita. consent=false si rechaza seguimiento. Solo tras ofrecer horarios.", "parameters": {"type": "object", "properties": {"consent": {"type": "boolean"}}, "required": ["consent"]}}}] if coordination else [])
        return TOOL_SCHEMAS
    return [
        t
        for t in TOOL_SCHEMAS
        if t.get("function", {}).get("name") not in AGENDA_TOOLS
    ]


def _meeting(result: dict[str, Any]) -> tuple[str | None, bool]:
    """Enlace de la reunión y si el CRM lo dejó pendiente.

    Vocero devuelve `meetingLink` desde que la entrega de la reunión es un
    conector (puede ser Zoom, Google Meet o la sala fija del negocio); antes
    era `zoomJoinUrl`, y ese nombre se sigue aceptando para no romper un CRM
    viejo. Leer solo el viejo hacía que el enlace llegara SIEMPRE vacío contra
    un Vocero actual: la cita se creaba bien y el lead se quedaba sin por dónde
    entrar.

    `linkPending` es lo que evita prometer de más: la cita existe pero el
    proveedor todavía no entregó el enlace, así que se confirma la cita y se
    dice que el enlace llega en un momento.
    """
    link = result.get("meetingLink") or result.get("zoomJoinUrl")
    pending = bool(result.get("linkPending"))
    return (str(link) if link else None), pending


def _iso_z(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_utc(value: str) -> datetime | None:
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except (TypeError, ValueError, AttributeError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _hora_12(time: str) -> str:
    """"14:00" → "2:00 p. m."; lo que no sea HH:MM se deja tal cual.

    Kora (Guatemala): el cliente lee la hora en formato de 12 horas, también
    en la confirmación fija, que no redacta el modelo.
    """
    try:
        h, m = time.split(":")
        hora, minuto = int(h), int(m)
    except ValueError:
        return time
    if not (0 <= hora <= 23 and 0 <= minuto <= 59):
        return time
    sufijo = "a. m." if hora < 12 else "p. m."
    return f"{hora % 12 or 12}:{minuto:02d} {sufijo}"


def _label_of(raw: dict[str, Any], start: datetime) -> str:
    """Etiqueta con el día en palabras: "hoy viernes 7 de agosto, 10:30".

    La corta del CRM ("vie 7 ago, 10:30") se presta a que el lead entienda
    otro día: basta que conteste "10:30, de mañana" a una oferta de HOY para
    agendar mal. Si el CRM no manda `dayLabel` (respuestas sin reparto, p. ej.
    las alternativas de un slot_taken), se cae a la corta.

    Agenda por recurso: cuando el cliente elige con quién, el CRM manda
    `resourceLabel` ("con Luis") y va pegado a la hora — ofrecer "mañana a las
    5" sin decir con quién es ofrecer otra cita. La etiqueta de respaldo del
    CRM ya lo trae.
    """
    day_label = str(raw.get("dayLabel") or "").strip()
    time = _hora_12(str(raw.get("time") or "").strip())
    if day_label and time:
        con = str(raw.get("resourceLabel") or "").strip()
        return f"{day_label}, {time} {con}" if con else f"{day_label}, {time}"
    return str(raw.get("label") or _iso_z(start))


def _fecha_pedida(value: Any) -> str | None:
    """AAAA-MM-DD válida, o None. El modelo a veces manda "jueves" o "17/09"."""
    texto = str(value or "").strip()
    try:
        return date.fromisoformat(texto).isoformat() if len(texto) == 10 else None
    except ValueError:
        return None


def _cobertura(query: dict[str, Any] | None) -> dict[str, Any]:
    """Qué decirle al modelo de lo que NO viene en el reparto.

    Antes se le decía "esta es TODA la agenda: los días que no aparecen NO
    tienen agenda". No era cierto —el reparto son unas horas de unos cuantos
    días— y en Tobaxis sonó así: "la próxima semana jueves o viernes ya no
    tienen agenda" (no se habían consultado) y "el jueves a las 11 no hay"
    (solo veía las 3 primeras horas del día).
    """
    base = (
        "No le escojas tú unas cuantas horas: dile qué días hay y pregúntale qué "
        "día y hora le quedan mejor (la hora la escoge el cliente); al decir un "
        "horario usa su etiqueta tal cual. Esta lista es un REPARTO, no toda la agenda: "
        "si pide un día u hora que no ves aquí, llama propose_slots con "
        "fecha=AAAA-MM-DD ANTES de contestarle. Nunca digas que un día u hora "
        "no tiene agenda sin haber consultado ese día."
    )
    if not query:
        return {"instrucciones": base}
    out: dict[str, Any] = {"instrucciones": base}
    if query.get("coveredUntil"):
        out["revisado_hasta"] = query["coveredUntil"]
        out["instrucciones"] += (
            f" Los días posteriores al {query['coveredUntil']} NO se revisaron."
        )
    if query.get("perDay"):
        out["instrucciones"] += (
            f" De cada día solo ves hasta {query['perDay']} horas; puede haber más."
        )
    if query.get("horizonEnd"):
        out["se_agenda_hasta"] = query["horizonEnd"]
    return out


def _slots_from_payload(
    conversation_id: int,
    raw_slots: list[dict[str, Any]],
    limit: int = MAX_OFFERED,
) -> list[OfferedSlot]:
    """Convierte slots del CRM ({startUtc,endUtc,label}) a OfferedSlot, tolerante."""
    out: list[OfferedSlot] = []
    for raw in raw_slots[:limit]:
        start = _parse_utc(str(raw.get("startUtc") or ""))
        if start is None:
            continue
        end = _parse_utc(str(raw.get("endUtc") or "")) if raw.get("endUtc") else None
        out.append(
            OfferedSlot(
                conversation_id=conversation_id,
                start_utc=start,
                end_utc=end,
                label=_label_of(raw, start),
            )
        )
    return out


def _ubicacion(result: dict[str, Any]) -> dict[str, str] | None:
    """Kora: dónde atiende el barbero de la cita (lo manda el CRM en `location`)."""
    raw = result.get("location")
    if not isinstance(raw, dict):
        return None
    ubicacion = _texto(raw.get("ubicacion"))
    maps_url = _texto(raw.get("mapsUrl"))
    if maps_url and not maps_url.startswith("https://"):
        maps_url = None
    if not ubicacion and not maps_url:
        return None
    out: dict[str, str] = {}
    if ubicacion:
        out["ubicacion"] = ubicacion
    if maps_url:
        out["maps_url"] = maps_url
    return out


def _texto(value: Any) -> str | None:
    texto = str(value or "").strip()
    return texto or None


def _sin_acentos(texto: str) -> str:
    plano = unicodedata.normalize("NFKD", texto.lower())
    return " ".join("".join(c for c in plano if not unicodedata.combining(c)).split())


def _palabra_en(nombre: str, plano: str) -> bool:
    """¿`nombre` aparece como palabras enteras en `plano`? («corte» no está en «cortez»)."""
    return re.search(rf"(?<![a-z0-9]){re.escape(nombre)}(?![a-z0-9])", plano) is not None


def _formas_del_servicio(servicio: str) -> list[str]:
    """«Corte + barba» también se dice «corte y barba», «corte con barba» o «barba y corte».

    Kora (26 dic, ensayo): «quiero corte y barba» se tomaba como «Corte», con otro precio.
    """
    plano = _sin_acentos(servicio)
    partes = [p.strip() for p in plano.split("+")]
    if len(partes) != 2:
        return [plano]
    a, b = partes
    return [plano, *(f"{x}{u}{y}" for x, y in ((a, b), (b, a)) for u in (" y ", " con ", " mas ", " + ", "+"))]


def _servicios_en(texto: str, validos: list[str]) -> list[str]:
    """Los servicios del catálogo que nombra un texto («corte de niño» no es además «corte»)."""
    plano = _sin_acentos(texto or "")
    formas = sorted(
        ((n, v) for v in validos if v and v.strip() for n in _formas_del_servicio(v) if n),
        key=lambda x: -len(x[0]),
    )
    hallados: list[str] = []
    for forma, servicio in formas:
        if _palabra_en(forma, plano):
            plano = plano.replace(forma, " | ")
            if servicio not in hallados:
                hallados.append(servicio)
    return hallados


def _el_mas_preciso(propuesto: str | None, dicho: str | None) -> str | None:
    """Entre «Corte» y «Corte de niño», el completo: «tu corte del lunes» es una forma corta."""
    if not propuesto or not dicho:
        return propuesto or dicho
    return dicho if _sin_acentos(propuesto) in _sin_acentos(dicho) else propuesto


# Kora (27 dic, ensayo): a «¿Eres ChatGPT?» pasaba la conversación a una persona y
# el chat quedaba en pausa.
_TECNICA = re.compile(
    r"\b(que|cual) (tipo de |clase de )?(programa|sistema|app|aplicacion|software|plataforma|modelo|ia|inteligencia artificial|bot) (es|usa\w*|utiliza\w*|tienen)\b"
    r"|\b(con|en) (que|cual) (programa|sistema|app|aplicacion|software|plataforma|modelo|ia|inteligencia artificial|bot)\b"
    r"|\b(como|con que|en que) (esta|fue|estas|fuiste) (hech|program|cread|desarrollad)\w*"
    r"|\b(chat ?gpt|openai|claude|gemini|copilot|manychat|n8n)\b"
    r"|\b(eres|es|sos) (un |una )?(robot|bot|ia|maquina|inteligencia artificial)\b"
)


def pregunta_tecnica(texto: str) -> bool:
    return bool(_TECNICA.search(_sin_acentos(texto or "")))


# Kora (27 dic, ensayo): «tocá el que te interese» en un negocio que pidió hablar de tú.
_VOS_A_TU = {
    "podés": "puedes", "querés": "quieres", "tenés": "tienes", "preferís": "prefieres",
    "referís": "refieres", "decime": "dime", "sos": "eres", "venís": "vienes", "sabés": "sabes",
    "necesitás": "necesitas", "llegás": "llegas", "escogés": "escoges", "elegís": "eliges",
    "deseás": "deseas", "podás": "puedas", "querás": "quieras", "escribile": "escríbele",
    "escribime": "escríbeme", "escribinos": "escríbenos", "confirmame": "confírmame",
    "contame": "cuéntame", "contanos": "cuéntanos", "avisame": "avísame", "avisanos": "avísanos",
    "pasame": "pásame", "mandame": "mándame", "mirá": "mira", "elegí": "elige",
    "escogé": "escoge", "tocá": "toca", "escribí": "escribe", "vení": "ven",
    "llegá": "llega", "esperá": "espera", "avisá": "avisa", "mandá": "manda", "pasá": "pasa",
    "dejá": "deja", "probá": "prueba", "recordá": "recuerda", "confirmá": "confirma",
    "avisales": "avísales", "movelas": "muévelas", "escribímelo": "escríbemelo",
    "fijate": "fíjate", "acordate": "acuérdate", "vos": "tú",
}


def hablar_de_tu(texto: str) -> str:
    """Pasa a «tú» las palabras de «vos» que se le escaparon al modelo."""
    def cambia(m: re.Match[str]) -> str:
        nueva = _VOS_A_TU.get(m.group(0).lower())
        if nueva is None:
            return m.group(0)
        return nueva[:1].upper() + nueva[1:] if m.group(0)[:1].isupper() else nueva

    # «para vos» es «para ti», no «para tú» (27 dic, ensayo).
    texto = re.sub(r"\b([Cc])on vos\b", r"\1ontigo", texto or "")
    texto = re.sub(r"\b(para|a|de|por|sin|en|hacia|sobre) vos\b", r"\1 ti", texto, flags=re.IGNORECASE)
    return re.sub(r"(?<![\w/@.])[^\W\d_]+(?![\w@])", cambia, texto)


_NUMERO_DE_PRUEBA = re.compile(r"\bnumero es de prueba\b")


def aviso_de_prueba(instrucciones: str | None) -> str | None:
    """Mientras las instrucciones digan que el número es de prueba, la confirmación también."""
    if not _NUMERO_DE_PRUEBA.search(_sin_acentos(instrucciones or "")):
        return None
    oficial = re.search(r"\+502 ?\d{4} ?\d{4}", instrucciones or "")
    para_real = f" Para una cita real escribe al {oficial.group(0)}." if oficial else ""
    return f"Recuerda: esta cita es de prueba.{para_real}"


UNA_CITA_POR_CHAT = (
    "Por este chat aparto una sola cita por cliente. Si necesitas otra, escríbeme «quiero hablar "
    "con el barbero» y te paso con él."
)


def _servicio_dicho(textos: list[str], validos: list[str]) -> str | None:
    """El servicio del catálogo que el cliente nombró, o None.

    Se busca del mensaje más nuevo al más viejo; en cada uno cuenta solo si
    aparece EXACTAMENTE un nombre válido (sin importar mayúsculas ni
    acentos). Si nombra dos o ninguno, no se adivina: decide el modelo.
    """
    nombres = [(v, n) for v in validos if v and v.strip() for n in _formas_del_servicio(v)]
    for texto in reversed(textos):
        plano = _sin_acentos(texto or "")
        hallados = {v for v, n in nombres if n and _palabra_en(n, plano)}
        # "Corte + barba" contiene "corte": si caben dos, gana el más largo
        # solo cuando el corto está dentro del largo.
        hallados = {
            v for v in hallados
            if not any(v != o and _sin_acentos(v) in _sin_acentos(o) for o in hallados)
        }
        if len(hallados) == 1:
            return hallados.pop()
    return None


def _catalogo_para_llm(exc: CatalogoRechazado, servicio: str | None, recurso: str | None) -> dict[str, Any]:
    """El 422 del catálogo, dicho de forma que el modelo sepa qué preguntar.

    Lleva SIEMPRE los nombres válidos: sin ellos, el modelo adivina otro
    nombre, vuelve a fallar, y el lead se queda sin horario.
    """
    if exc.code == "service_required":
        return {
            "ok": False,
            "error": "falta_servicio",
            "servicios_validos": exc.services,
            "detalle": (
                "Este negocio agenda por servicio. Si el lead no dijo cuál quiere, "
                "pregúntaselo (menciona estas opciones) y vuelve a llamar "
                "propose_slots con servicio=<nombre exacto>. No ofrezcas horarios "
                "antes de saberlo."
            ),
        }
    if exc.code == "unknown_service":
        return {
            "ok": False,
            "error": "servicio_desconocido",
            "servicios_validos": exc.services,
            "detalle": (
                f"«{servicio}» no está en el catálogo. Si lo que pidió es claramente "
                "uno de estos, vuelve a llamar con su nombre exacto; si no, "
                "pregúntale cuál quiere. No inventes servicios."
            ),
        }
    if exc.code == "unknown_resource":
        return {
            "ok": False,
            "error": "recurso_desconocido",
            "recursos_validos": exc.resources,
            "detalle": (
                f"«{recurso}» no está en el equipo. Dile con quién sí puede ser "
                "(estos) o si le da igual, y vuelve a consultar. No inventes a nadie."
            ),
        }
    return {
        "ok": False,
        "error": "recurso_no_da_servicio",
        "recursos_validos": exc.resources,
        "detalle": (
            f"{recurso} no hace {servicio}. Díselo y ofrécele con quién de estos "
            "sí, o el primero disponible (sin recurso)."
        ),
    }


def _instrucciones_de_cita(
    *,
    movida: bool,
    meeting_url: str | None,
    link_pending: bool,
    presencial: bool,
    indicaciones: str | None,
) -> str:
    """Qué decirle al lead al confirmar (o mover) la cita.

    Solo se habla del enlace si HAY uno (o si el proveedor lo dejó pendiente en
    una cita en línea). En una cita presencial no existe: mencionarlo es
    mandarle al cliente de una barbería a buscar una sala de Zoom.
    """
    partes = [
        (
            "confirma que quedó movida, con el día COMPLETO, la hora y con quién "
            "tal cual dice label"
            if movida
            else "confirma el día COMPLETO, la hora y con quién tal cual dice label"
        )
    ]
    if presencial:
        partes.append(
            "la cita es EN PERSONA en el local del negocio (la dirección está en "
            "su conocimiento; si no la tienes, no la inventes). No hay enlace ni "
            "videollamada: no menciones ninguno"
        )
    elif meeting_url:
        partes.append("comparte meeting_url, que es el enlace de la reunión")
    elif link_pending:
        partes.append(
            "la cita SÍ quedó: di que el enlace le llega por aquí en un momento, "
            "no prometas uno que no tienes"
        )
    if indicaciones:
        partes.append(f"repítele las indicaciones antes de la cita: {indicaciones}")
    elif not movida:
        partes.append("menciona lo que el negocio pida para llegar preparado, si está en su conocimiento")
    return "; ".join(partes)


def _zona_del_negocio(ctx: AppContext) -> ZoneInfo:
    """La zona de AGENT_TIMEZONE (la del negocio), o CDMX si no es válida."""
    try:
        return ZoneInfo(getattr(ctx.settings, "agent_timezone", "") or "America/Mexico_City")
    except Exception:
        return ZoneInfo("America/Mexico_City")


def _slots_for_llm(slots: list[OfferedSlot]) -> list[dict[str, str]]:
    return [{"start_utc": _iso_z(s.start_utc), "label": s.label} for s in slots]


_MENCIONA_HORA = re.compile(r"\b\d{1,2}:\d{2}\b|\ba las \d{1,2}\b", re.IGNORECASE)
_DICE_CONFIRMADA = re.compile(
    r"confirmad[ao]\b|qued[oó] (agendad|apartad|reservad|confirmad|list[ao]\b|para\b)"
    r"|te (la )?apart[eé]\b|ya (est[aá]|qued[oó]) (agendad|apartad|reservad)",
    re.IGNORECASE,
)
_HORA_SUELTA = re.compile(
    r"(?<![\d:])(\d{1,2}):(\d{2})(?:\s*([ap])\.?\s*m\b)?", re.IGNORECASE
)


def _horas_en_texto(texto: str) -> list[set[tuple[int, int]]]:
    """Cada hora escrita (5:00 p. m., 17:00, 9:30), con sus lecturas posibles."""
    out: list[set[tuple[int, int]]] = []
    for m in _HORA_SUELTA.finditer(texto):
        h, mm, ap = int(m.group(1)), int(m.group(2)), (m.group(3) or "").lower()
        if h > 23 or mm > 59:
            continue
        if ap:
            out.append({((h % 12) + (12 if ap == "p" else 0), mm)})
        elif h < 12:
            out.append({(h, mm), (h + 12, mm)})
        else:
            out.append({(h, mm)})
    return out


_DIAS = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
_MESES = [
    "enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto",
    "septiembre", "octubre", "noviembre", "diciembre",
]


def _titulo_del_dia(fecha: str, tz: ZoneInfo, ahora: datetime | None = None) -> str:
    """«Hoy domingo, 29 de noviembre» / «Mañana lunes, …» / «Martes, 1 de diciembre»."""
    dia = date.fromisoformat(fecha)
    hoy = (ahora or datetime.now(tz)).astimezone(tz).date()
    nombre = f"{_DIAS[dia.weekday()]}, {dia.day} de {_MESES[dia.month - 1]}"
    if dia == hoy:
        return f"Hoy {nombre}"
    if (dia - hoy).days == 1:
        return f"Mañana {nombre}"
    return nombre[:1].upper() + nombre[1:]


# Un renglón de menú escrito a mano: «- Corte clásico · GTQ 50 · 45 min».
_LINEA_DE_PRECIO = re.compile(r"^\s*(?:[-•*]|\d+[.)])\s*.+?(?:GTQ|Q\s?\d|\$\s?\d)", re.MULTILINE)

POR_FILA = 4

_FRANJAS = (
    ("🌅 *En la mañana*", 0, 12),
    ("☀️ *En la tarde*", 12, 18),
    ("🌙 *En la noche*", 18, 24),
)


def _horarios_del_dia(
    fecha: str,
    slots: list[OfferedSlot],
    tz: ZoneInfo,
    ahora: datetime | None = None,
    con: str | None = None,
) -> str:
    """Kora: las horas libres de un día, de 4 en 4 y alineadas (como las quiere el dueño).

    *Martes, 2 de marzo* · con Carlos
    🌅 *En la mañana*
    ```
     8:00   8:30   9:00   9:30
    10:00  10:30
    ```
    ☀️ *En la tarde*
    ```
    12:00  12:30   1:00
    ```
    El bloque ``` es letra de ancho fijo en WhatsApp: así las columnas quedan
    derechas. La franja dice si es mañana o tarde: no hace falta «a. m.».
    """
    inicios = sorted({s.start_utc.astimezone(tz) for s in slots})
    titulo = f"*{_titulo_del_dia(fecha, tz, ahora)}*"
    if con:
        titulo += f" · con {con}"
    partes = [titulo]
    for nombre, desde, hasta in _FRANJAS:
        horas = [m for m in inicios if desde <= m.hour < hasta]
        if not horas:
            continue
        celdas = [f"{(m.hour % 12) or 12}:{m.minute:02d}".rjust(5) for m in horas]
        filas = ["  ".join(celdas[i : i + POR_FILA]) for i in range(0, len(celdas), POR_FILA)]
        partes.append(f"{nombre}\n```\n" + "\n".join(filas) + "\n```")
    return "\n".join(partes)


_PIDIO_HORA = re.compile(
    r"\b\d{1,2}:\d{2}\b|\ba las? \d{1,2}\b|\b\d{1,2}\s*(a\.?\s*m\b|p\.?\s*m\b|am\b|pm\b|de la (mañana|tarde|noche)|hrs?\b)",
    re.IGNORECASE,
)


# Kora (26 dic, en vivo): la nota de voz llegó como «el lunes a las cuatro de la
# tarde», con letras, y se le volvió a preguntar la hora.
_NUMERO_EN_LETRAS = {
    "una": 1, "dos": 2, "tres": 3, "cuatro": 4, "cinco": 5, "seis": 6, "siete": 7,
    "ocho": 8, "nueve": 9, "diez": 10, "once": 11, "doce": 12,
}
_H = r"(\d{1,2}|" + "|".join(_NUMERO_EN_LETRAS) + r")"
_FRACCION = r"(?:\s+(y media|y cuarto|menos cuarto)\b)?"
_HORA_EN_LETRAS = re.compile(
    rf"\b(?:(?:a|para|como a|tipo|sobre)\s+las?|tipo)\s+{_H}\b(?!:){_FRACCION}", re.IGNORECASE
)
_HORA_CON_FRANJA = re.compile(
    rf"(?<![:\d])\b{_H}\b{_FRACCION}(?=\s+(?:de la (?:mañana|manana|tarde|noche)|en punto)\b)", re.IGNORECASE
)
_SOLO_LA_HORA = re.compile(rf"^\W*(?:las?\s+)?{_H}{_FRACCION}\W*$", re.IGNORECASE)
_MEDIODIA = re.compile(r"\b(?:al?|para el|de)\s+medio\s?d[ií]a\b", re.IGNORECASE)


def _con_horas_en_numeros(texto: str) -> str:
    """«a las cuatro y media» → «a las 4:30»; «a la una» → «a las 1»; «al mediodía» → «a las 12:00 pm»."""

    def numero(h: str, fraccion: str | None) -> str:
        n = _NUMERO_EN_LETRAS.get(h.lower()) or int(h)
        if not fraccion:
            return str(n)
        if fraccion.lower().startswith("menos"):
            return f"{(n - 2) % 12 + 1}:45"
        return f"{n}:{'30' if 'media' in fraccion.lower() else '15'}"

    texto = _MEDIODIA.sub("a las 12:00 pm", texto or "")
    texto = _HORA_EN_LETRAS.sub(lambda m: f"a las {numero(m.group(1), m.group(2))}", texto)
    return _HORA_CON_FRANJA.sub(lambda m: numero(m.group(1), m.group(2)), texto)


def _pidio_hora(texto: str | None) -> bool:
    """¿El cliente ya dijo una hora? («a las 3», «3:30», «5 de la tarde»)."""
    return bool(_PIDIO_HORA.search(_con_horas_en_numeros(texto or "")))


# Kora: lo que el cliente ya dijo no se le vuelve a preguntar. En vivo (1 dic):
# «Qué horas tienes el jueves» → servicio → barbero → y Kora le preguntó otra
# vez el servicio y luego «¿para qué día?».
_DIAS_SEMANA = {
    "lunes": 0, "martes": 1, "miercoles": 2, "jueves": 3,
    "viernes": 4, "sabado": 5, "domingo": 6,
}
_ELEGIR = re.compile(r"^\s*elegir a\s+(.+?)\s*$", re.IGNORECASE)
_PRECIO = re.compile(r"(?:GTQ|\bQ)\s?\d+|\$\s?\d+")
VENTANA_DICHO = 5  # mensajes del cliente hacia atrás donde se busca
VENTANA_FLUJO = 20  # tope de lo escogido en el flujo (barbero, servicio)
_QUIERE_MOVER = re.compile(
    r"\bmover|\bmuev|\bcambi|\breagend|\breprogram|\badelant|\bpospon|\bpasar(la)? para"
    r"|\botr[oa] (cita|fecha|hora|dia|horario|barbero)"
)
MARCA_CITA_ACTIVA = "Ya tienes una cita:"  # el dueño pidió tú
SIN_NOMBRE_DE_BARBERO = True  # barbería del tío: «No poner nombre» (dueño, 1 dic)


_HORA_24 = re.compile(r"\b([01]?\d|2[0-3]):([0-5]\d)\b(?!\s*[ap]\.?\s*m)")


def _a_12(m: re.Match[str]) -> str:
    """«14:00» → «2:00 p. m.»; «9:30» → «9:30 a. m.»."""
    hora, minuto = int(m.group(1)), m.group(2)
    return f"{hora % 12 or 12}:{minuto} {'a. m.' if hora < 12 else 'p. m.'}"


def texto_cita_activa(cita: dict[str, Any], nombre: str | None = None) -> str:
    """«Ya tienes una cita: miércoles 9, 2:00 p. m. — Afeitado con navaja con José»."""
    label = _HORA_24.sub(_a_12, _texto(cita.get("label")) or "la que agendaste")
    servicio = _texto(cita.get("service"))
    recurso = _texto(cita.get("resource"))
    detalle = ""
    if servicio:
        detalle += f" — {servicio}"
    # Barbería del tío: un solo barbero y el dueño pidió no nombrarlo.
    if recurso and f"con {recurso}" not in label and not SIN_NOMBRE_DE_BARBERO:
        detalle += f" con {recurso}"
    hola =f"¡Hola de nuevo, {nombre.split()[0]}! " if nombre and nombre.strip() else ""
    return (
        f"{hola}{MARCA_CITA_ACTIVA} {label}{detalle} 💈\n"
        "¿Quieres moverla a otro día u hora, o cancelarla?"
    )


# Sobre texto sin acentos.
_DICE_QUE_YA_QUEDO = re.compile(
    r"\bquedo (?:movid|cambiad|reagendad|reprogramad|pasad|agendad|apartad|reservad|confirmad)"
    r"|\b(?:hora|cita|lugar|espacio|corte|cejas) (?:ya )?(?:te )?quedo\b"
    r"|\b(?:fue|ha sido) (?:movid|cambiad|reagendad|reprogramad)|\bla movi\b|\bya (?:te )?la (?:cambie|pase|reagende)\b"
)
# Sin cita en la agenda, decir esto siempre es mentira (sobre texto sin acentos).
_DICE_APARTADA = re.compile(r"\b(?:qued[ao]|esta|tienes) (?:ya )?(?:apartad|reservad|agendad|confirmad)[oa]\b|\b(?:te )?(?:la|lo) (?:aparte|reserve|agende)\b(?! (?:para|a|el|hoy|manana)[^.!]*\?)")
_BOTON_ESCRITO = re.compile(r"\[(?:Agendar cita|Ver servicios|Ver horas|Elegir[^\]\n]*|S[ií], as[ií] est[aá] bien|Confirmado)\]", re.IGNORECASE)
_DICE_CANCELADA = re.compile(
    r"\b(quedo|fue|ya esta|esta|ya quedo)\s+(cancelad|anulad)|\b(la|lo|ya la) cancele\b|\bcancele tu cita"
)
_PIDE_PRECIOS = re.compile(r"\b(servicios?|menu|lista|precios?|cuanto (cuesta|cobran?|vale|sale)n?|que (tienen|hacen|ofrecen))\b")
_PIDE_MENU = re.compile(r"servicio|menu|lista|precio|otro|cambi|que (tienen|hacen|ofrecen)")
_QUIERE_PERSONA = re.compile(r"\b(hablar|persona|barbero|dueno|encargado|giuber)\b")
_PIDE_CANCELAR = re.compile(r"\bcancel|\banul|\bno (voy a poder|voy a|podre|puedo) (ir|llegar|asistir)")
# Kora (26 dic): «¿A qué hora abren el domingo?» pide el HORARIO del negocio, no
# las horas libres para cita.
_HORARIO_DE_ATENCION = re.compile(
    r"\b(abren|abres|abre|abris|abiertos?|abierta|cierran|cierras|cierra|cerrados?)\b"
    r"|\bhorarios? de (atencion|servicio|trabajo)\b"
    r"|\b(que|cual es (el|su|tu)|cuales son (los|sus|tus)|su|tu|el|dime (el|tu|su)) horario\b"
    r"|\b(que dias|(hasta|desde|de|a) que hora) (atienden|atiendes|trabajan|trabajas|estan)\b"
    r"|\b(atienden|atiendes|trabajan|trabajas) (el|los|en|hoy|manana|todos)\b"
    r"|^\W*horarios?\W*$"
)
_HORAS_PARA_CITA = re.compile(r"\b(libres?|disponib\w*|espacios?|cupos?|citas?|otro horario)\b")


def pregunta_horario_de_atencion(texto: str | None) -> bool:
    plano = _sin_acentos(texto or "")
    return bool(_HORARIO_DE_ATENCION.search(plano)) and not _HORAS_PARA_CITA.search(plano)


_PREGUNTA_HORAS = re.compile(r"\bhoras\b|\bque hora\b|\bhorarios?\b|\bdisponib|\bespacio\b")
_ERRORES_DE_CATALOGO = frozenset(
    {"falta_servicio", "servicio_desconocido", "recurso_desconocido", "recurso_no_da_servicio"}
)


def _dia_dicho(textos: list[str], tz: ZoneInfo, ahora: datetime | None = None) -> str | None:
    """El día que el cliente ya pidió («el jueves», «mañana», «hoy»), AAAA-MM-DD.

    Del mensaje más nuevo al más viejo. «en la mañana» es una franja, no
    «mañana». Si nombra dos días o pide «otro día», no se adivina.
    """
    hoy = (ahora or datetime.now(timezone.utc)).astimezone(tz).date()
    for texto in reversed(textos):
        plano = _sin_acentos(texto or "")
        if re.search(r"\botro dia\b|\bdias\b", plano):
            return None
        if re.search(r"\bpasado manana\b", plano):
            return (hoy + timedelta(days=2)).isoformat()
        dias = {d for n, d in _DIAS_SEMANA.items() if re.search(rf"\b{n}\b", plano)}
        if len(dias) > 1:
            return None
        if dias:
            return (hoy + timedelta(days=(dias.pop() - hoy.weekday()) % 7)).isoformat()
        if re.search(r"\bhoy\b", plano):
            return hoy.isoformat()
        if re.search(r"(?<!la )\bmanana\b", plano):
            return (hoy + timedelta(days=1)).isoformat()
    return None


# Kora: una hora ofrecida sigue valiendo hasta 5 minutos después de que empezó; luego ya pasó.
YA_PASO_S = 5 * 60
_AHORITA = re.compile(
    r"\bahorita\b|\bahora mismo\b|\bahora\b|\bya mismo\b|\ben este (?:momento|rato|instante)\b"
    r"|\b(?:estas?|esta|estan) (?:libre|desocupad[oa])s?\b(?! (?:el|la|los|manana|a las?))"
)
_NO_ES_AHORITA = re.compile(
    r"\bahor(?:it)?a (?:no|ya no)\b|\bpor ahora\b|\bhasta ahora\b|\bno (?:puedo|quiero|tengo) [\w ]{0,15}\bahor"
    r"|\b(?:mas tarde|despues|al rato|luego)\b"
)


def quiere_ahorita(textos: list[str] | None, tz: ZoneInfo | None = None) -> bool:
    """¿Lo que pide en este flujo es que lo atiendan YA? Manda lo último que dijo del cuándo."""
    for texto in reversed(textos or []):
        plano = _sin_acentos(texto or "")
        if _NO_ES_AHORITA.search(plano):
            return False
        if _pidio_hora(texto) or _dia_dicho([texto], tz or ZoneInfo("America/Guatemala")) not in (
            None,
            _dia_dicho(["hoy"], tz or ZoneInfo("America/Guatemala")),
        ):
            return False
        if _AHORITA.search(plano):
            return True
        if _QUIERE_MOVER.search(plano) or re.search(r"\bhoy\b", plano):
            return False
    return False


NOTA_AHORITA = (
    "El cliente quiere que lo atiendan AHORITA MISMO. Si ya dijo qué servicio quiere, llama "
    "propose_slots con ese servicio y la fecha de hoy: te dice si hay lugar ya y a qué hora. Si no "
    "ha dicho el servicio, llama propose_slots con la fecha de hoy. NUNCA digas que hay o que no "
    "hay lugar ahorita sin haberlo consultado en este turno, y no le mandes la lista de horas."
)

_MAS_TARDE = re.compile(r"\b(?:mas tarde|al rato|luego|despues|mas nochecita|mas noche)\b")
NOTA_MAS_TARDE = (
    "Le habías ofrecido venir ahorita y prefiere más tarde: NO le ha llegado ninguna lista de horas. "
    "Llama propose_slots con la fecha de hoy y el servicio que ya dijo (salvo que haya dicho otro día "
    "o una hora): el sistema le manda la lista solo, y tú escribes UNA frase preguntándole a qué hora, "
    "sin poner ni anunciar la lista."
)


def prefiere_mas_tarde(textos: list[str] | None) -> bool:
    """¿Pidió ahorita y en su último mensaje dijo «mejor más tarde»?"""
    return (
        len(textos or []) > 1
        and bool(_MAS_TARDE.search(_sin_acentos(textos[-1] or "")))
        and quiere_ahorita(textos[:-1])
    )


_HORA_DICHA = re.compile(
    r"(?:\ba las?\s+)?\b(\d{1,2})(?::(\d{2}))?\s*"
    r"(?:(de la (?:manana|tarde|noche))|([ap])\.?\s*m\b)?",
)


def _horas_del_cliente(texto: str) -> list[set[tuple[int, int]]]:
    """Las horas como las escribe un cliente: «a las 3», «3 de la tarde», «10am», «9:30»."""
    plano = _sin_acentos(_con_horas_en_numeros(texto or ""))
    out: list[set[tuple[int, int]]] = []
    for m in _HORA_DICHA.finditer(plano):
        if not (m.group(2) or m.group(3) or m.group(4) or m.group(0).startswith("a la")):
            continue  # un número suelto no es hora (puede ser el día del mes)
        h, mm = int(m.group(1)), int(m.group(2) or 0)
        if h > 23 or mm > 59:
            continue
        franja, ap = m.group(3) or "", (m.group(4) or "").lower()
        if ap or franja:
            tarde = ap == "p" or franja.endswith(("tarde", "noche"))
            out.append({((h % 12) + (12 if tarde else 0), mm)})
        elif h < 12:
            out.append({(h, mm), (h + 12, mm)})
        else:
            out.append({(h, mm)})
    return out


_NUMERO_SUELTO = re.compile(r"^\s*(?:a las?\s+)?(\d{1,2}(?::\d{2})?)\s*$", re.IGNORECASE)


def _nombra_dia(texto: str) -> bool:
    """¿Es (casi) solo un día? «Miércoles», «el jueves», «mañana», «hoy»."""
    plano = _sin_acentos(texto).strip(" .!?¿¡,")
    palabras = plano.split()
    if not palabras or len(palabras) > 3:
        return False
    return any(p in _DIAS_SEMANA or p in ("hoy", "manana") for p in palabras)


def _como_hora(textos: list[str], i: int) -> str:
    """El texto i; un número suelto justo después de preguntar horas es una hora («1» → «a las 1»)."""
    texto = textos[i] or ""
    suelto = texto
    if _SOLO_LA_HORA.match(texto):  # «cuatro», «las cuatro y media»
        solo = re.sub(r"^\W*(?:las?\s+)?", "", texto, flags=re.IGNORECASE)
        suelto = _con_horas_en_numeros(f"a las {solo}").strip(" .!,")
    m = _NUMERO_SUELTO.match(suelto)
    if m and any(
        _PREGUNTA_HORAS.search(_sin_acentos(x or "")) or _nombra_dia(x or "")
        for x in textos[max(0, i - 2) : i]
    ):
        # Kora (5 dic): «Miércoles» → le llegó la lista de horas → «12».
        return f"a las {m.group(1)}"
    return texto


def _dijo_hora(textos: list[str]) -> bool:
    """¿Lo último que escribió es una hora? («a las 3», «3 de la tarde», o «1» tras ver horarios)."""
    if not textos:
        return False
    return _pidio_hora(textos[-1]) or bool(_horas_del_cliente(_como_hora(textos, len(textos) - 1)))


def _dias_nombrados(texto: str) -> set[int]:
    """Los días de la semana que nombra («el lunes» → {0}); vacío si ninguno."""
    return {_DIAS_SEMANA[p] for p in re.findall(r"[a-z]+", _sin_acentos(texto or "")) if p in _DIAS_SEMANA}


def _hora_ya_pedida(
    textos: list[str], slots: list[OfferedSlot], tz: ZoneInfo
) -> tuple[str, OfferedSlot | None] | None:
    """La hora que pidió en sus 4 últimos mensajes: (lo que escribió, el slot).

    El slot es None si esa hora NO está libre. None del todo si no pidió hora.
    Se corta si pidió cancelar (lo de antes era otra cita), si después de la
    hora nombró un día sin hora (pregunta por ese día: va la lista), o si la
    hora era para otro día de la semana. En vivo (15 dic): «Para el miércoles
    a las 5» → «Para el lunes qué tiempo tienen disponible» → le ofreció el
    lunes a las 5 en vez de mandarle las horas del lunes.
    """
    dia_buscado = slots[0].start_utc.astimezone(tz).weekday() if slots else None
    for i in range(len(textos) - 1, max(-1, len(textos) - 5), -1):
        texto = textos[i] or ""
        if _PIDE_CANCELAR.search(_sin_acentos(texto)):
            return None
        horas = _horas_del_cliente(_como_hora(textos, i))
        if not horas:
            if _dias_nombrados(texto):
                return None
            continue
        dias = _dias_nombrados(texto)
        if dias and dia_buscado is not None and dia_buscado not in dias:
            return None
        for opciones in horas:
            for slot in slots:
                local = slot.start_utc.astimezone(tz)
                if (local.hour, local.minute) in opciones:
                    return texto, slot
        return texto, None
    return None


def _barbero_elegido(textos: list[str]) -> str | None:
    """El barbero de la última tarjeta que tocó («Elegir a José» → José)."""
    for texto in reversed(textos):
        m = _ELEGIR.match(texto or "")
        if m:
            return m.group(1)
    return None


def _hora12(momento: datetime) -> str:
    """15:30 → «3:30 p. m.»; 12:00 → «12:00 p. m.» (mediodía)."""
    sufijo = "a. m." if momento.hour < 12 else "p. m."
    return f"{momento.hour % 12 or 12}:{momento.minute:02d} {sufijo}"


def _horario_libre(slots: list[OfferedSlot], tz: ZoneInfo) -> str:
    """Kora: TODO lo libre del día en rangos, para que el cliente escoja.

    «de 8:00 a. m. a 11:30 a. m. y de 2:00 p. m. a 6:30 p. m. (cada 30 min)».
    Antes el agente escogía 3 horas y el cliente creía que no había más.
    """
    inicios = sorted({s.start_utc.astimezone(tz) for s in slots})
    if not inicios:
        return ""
    difs = [
        int((b - a).total_seconds() // 60) for a, b in zip(inicios, inicios[1:])
    ]
    paso = min((d for d in difs if d > 0), default=0)
    rangos: list[list[datetime]] = [[inicios[0]]]
    for previo, actual in zip(inicios, inicios[1:]):
        if paso and int((actual - previo).total_seconds() // 60) == paso:
            rangos[-1].append(actual)
        else:
            rangos.append([actual])
    partes = [
        f"de {_hora12(r[0])} a {_hora12(r[-1])}" if len(r) > 1 else f"a las {_hora12(r[0])}"
        for r in rangos
    ]
    return partes[0] if len(partes) == 1 else ", ".join(partes[:-1]) + " y " + partes[-1]


def _aviso_de_hoy(fecha: str, consulta: dict[str, Any], tz: ZoneInfo) -> str:
    """Si el día consultado es HOY y el negocio pide anticipación, cómo decirlo.

    En la barbería, a las 12:37 un cliente pidió «a la 1» y oyó «ya no tengo
    espacio»: estaba libre, pero la agenda pide 2 horas de anticipación.
    """
    try:
        horas = float(consulta.get("avisoMinimoHoras") or 0)
    except (TypeError, ValueError):
        horas = 0
    if horas <= 0 or fecha != datetime.now(tz).date().isoformat():
        return ""
    cuanto = f"{horas:g} hora" + ("" if horas == 1 else "s")
    return (
        f" HOY solo se aparta con al menos {cuanto} de anticipación. Si pidió una "
        "hora de hoy que ya no da ese margen, dile que es por la anticipación "
        f"(se aparta con {cuanto} antes como mínimo) — NUNCA que está ocupado — y "
        "ofrécele lo más pronto que sí hay."
    )


_HORA_EN_LABEL = re.compile(r"(?<!\d)(\d{1,2}):(\d{2})\s*([ap])\.?\s*m", re.IGNORECASE)
_DIA_EN_LABEL = re.compile(r"(?<!\d)(\d{1,2}) de ([a-záéíóú]+)", re.IGNORECASE)
_CON_EN_LABEL = re.compile(r"\bcon ([A-ZÁÉÍÓÚÑ][\wáéíóúñ]+)")


def _se_menciona_hora(slot: OfferedSlot, texto: str) -> bool:
    """¿El texto nombra la hora de este slot? (5:00 pm, 5 pm, 17:00)."""
    m = _HORA_EN_LABEL.search(slot.label)
    if not m:
        return False
    h, mm, ap = int(m.group(1)), m.group(2), m.group(3).lower()
    h24 = (h % 12) + (12 if ap == "p" else 0)
    formas = [rf"(?<!\d){h}:{mm}\s*{ap}\.?\s*m", rf"(?<![\d:]){h24:02d}:{mm}(?!\d)", rf"(?<![\d:]){h24}:{mm}(?!\d)"]
    if mm == "00":
        formas.append(rf"(?<![\d:]){h}\s*{ap}\.?\s*m\b")
    return any(re.search(f, texto, re.IGNORECASE) for f in formas)


_FECHA_EN_TEXTO = re.compile(
    r"(?<!\d)(\d{1,2}) de (enero|febrero|marzo|abril|mayo|junio|julio|agosto|sep?tiembre|octubre|noviembre|diciembre)\b",
    re.IGNORECASE,
)
_SOLO_SALUDO = re.compile(
    r"^\W*(?:hola+|buen[ao]?s?(?: (?:dias?|tardes?|noches?))?|que tal|que onda|saludos)"
    r"(?:\W+(?:hola+|buen[ao]?s?(?: (?:dias?|tardes?|noches?))?|dias?|tardes?|noches?|que tal|que onda))*\W*$"
)
_CITA_CERRADA = re.compile(r"\bqued(?:ó|o) (?:confirmada|movida|cancelada|agendada|reservada)\b", re.IGNORECASE)
_DICE_QUE_SI = re.compile(
    r"^\W*(?:s[ií]+|sip|simon|claro|dale|va|vaya|ok(?:ay|ey)?|bueno|perfecto|listo|correcto|exacto|confirmo|"
    r"confirmado|de una|por favor|esta bien|me parece|hagale|cabal|afirmativo|asi)\b"
)


def _dijo_esa_hora(slot: OfferedSlot, texto: str, tz: ZoneInfo) -> bool:
    """¿El texto nombra la hora de este slot como la escribe la gente? («a las 11», «11»)."""
    local = slot.start_utc.astimezone(tz)
    suelto = _NUMERO_SUELTO.match(texto or "")
    if suelto:
        texto = f"a las {suelto.group(1)}"
    return _se_menciona_hora(slot, (texto or "").lower()) or any(
        (local.hour, local.minute) in h for h in _horas_del_cliente(texto)
    )


def _lo_prometido(
    offered: list[OfferedSlot], bot_text: str
) -> list[OfferedSlot]:
    """Los slots ofrecidos que el ÚLTIMO mensaje del bot nombró.

    Filtra por hora; si quedan varios, por día («1 de octubre») y por
    recurso («con Marcos») cuando el mensaje los menciona.
    """
    # Kora (28 dic, en vivo): la cita quedó «confirmada para el martes 29, 4:00 p. m.»,
    # el cliente pidió «muévela para el miércoles a las 11» y se movió al miércoles a
    # las 4:00. Una cita ya cerrada no es una propuesta, y la de otro día tampoco.
    if _CITA_CERRADA.search(bot_text):
        return []
    texto = bot_text.lower()
    cands = [s for s in offered if _se_menciona_hora(s, texto)]
    fechas = {m.group(0).lower() for m in _FECHA_EN_TEXTO.finditer(texto)}
    if fechas:
        cands = [
            s for s in cands
            if not (m := _FECHA_EN_TEXTO.search(s.label)) or m.group(0).lower() in fechas
        ]
    for patron in (_DIA_EN_LABEL, _CON_EN_LABEL):
        if len(cands) <= 1:
            break
        finos = [
            s for s in cands
            if (m := patron.search(s.label)) and m.group(0).lower() in texto
        ]
        if finos:
            cands = finos
    return cands


def _pregunta_del_si(ofrecidos: dict[str, Any]) -> str:
    """Kora: cómo pedir el «sí», con lo que ya se sabe puesto.

    En vivo (29 nov), con la lista larga del día, el cliente dijo «10» y Kora
    preguntó solo «¿La cita a las 10:00 a. m.?»: sin día, sin barbero, sin precio.
    """
    servicio = _texto(ofrecidos.get("servicio")) or "<servicio>"
    con = f" con {ofrecidos['con']}" if _texto(ofrecidos.get("con")) else ""
    precio = _texto(ofrecidos.get("precio")) or "<PRECIO del catálogo>"
    return (
        "cuando elija la hora, pídele el «sí» en UN solo mensaje, así: "
        f"«¿Te aparto {servicio}{con} el <día y hora>? Son {precio}.» — con el "
        "día completo (no solo la hora) y el precio. Nunca preguntes solo la hora."
    )


def _con_servicio(result: dict[str, Any], consulta: dict[str, Any]) -> dict[str, Any]:
    """Suma a la respuesta de propose_slots qué servicio y con quién se consultó.

    Sin catálogo (CRM de agenda única) no agrega nada: la respuesta queda
    exactamente como antes.
    """
    service = consulta.get("service") if isinstance(consulta.get("service"), dict) else None
    if not service:
        return result
    extra: dict[str, Any] = {"servicio": service.get("name")}
    if service.get("durationMinutes"):
        extra["duracion_min"] = service.get("durationMinutes")
    if _texto(service.get("price")):
        extra["precio"] = _texto(service.get("price"))
    if consulta.get("resource"):
        extra["con"] = consulta.get("resource")
    elif consulta.get("seleccion") == "cliente" and result.get("ok"):
        extra["nota_recurso"] = (
            "cada horario dice con quién sería; si el lead prefiere a alguien, "
            "vuelve a consultar con recurso=<su nombre>"
        )
    return {**result, **extra}


class ToolRuntime:
    """Ejecuta las tool-calls de UN turno y acumula sus efectos."""

    def __init__(
        self,
        ctx: AppContext,
        conv: Conversation,
        crm_conversation_id: str,
        profile: BusinessProfile | None = None,
        textos_cliente: list[str] | None = None,
        nombre_guardado: str | None = None,
        cita_activa: dict[str, Any] | None = None,
        textos_flujo: list[str] | None = None,
        textos_platica: list[str] | None = None,
        cita_avisada: bool = False,
        pagina: bool = False,
        sin_menu: bool = False,
        enlace_enviado: bool = False,
        ahorita: bool = False,
    ) -> None:
        self._ctx = ctx
        self._conv = conv
        self._crm_conv_id = crm_conversation_id
        self._profile = profile or BusinessProfile()
        # Kora: lo último que escribió el cliente (del más viejo al más
        # nuevo). Red de seguridad para cuando el modelo olvida mandar el
        # servicio que el cliente ya dijo (ver `_servicio_dicho`).
        # None = quien construye el runtime no pasó la conversación (pruebas
        # viejas, usos internos): las reglas que la usan no aplican. turn.py
        # SIEMPRE la pasa, así que en producción aplican siempre.
        self._textos_cliente = None if textos_cliente is None else list(textos_cliente)
        # Kora: lo que escribió en ESTE flujo (desde la última cita
        # confirmada/movida/cancelada). Ahí se busca lo que ya escogió.
        self._textos_flujo = None if textos_flujo is None else list(textos_flujo)
        # Lo que dijo en ESTA plática (sin lo de otros días): decide el botón.
        self._textos_platica = textos_platica
        self._cita_avisada = cita_avisada
        # Kora: la página guarda citas → el primer paso es el botón con su
        # enlace; ya enviado en este pedido, se sigue por el chat.
        self._pagina = pagina
        # Kora (31 dic, Eldin): con la página, la lista «Ver servicios» ya no se
        # manda nunca: va el botón o, si ya agenda por el chat, una pregunta.
        self._sin_menu = sin_menu or pagina
        self._pregunto_servicio = False
        self._enlace_ahora: dict[str, Any] | None = None
        self._enlace_enviado = enlace_enviado
        # Kora: el negocio acepta a quien quiere venir ahorita mismo.
        self._ahorita = ahorita
        # Kora: el nombre y apellido que el cliente ya dio (de su ficha). Un
        # cliente que vuelve no tiene que repetirlo.
        self._nombre_guardado = " ".join(str(nombre_guardado or "").split()) or None
        # Kora: la cita que ya tiene por delante (CONTEXTO del CRM). El dueño
        # (30 nov): una cita por cliente.
        self._cita_activa = cita_activa if isinstance(cita_activa, dict) else None
        # Kora: lo que una herramienta ya le mandó al cliente (un saludo junto
        # a la lista o a las tarjetas). turn.py lo guarda en el historial y,
        # si `callar_respuesta`, no manda otro texto encima.
        self.textos_enviados: list[str] = []
        self.callar_respuesta = False
        # Efectos observables por turn.py:
        self.handoff_reason: str | None = None  # se ejecuta DESPUÉS de la despedida
        self.booked = False
        # Kora: para avisarle al dueño (modo dueño).
        self.nombre_reservado: str | None = None
        self.cancelacion: str | None = None
        self.booking_confirmation: dict[str, Any] | None = None
        self.pidio_otra_cita = False
        self.routed_out = False
        self.proposed = False
        # Kora: propose_slots sin fecha solo dio los días (se pregunta el día).
        self.solo_dias = False
        # Kora: la lista de horas ya la mandó el sistema en este turno.
        self.lista_enviada = False
        # Kora: las tarjetas de barberos salen una sola vez por turno.
        self.barberos_mostrados = False
        self.servicios_mostrados = False

    def _servicio_escogido(self, servicio: Any) -> bool:
        """¿El cliente escribió (o tocó en la lista) este servicio?"""
        texto = _texto(servicio)
        if not texto:
            return False
        if self._textos_cliente is None:
            return True
        buscado = _plano(texto)
        return any(buscado and buscado in _plano(t or "") for t in self._textos_cliente)

    def _nombre_valido(self, nombre: str | None) -> bool:
        if self._textos_cliente is None:
            return bool(nombre)
        if nombre and self._nombre_guardado and _plano(nombre) == _plano(self._nombre_guardado):
            return True
        return _nombre_dicho(nombre, self._textos_cliente)

    async def execute(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        try:
            if name == "coordination_consent" and getattr(self._ctx.crm, "supports_coordination", False):
                if not isinstance(args.get("consent"), bool):
                    return {"ok": False, "error": "explicit_consent_required"}
                return await self._ctx.crm.set_coordination_consent(self._crm_conv_id, args["consent"])
            if name == "list_bookings" and getattr(self._ctx.crm, "supports_agenda_v2", False):
                return {"ok": True, "bookings": await self._ctx.crm.list_bookings(self._crm_conv_id)}
            if name == "cancel_session" and getattr(self._ctx.crm, "supports_agenda_v2", False):
                if args.get("confirmation") is not True or not args.get("selection_token"):
                    return {"ok": False, "error": "confirmation_required"}
                return await self._ctx.crm.cancel_booking(self._crm_conv_id, str(args["selection_token"]), True)
            if name == "update_ficha":
                return await self._update_ficha(args)
            if name == "propose_slots":
                ofrecidos = self._si_ya_tiene_cita(await self._propose_slots(args))
                if ofrecidos.get("ok"):
                    # Kora: el precio va en la confirmación, antes del «sí».
                    ofrecidos["al_pedir_el_si"] = _pregunta_del_si(ofrecidos)
                return ofrecidos
            if name == "book_session":
                return await self._book_session(args)
            if name == "reschedule_session":
                return await self._reschedule_session(args)
            if name == "cancel_booking":
                return await self._cancel_booking(args)
            if name == "show_barbers":
                return await self._show_barbers(args)
            if name == "show_services":
                return await self._show_services(args)
            if name == "route_out":
                return await self._route_out()
            if name == "handoff":
                return self._handoff(args)
            logger.warning("tools: herramienta desconocida %r", name)
            return {"ok": False, "error": f"herramienta desconocida: {name}"}
        except CrmError as exc:
            logger.warning("tools: %s falló contra el CRM: %s", name, exc)
            return {
                "ok": False,
                "error": "crm_error",
                "detalle": "no pude completar la acción; continúa la conversación o haz handoff",
            }

    async def _update_ficha(self, args: dict[str, Any]) -> dict[str, Any]:
        # Tolera el drift del LLM: manda lo que haya, el CRM normaliza flojo.
        ficha = {k: v for k, v in args.items() if v is not None}
        # Kora: el nombre solo se guarda si el cliente lo escribió.
        if "nombre" in ficha and not self._nombre_valido(_nombre_cliente(ficha)):
            ficha.pop("nombre")
        if not ficha:
            return {"ok": True, "nota": "sin campos nuevos"}
        await self._ctx.crm.put_ficha(self._crm_conv_id, ficha)
        return {"ok": True}

    def _horario_en_conocimiento(self) -> bool:
        """¿Preguntó el horario de atención, sin ir ya agendando, y el negocio lo tiene escrito?"""
        if not self._textos_cliente or not pregunta_horario_de_atencion(self._textos_cliente[-1]):
            return False
        if _barbero_elegido(self._textos_elegidos()):
            return False  # ya escogió con quién: habla de su cita
        return bool(self._horas_del_conocimiento())

    def _horas_del_conocimiento(self) -> set[tuple[int, int]]:
        texto = f"{self._profile.kb_text or ''}\n{self._profile.instructions or ''}"
        return {h for opciones in (*_horas_en_texto(texto), *_horas_del_cliente(texto)) for h in opciones}

    async def _propose_slots(self, args: dict[str, Any]) -> dict[str, Any]:
        # Kora (28 dic, ensayo): a «Hola» le mandó el menú Y las horas de mañana.
        if self._textos_cliente and _SOLO_SALUDO.match(_sin_acentos(self._textos_cliente[-1])):
            return {
                "ok": False,
                "error": "solo_saludo",
                "detalle": "El cliente solo saludó y no ha pedido horas: NO le mandes horarios. Salúdalo y pregúntale en qué le ayudas.",
            }
        enlace = await self._mandar_enlace()
        if enlace:
            return enlace
        ya = self._quiere_ya()
        if ya and (sigue := await self._ya_ofrecida()):
            return sigue
        if self._horario_en_conocimiento():
            return {
                "ok": False,
                "error": "pregunta_el_horario",
                "detalle": (
                    "Preguntó el HORARIO DE ATENCIÓN, no las horas libres: NO se le manda la "
                    "agenda. Contéstale en una o dos frases con el horario que está en el "
                    "conocimiento del negocio (solo el de este negocio). Si preguntó por un "
                    "día, di el de ese día, o que ese día está cerrado."
                ),
            }
        fecha = _fecha_pedida(args.get("fecha"))
        if args.get("fecha") and fecha is None:
            return {
                "ok": False,
                "error": "fecha_invalida",
                "detalle": "fecha va como AAAA-MM-DD (p. ej. 2026-09-17); vuelve a llamar",
            }
        # Agenda por recurso: qué servicio y, si el lead pidió a alguien, con
        # quién. Solo viajan si vienen: un CRM sin catálogo no los conoce, y
        # los clientes de prueba tampoco.
        servicio = _texto(args.get("servicio"))
        recurso = _texto(args.get("recurso"))
        # Kora: lo que el cliente ya dijo no se pierde aunque el modelo lo
        # olvide. En vivo (1 dic): eligió a José y la lista salió de todos, y
        # dijo «el jueves» y le volvieron a preguntar el día.
        recientes = (self._textos_cliente or [])[-VENTANA_DICHO:]
        deducido = False
        if not recurso and not args.get("_sin_barbero"):
            recurso = _barbero_elegido(self._textos_elegidos())
            deducido = bool(recurso)
        if not fecha and not args.get("fecha"):
            fecha = _dia_dicho(recientes, _zona_del_negocio(self._ctx))
        if ya:
            fecha = datetime.now(_zona_del_negocio(self._ctx)).date().isoformat()
        catalogo: dict[str, Any] = {}
        if servicio:
            catalogo["service"] = servicio
        if recurso:
            catalogo["resource"] = recurso
        # La conversación va SIEMPRE: es contra ella que el CRM registra la
        # oferta, y sin ella no hay nada reservable después.
        try:
            consulta = await self._ctx.crm.consultar_huecos(
                self._crm_conv_id,
                date=fecha,
                limit=MAX_OFFERED,
                per_day=OFFER_PER_DAY,
                days=OFFER_DAYS,
                **catalogo,
            )
        except AgendaUnavailable:
            return self._sin_agenda()
        except CatalogoRechazado as exc:
            if deducido and exc.code in ("unknown_resource", "resource_not_offering_service"):
                # El barbero lo deduje yo y no cuadra: se consulta sin él.
                return await self._propose_slots({**args, "_sin_barbero": True})
            dicho = (
                _servicio_dicho(self._textos_elegidos(), exc.services)
                if exc.code == "service_required" and not servicio
                else None
            )
            if not dicho and exc.code == "service_required" and not servicio and not self.cancelacion:
                # Kora: va una cita por cliente, así que pide horas para la que ya tiene.
                dicho = _servicio_dicho([_texto((self._cita_activa or {}).get("service")) or ""], exc.services)
            if not dicho:
                if exc.code == "service_required" and exc.services and self._textos_cliente is not None:
                    return await self._horas_primero(fecha, recurso, exc.services)
                return _catalogo_para_llm(exc, servicio, recurso)
            # El cliente ya nombró el servicio y el modelo no lo mandó: se
            # consulta con ese, en vez de dejar al modelo dando vueltas.
            logger.info("tools: servicio deducido de lo que escribió el cliente: %s", dicho)
            servicio = dicho
            catalogo["service"] = dicho
            try:
                consulta = await self._ctx.crm.consultar_huecos(
                    self._crm_conv_id,
                    date=fecha,
                    limit=MAX_OFFERED,
                    per_day=OFFER_PER_DAY,
                    days=OFFER_DAYS,
                    **catalogo,
                )
            except AgendaUnavailable:
                return self._sin_agenda()
            except CatalogoRechazado as exc2:
                return _catalogo_para_llm(exc2, servicio, recurso)
        query = consulta.get("query") if isinstance(consulta.get("query"), dict) else None
        if fecha:
            return _con_servicio(
                await self._huecos_del_dia(fecha, consulta["slots"], query, consulta), consulta
            )

        slots = _slots_from_payload(self._conv.id, consulta["slots"])
        if not slots:
            return _con_servicio(
                {
                    "ok": False,
                    "error": "sin_disponibilidad",
                    "detalle": "no hay horarios abiertos; ofrece handoff para coordinar directo",
                },
                consulta,
            )
        await self._ctx.store.replace_offered_slots(self._conv.id, slots)
        # Kora: sin día pedido NO se le dan horas ni se le escoge el día: se le
        # pregunta (el dueño, 29 nov: «mejor que le pregunte al cliente»).
        self.proposed = True  # ya está agendando (fase), aunque no vio horas
        self.solo_dias = True
        tz = _zona_del_negocio(self._ctx)
        dias = sorted({s.start_utc.astimezone(tz).date().isoformat() for s in slots})
        cobertura = _cobertura(query)
        return _con_servicio(
            {
                "ok": True,
                "pregunta_el_dia": True,
                "dias_con_agenda": [_titulo_del_dia(d, tz) for d in dias],
                **{k: v for k, v in cobertura.items() if k != "instrucciones"},
                "instrucciones": (
                    "TODAVÍA NO le digas horas ni le escojas el día: pregúntale "
                    "«¿Para qué día te gustaría tu cita?». Cuando te diga el día, "
                    "llama propose_slots con fecha=AAAA-MM-DD de ese día. "
                    + cobertura["instrucciones"]
                ),
            },
            consulta,
        )

    async def _huecos_del_dia(
        self,
        fecha: str,
        raw: list[dict[str, Any]],
        query: dict[str, Any] | None,
        consulta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Un día concreto: todas sus horas, o por qué no hay ninguna.

        Un CRM que no conoce `date` la ignora y devuelve el reparto de
        siempre; eso se nota porque no regresa `query.date`. Entonces el día
        NO se consultó, y decirle al lead "ese día no hay" sería mentirle.
        """
        if not query or query.get("date") != fecha:
            return await self._dia_no_consultado(fecha, raw)
        status = query.get("status")
        slots = _slots_from_payload(self._conv.id, raw, limit=MAX_OFFERED_DIA)
        tz = _zona_del_negocio(self._ctx)
        aviso = _aviso_de_hoy(fecha, consulta or {}, tz)
        if status == "available" and slots:
            horas = [s.label.rsplit(",", 1)[-1].strip() for s in slots]
            con = _texto((consulta or {}).get("resource"))
            lista = _horarios_del_dia(fecha, slots, tz, con=con)
            await self._ctx.store.replace_offered_slots(self._conv.id, slots)
            self.proposed = True
            self.solo_dias = False
            if self._quiere_ya():
                return self._para_ya(fecha, slots, consulta or {}, tz)
            # Kora: si el cliente no dijo hora, la lista la manda el sistema
            # tal cual (el modelo la reacomodaba a su gusto) y el modelo solo
            # pregunta la hora.
            # (Sin textos del cliente —herramienta llamada fuera de un turno—
            # no se manda nada por su cuenta.)
            ultimo = (self._textos_cliente or [""])[-1]
            # Kora: la hora que pidió antes (p. ej. antes de escoger servicio y
            # barbero) no se le vuelve a preguntar.
            antes = None if _dijo_hora(self._textos_cliente or []) else _hora_ya_pedida(self._textos_cliente or [], slots, tz)
            no_libre = ""
            if antes and antes[1] is None:
                no_libre = (
                    f" Te había pedido «{antes[0]}» y ese día NO está libre así: "
                    "díselo en la misma frase."
                )
                antes = None
            if antes:
                texto_hora, slot = antes
                return {
                    "ok": True,
                    "fecha": fecha,
                    "horas_libres": horas,
                    "slots": _slots_for_llm(slots),
                    "hora_ya_pedida": texto_hora,
                    "instrucciones": (
                        f"Ya te había dicho «{texto_hora}» y {slot.label} SÍ está "
                        "libre: NO le mandes la lista ni le preguntes la hora; pídele "
                        "el «sí» de una. Para reservar usa el start_utc de ese slot."
                        + aviso
                    ),
                }
            if (
                self._textos_cliente is not None
                and not _dijo_hora(self._textos_cliente)
                and await self._mandar_lista(lista)
            ):
                return {
                    "ok": True,
                    "fecha": fecha,
                    "horas_libres": horas,
                    "lista_enviada": True,
                    "slots": _slots_for_llm(slots),
                    "instrucciones": (
                        "Ya le llegó la lista con TODAS las horas libres de ese "
                        "día. NO la repitas ni escribas horas: en UNA frase corta "
                        "pregúntale a qué hora le va mejor. Para reservar usa el "
                        "start_utc del slot (viene en UTC, no se lo digas)."
                        + no_libre
                        + aviso
                    ),
                }
            return {
                "ok": True,
                "fecha": fecha,
                # La lista corta de horas va aparte a propósito: en la
                # autoprueba, con las 11:00 dentro de `slots`, el modelo
                # contestó "a las 11 no tengo espacio". Leer "11:00" en una
                # lista de horas no se presta a esa confusión.
                "horas_libres": horas,
                "horarios_del_dia": lista,
                "slots": _slots_for_llm(slots),
                "instrucciones": (
                    f"horas libres del {fecha} (hora del negocio): "
                    f"{', '.join(horas)}. Si pidió una hora y ESTÁ en esa "
                    "lista, SÍ está libre: ofrécesela. Si no pidió hora, mándale "
                    "`horarios_del_dia` TAL CUAL (con sus bloques ``` y todas las "
                    "horas: la hora la ESCOGE EL CLIENTE, no le recortes la lista "
                    "ni la reacomodes), y "
                    "pregúntale «¿A qué hora te va mejor?». Si pidió una que no "
                    "está, dilo y dile las más cercanas. Para reservar usa el "
                    "start_utc del slot (viene en UTC, no se lo digas al lead)."
                    + aviso
                ),
            }
        # Sin horas ese día. La oferta anterior se conserva (igual que en el
        # CRM): lo que ya se le ofreció sigue siendo reservable.
        con_quien = _texto((consulta or {}).get("resource")) or _texto((query or {}).get("resource"))
        sus_dias = await self._dias_de(con_quien, consulta) if status == "closed" and con_quien else []
        motivo = {
            "closed": (
                f"{con_quien} no atiende el {fecha} (el negocio sí abre). Dilo "
                f"así, sin decir «no hay agenda», y ofrécele otro día con {con_quien} "
                "o ese mismo día con otro barbero"
                + (f". {con_quien} tiene espacio estos días: {', '.join(sus_dias)} (díselos)" if sus_dias else "")
                + ". Si pregunta qué días atiende, "
                f"llama propose_slots con recurso={con_quien} y SIN fecha: te "
                "devuelve sus próximos días con espacio"
                if con_quien
                else f"el {fecha} el negocio no abre"
            ),
            "full": (
                f"el {fecha} ya no quedan horarios libres"
                + (
                    " que den la anticipación mínima. Es por la anticipación"
                    " (dilo así), no porque esté todo ocupado"
                    if aviso
                    else ""
                )
            ),
            "past": f"el {fecha} ya pasó; confirma qué día quiso decir",
            "beyond_horizon": (
                f"todavía no se abre agenda para el {fecha} (se agenda hasta el "
                f"{query.get('horizonEnd')}). Dilo así — no es que esté lleno — y "
                "ofrécele lo más lejano que sí haya o que te escriba más cerca de la fecha"
            ),
        }.get(str(status), f"el {fecha} no tiene horarios libres")
        return {
            "ok": False,
            "error": "dia_sin_horarios",
            "fecha": fecha,
            "estado": status,
            "detalle": (
                f"{motivo}. Díselo derecho y ofrécele otro día — NUNCA acomodes "
                "su petición en otro día como si fuera lo mismo."
            ),
        }

    def _quiere_ya(self) -> bool:
        """Kora: pidió que lo atiendan ahorita, y este negocio acepta."""
        platica = self._textos_platica
        textos = self._textos_elegidos() if platica is None else platica
        return self._ahorita and quiere_ahorita(textos, _zona_del_negocio(self._ctx))

    async def _ya_ofrecida(self) -> dict[str, Any] | None:
        """Le acabo de ofrecer «2:15» y contesta su nombre o «sí»: es ESA hora, no otra nueva.

        Volver a consultar a las 2:17 daría las 2:25 y le cambiaría la hora que
        ya aceptó (el CRM la respeta unos minutos).
        """
        recientes = await self._ctx.store.recent_messages(self._conv.id, 8)
        bot = next((m for m in reversed(recientes) if m.role == "assistant"), None)
        ultimo = (self._textos_cliente or [""])[-1]
        if bot is None or _AHORITA.search(_sin_acentos(ultimo)):
            return None
        ofrecidos = await self._ctx.store.get_offered_slots(self._conv.id)
        ahora = datetime.now(timezone.utc)
        if _CITA_CERRADA.search(bot.content or ""):
            return None
        tz = _zona_del_negocio(self._ctx)
        # Por la hora y no por la fecha: al ofrecerle mover la cita, el mensaje nombra
        # también el día de la que ya tiene. Lo de ahorita siempre es hoy.
        cerca = [s for s in ofrecidos if _dijo_esa_hora(s, bot.content or "", tz) and -YA_PASO_S <= (s.start_utc - ahora).total_seconds() <= 12 * 60]
        if len(cerca) != 1:
            return None
        hora = _hora12(cerca[0].start_utc.astimezone(_zona_del_negocio(self._ctx)))
        return {
            "ok": True,
            "hora": hora,
            "slots": _slots_for_llm(cerca),
            "instrucciones": (
                f"Ya le ofreciste las {hora} de hoy y siguen apartables: NO le cambies la hora. Si ya dijo "
                "que sí y tienes su nombre y apellido, llama book_session con ese start_utc ahora; si falta "
                "algo, pídeselo en una frase."
            ),
        }

    def _para_ya(
        self, fecha: str, slots: list[OfferedSlot], consulta: dict[str, Any], tz: ZoneInfo
    ) -> dict[str, Any]:
        """Una sola hora: la de ahorita o, si está ocupado, la siguiente libre."""
        ya = _parse_utc(str(consulta.get("ahorita") or ""))
        slot = next((s for s in slots if s.start_utc == ya), None) or slots[0]
        hora = _hora12(slot.start_utc.astimezone(tz))
        libre = ya is not None and slot.start_utc == ya
        return {
            "ok": True,
            "fecha": fecha,
            "hay_lugar_ahorita": libre,
            "hora": hora,
            "slots": _slots_for_llm([slot]),
            "instrucciones": (
                (
                    f"SÍ hay lugar ahorita: a las {hora}, para que le dé tiempo de llegar. "
                    if libre
                    else f"Ahorita NO se puede (hay alguien o no da tiempo). La hora libre más cercana es a las {hora}. "
                )
                + "Díselo en una frase, con el servicio y el precio, y pregúntale si se la apartas a "
                f"esa hora ({hora}). NO le mandes la lista de horas. Si falta su nombre y apellido, "
                "pídeselo ahí mismo. Para reservar usa el start_utc de ese slot. Si quiere otra hora, "
                "llama propose_slots otra vez."
            ),
        }

    async def _dias_de(self, recurso: str, consulta: dict[str, Any] | None) -> list[str]:
        """Los próximos días con espacio de ese barbero («miércoles 9», …)."""
        servicio = (consulta or {}).get("service")
        nombre = _texto(servicio.get("name")) if isinstance(servicio, dict) else _texto(servicio)
        catalogo: dict[str, Any] = {"resource": recurso}
        if nombre:
            catalogo["service"] = nombre
        try:
            otra = await self._ctx.crm.consultar_huecos(
                self._crm_conv_id, limit=MAX_OFFERED, per_day=1, days=OFFER_DAYS, **catalogo
            )
        except (CrmError, AgendaUnavailable, CatalogoRechazado) as exc:
            logger.info("tools: no pude ver los días de %s: %s", recurso, exc)
            return []
        tz = _zona_del_negocio(self._ctx)
        slots = _slots_from_payload(self._conv.id, otra.get("slots") or [])
        dias = sorted({x.start_utc.astimezone(tz).date().isoformat() for x in slots})
        return [_titulo_del_dia(d, tz) for d in dias]

    async def _mandar_lista(self, lista: str) -> bool:
        """Manda la lista de horas por el CRM. False si no se pudo (la escribe el modelo)."""
        try:
            await self._ctx.crm.send_message(self._crm_conv_id, lista)
        except CrmError as exc:
            logger.warning("tools: no pude mandar la lista de horas: %s", exc)
            return False
        self.textos_enviados.append(lista)
        self.lista_enviada = True
        return True

    async def _dia_no_consultado(
        self, fecha: str, raw: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """El CRM ignoró `fecha` (un raíz de antes de la consulta por día).

        Contestó con el reparto de siempre —unas horas de unos cuantos días—
        y lo registró como la oferta de esta conversación. En el e2e contra
        raíz, con solo las mañanas a la vista, el agente le dijo al lead
        «mañana solo tengo por la mañana»: eso no lo sabe nadie. Se le da lo
        que SÍ ve, dicho como lo que es (una parte), y el espejo queda igual
        que la oferta que el CRM acaba de registrar.
        """
        tz = _zona_del_negocio(self._ctx)
        del_dia: list[OfferedSlot] = []
        otros: list[OfferedSlot] = []
        for crudo in raw[:MAX_OFFERED]:
            convertido = _slots_from_payload(self._conv.id, [crudo])
            if not convertido:
                continue
            slot = convertido[0]
            dia = str(crudo.get("dayIso") or "") or slot.start_utc.astimezone(tz).strftime("%Y-%m-%d")
            (del_dia if dia == fecha else otros).append(slot)
        slots = del_dia + otros
        if not slots:
            return {
                "ok": False,
                "error": "consulta_por_dia_no_disponible",
                "fecha": fecha,
                "detalle": (
                    f"No pude revisar el {fecha} y ahora no veo horarios. NO digas "
                    "que ese día no hay agenda ni que está lleno: no lo sabes. "
                    "Ofrécele que el equipo le confirme el horario (handoff)."
                ),
            }
        await self._ctx.store.replace_offered_slots(self._conv.id, slots)
        self.proposed = True
        if del_dia:
            horas = [s.label.rsplit(",", 1)[-1].strip() for s in del_dia]
            visto = (
                f"Del {fecha} veo {', '.join(horas)}, pero son solo ALGUNAS horas: "
                "puede haber más libres ese día que no veo. "
            )
        else:
            horas = []
            visto = (
                f"Del {fecha} no veo ninguna hora en esta lista, y eso NO quiere "
                "decir que no haya. "
            )
        return {
            "ok": True,
            "fecha": fecha,
            "consulta_por_dia": "no_disponible",
            "horas_que_veo_de_ese_dia": horas,
            "slots": _slots_for_llm(slots),
            "instrucciones": (
                f"No pude revisar el {fecha} completo: solo veo unas horas "
                "sueltas de unos cuantos días, NO toda la agenda. "
                + visto
                + "Dile qué horarios SÍ ves (máximo 3, con su etiqueta tal cual; "
                "primero los de ese día) y pregúntale si le acomoda alguno. Si "
                "pidió una hora o una franja que no está en la lista (la tarde, "
                "por ejemplo), NO des a entender que ese día no la hay —ni «solo "
                "hay en la mañana», ni «¿prefieres otro día para la tarde?»—: "
                "ofrécele que el equipo le confirme esa hora (handoff) o revisar "
                "otro día. NUNCA digas que ese día solo hay mañana o tarde, que a "
                "cierta hora no hay, ni que está lleno: no lo sabes."
            ),
        }

    async def _resolve_offered(
        self, args: dict[str, Any], accion: str
    ) -> tuple[OfferedSlot | None, dict[str, Any] | None]:
        """Slot elegido, o el error listo para devolverle al LLM.

        Validación server-side por epoch exacto: solo lo ofrecido es reservable.
        """
        wanted = _parse_utc(str(args.get("start_utc") or ""))
        offered = await self._ctx.store.get_offered_slots(self._conv.id)
        if wanted is None:
            return None, {
                "ok": False,
                "error": "start_utc_invalido",
                "slots_ofrecidos": _slots_for_llm(offered),
            }
        chosen = next(
            (
                s
                for s in offered
                if int(s.start_utc.timestamp()) == int(wanted.timestamp())
            ),
            None,
        )
        if chosen is None:
            logger.info(
                "tools: %s rechazado — %s no está entre los ofrecidos",
                accion,
                args.get("start_utc"),
            )
            return None, {
                "ok": False,
                "error": "slot_no_ofrecido",
                "detalle": "solo puedes agendar un horario que ya ofreciste",
                "slots_ofrecidos": _slots_for_llm(offered),
            }
        chosen, error = await self._contra_lo_prometido(chosen, offered, args, accion)
        if error is not None:
            return None, error
        # Deja rastro de sobre qué frase del lead se tomó la decisión: cuando
        # una cita sale mal, esto dice si hubo confirmación o se asumió.
        logger.info(
            "tools: %s a %s (el lead confirmó con: %r)",
            accion,
            chosen.label,
            str(args.get("dia_confirmado") or "")[:120],
        )
        return chosen, None

    async def _contra_lo_prometido(
        self,
        chosen: OfferedSlot,
        offered: list[OfferedSlot],
        args: dict[str, Any],
        accion: str,
    ) -> tuple[OfferedSlot, dict[str, Any] | None]:
        """El «sí» del lead es a la hora que el bot le PROPUSO, no a otra de la lista.

        Pasó en vivo (2026-09-30): el bot ofreció «5:00 pm con Marcos», el lead
        dijo «sí» y el modelo mandó el start_utc de las 6:00 pm — también
        ofrecido (propose_slots guarda toda la lista), así que la validación
        por epoch no lo frenaba. Si el último mensaje del bot nombró otra hora
        y el lead no pidió la elegida, se corrige a la prometida (si es una
        sola) o se rechaza con solo las prometidas.
        """
        recientes = await self._ctx.store.recent_messages(self._conv.id, 8)
        ultimo_bot = next(
            (m for m in reversed(recientes) if m.role == "assistant"), None
        )
        if ultimo_bot is None:
            return chosen, None
        prometidos = _lo_prometido(offered, ultimo_bot.content)
        if not prometidos or chosen in prometidos:
            return chosen, None
        # Lo que el lead escribió DESPUÉS de esa propuesta (y su cita textual)
        # manda: si pidió otra hora, esa es la buena.
        del_lead = [
            m.content or "" for m in recientes
            if m.role == "user" and m.id > ultimo_bot.id
        ] + [str(args.get("dia_confirmado") or "")]
        tz = _zona_del_negocio(self._ctx)
        if any(_dijo_esa_hora(chosen, t, tz) for t in del_lead):
            return chosen, None
        if len(prometidos) == 1:
            logger.warning(
                "tools: %s corregido — el modelo eligió %s pero el bot prometió %s",
                accion,
                chosen.label,
                prometidos[0].label,
            )
            return prometidos[0], None
        return chosen, {
            "ok": False,
            "error": "slot_distinto_al_prometido",
            "detalle": "el lead aceptó uno de los horarios de tu último mensaje; usa el start_utc de ese",
            "slots_ofrecidos": _slots_for_llm(prometidos),
        }

    async def _falta_el_si(self, start_utc: Any, pregunta: str) -> dict[str, Any] | None:
        """Kora (28 dic, en vivo): movió la cita sin preguntar «¿Te la muevo…?».

        Pasa si el agente le propuso ESA hora en su último mensaje, o si el
        cliente contestó que sí. None = se puede seguir.
        """
        if not self._textos_cliente:
            return None
        inicio = _parse_utc(str(start_utc or ""))
        offered = await self._ctx.store.get_offered_slots(self._conv.id)
        slot = next((s for s in offered if s.start_utc == inicio), None)
        if slot is None:
            return None  # lo resuelve _resolve_offered
        if _DICE_QUE_SI.search(_sin_acentos(self._textos_cliente[-1])):
            return None
        propuesta = await self._ultima_propuesta()
        if (
            "?" in propuesta
            and not _CITA_CERRADA.search(propuesta)
            and _dijo_esa_hora(slot, propuesta, _zona_del_negocio(self._ctx))
        ):
            return None
        return {
            "ok": False,
            "error": "falta_el_si",
            "detalle": (
                "Todavía NO hice el cambio: falta que el cliente diga que sí. Esa hora SÍ está "
                f"libre. Pregúntale en UN solo mensaje: «{pregunta} {slot.label}?» y vuelve a "
                "llamar esta herramienta con el mismo start_utc cuando conteste que sí."
            ),
        }

    def _sin_agenda(self) -> dict[str, Any]:
        """Este CRM no tiene agenda: dejar de prometer citas, no reintentar.

        No es para siempre. La bandera AGENDA se enciende y se apaga en el CRM
        sin avisarle a Nea: se apaga en este turno y en la sonda, que vuelve a
        preguntar cuando vence su TTL (app/agenda.py). Antes se quedaba
        apagada hasta reiniciar el proceso. Solo llega aquí el 404 VACÍO de la
        bandera; el que trae el sobre de error del CRM es un fallo normal de
        la petición (ver `_agenda_apagada` en app/crm.py).
        """
        self._ctx.agenda_enabled = False
        sonda = getattr(self._ctx, "agenda_sonda", None)
        if sonda is not None:
            sonda.marcar_apagada()
        logger.info(
            "tools: el CRM no expone agenda — agendamiento desactivado hasta la próxima sonda"
        )
        return {
            "ok": False,
            "error": "sin_agenda",
            "detalle": (
                "este negocio no agenda por aquí; no ofrezcas horarios ni "
                "prometas cita — resuelve lo que puedas y haz handoff"
            ),
        }

    async def _resync_offer(
        self, exc: SlotNotOffered, accion: str
    ) -> dict[str, Any]:
        """El CRM no reconoce ese horario: su lista manda, la nuestra se tira.

        Pasa cuando el espejo local quedó viejo — por ejemplo si el CRM
        reemplazó la oferta por su cuenta. Antes esto caía en el `except
        CrmError` genérico y el agente solo decía "no pude"; ahora vuelve a
        ofrecer lo que el CRM sí tiene registrado.
        """
        fresh = _slots_from_payload(self._conv.id, exc.slots)
        await self._ctx.store.replace_offered_slots(self._conv.id, fresh)
        logger.info(
            "tools: %s rechazado por el CRM (no ofrecido) — oferta resincronizada a %d",
            accion,
            len(fresh),
        )
        if not fresh:
            return {
                "ok": False,
                "error": "slot_no_ofrecido",
                "detalle": (
                    "el CRM no tiene horarios ofrecidos en esta conversación; "
                    "vuelve a llamar propose_slots antes de agendar"
                ),
            }
        return {
            "ok": False,
            "error": "slot_no_ofrecido",
            "detalle": (
                "ese horario ya no está ofrecido; ofrécele estos, que son los "
                "que el negocio tiene reservados para esta conversación"
            ),
            "slots": _slots_for_llm(fresh),
        }

    async def _book_session(self, args: dict[str, Any]) -> dict[str, Any]:
        # Kora: cliente que vuelve — si el modelo no manda nombre, va el guardado.
        if not _nombre_cliente(args) and self._nombre_guardado:
            args = {**args, "nombre": self._nombre_guardado}
        # Kora: sin el nombre y apellido que el cliente escribió, no se
        # reserva. El horario sigue ofrecido: se reserva cuando lo dé.
        if self._textos_cliente is not None and not self._nombre_valido(_nombre_cliente(args)):
            return {
                "ok": False,
                "error": "falta_nombre",
                "detalle": (
                    "Todavía no reservé. Si el cliente ya escribió su nombre y "
                    "apellido en esta conversación, volvé a llamar book_session "
                    "con ese nombre tal cual. Si no, pedíselo con esta idea: "
                    "«Para agendarte necesito tu nombre y apellido, ¿me los "
                    "pasas?» (es obligatorio; nunca digas «cómo quieres que "
                    "aparezca»). Cuando te lo escriba, volvé a llamar "
                    "book_session con el mismo start_utc y ese nombre."
                ),
            }
        if self.booked:
            # Kora (27 dic, ensayo): con un «sí» a dos citas reservaba las dos y la
            # confirmación solo decía la última.
            self.pidio_otra_cita = True
            return {
                "ok": False,
                "error": "una_cita_por_cliente",
                "detalle": "La primera SÍ quedó reservada; esta no. Va una cita por cliente y el sistema ya se lo explica.",
            }
        if self._cita_activa and not self.cancelacion:
            cual = _texto(self._cita_activa.get("label")) or "una cita por delante"
            return {
                "ok": False,
                "error": "ya_tiene_cita",
                "detalle": (
                    f"NO reservé: ya tiene cita ({cual}) y es una cita por "
                    "cliente. Pregúntale en UNA frase si quiere MOVER esa cita a "
                    "este horario (reschedule_session con el mismo start_utc) o "
                    "cancelarla."
                ),
            }
        ultimo = (self._textos_cliente or [""])[-1] or ""
        if ultimo and _plano(ultimo) == _plano(_nombre_cliente(args) or ""):
            # Kora (26 dic, ensayo): daba su nombre y la cita quedaba reservada sin que
            # hubiera dicho que sí.
            return {
                "ok": False,
                "error": "falta_el_si",
                "detalle": (
                    "NO reservé: solo dio su nombre, todavía no dijo que sí. Pregúntale en un "
                    "mensaje: «¿Te aparto <servicio> el <día> a las <hora>? Son <precio>.» y "
                    "reserva cuando conteste que sí."
                ),
            }
        rehecha = await self._oferta_con_lo_elegido(args.get("start_utc"))
        if rehecha is not None:
            return rehecha
        chosen, error = await self._resolve_offered(args, "book_session")
        if error is not None or chosen is None:
            return error or {"ok": False, "error": "slot_no_ofrecido"}
        try:
            consent = args.get("recordatorios_aceptados") is True
            if getattr(self._ctx.crm, "supports_agenda_v2", False):
                result = await self._ctx.crm.create_booking(
                    self._crm_conv_id, _iso_z(chosen.start_utc), reminder_consent=consent
                )
            else:
                result = await self._ctx.crm.create_booking(
                    self._crm_conv_id, _iso_z(chosen.start_utc)
                )
        except SlotTaken as exc:
            # El slot se ocupó entre oferta y elección: alternativas frescas.
            fresh = _slots_from_payload(self._conv.id, exc.slots)
            await self._ctx.store.replace_offered_slots(self._conv.id, fresh)
            return {
                "ok": False,
                "error": "slot_taken",
                "detalle": "ese horario se acaba de ocupar; discúlpate breve y ofrece estas alternativas",
                "slots": _slots_for_llm(fresh),
            }
        except SlotNotOffered as exc:
            return await self._resync_offer(exc, "book_session")
        except AgendaUnavailable:
            return self._sin_agenda()
        await self._ctx.store.clear_offered_slots(self._conv.id)
        self.booked = True
        meeting_url, link_pending = _meeting(result)
        presencial = result.get("presencial") is True
        if presencial:
            # En persona no hay enlace que dar ni que prometer, aunque un CRM
            # viejo lo mandara.
            meeting_url, link_pending = None, False
        servicio = _texto(result.get("service"))
        indicaciones = _texto(result.get("instructions"))
        self.booking_confirmation = {
            "label": chosen.label or result.get("label"),
            "meeting_url": meeting_url,
            "link_pending": link_pending,
            "reminder_consent": bool(result.get("reminderConsent", False)),
            "service": servicio,
            "instructions": indicaciones,
            "location": _ubicacion(result),
        }
        ficha_cita: dict[str, Any] = {"calificado": True, "resultado": "agendo"}
        nombre = _nombre_cliente(args)
        if nombre and self._nombre_valido(nombre):
            ficha_cita["nombre"] = nombre
            self.nombre_reservado = nombre
        try:
            await self._ctx.crm.put_ficha(self._crm_conv_id, ficha_cita)
        except CrmError as exc:  # best-effort: la cita ya existe
            logger.warning("tools: no pude actualizar ficha tras booking: %s", exc)
        out: dict[str, Any] = {
            "ok": True,
            # La etiqueta del slot ofrecido trae el día en palabras; la del
            # CRM es la corta. Se repite ESTA para que el lead lea el día.
            "label": chosen.label or result.get("label"),
            "meeting_url": meeting_url,
            "enlace_pendiente": link_pending,
            "recordatorios_activados": bool(result.get("reminderConsent", False)),
            "instrucciones": _instrucciones_de_cita(
                movida=False,
                meeting_url=meeting_url,
                link_pending=link_pending,
                presencial=presencial,
                indicaciones=indicaciones,
            ),
        }
        if servicio:
            out["servicio"] = servicio
        # "con Luis" solo cuando el cliente elige (el CRM manda resourceLabel):
        # la cabina que asigna el sistema no se le menciona.
        if _texto(result.get("resource")) and _texto(result.get("resourceLabel")):
            out["con"] = _texto(result.get("resource"))
        if indicaciones:
            out["indicaciones"] = indicaciones
        if presencial:
            out["presencial"] = True
        return out

    def _es_la_cita_que_tiene(self, texto: str) -> bool:
        """¿Habla de la cita que SÍ está en la agenda (misma hora y mismo día)?"""
        label = _texto((self._cita_activa or {}).get("label")) or ""
        hora = _HORA_EN_LABEL.search(label)
        if not hora:
            return False
        h, mm, ap = int(hora.group(1)), int(hora.group(2)), hora.group(3).lower()
        if not any(((h % 12) + (12 if ap == "p" else 0), mm) in x for x in _horas_del_cliente(texto)):
            return False
        dias, fechas = _dias_nombrados(texto), {m.group(0).lower() for m in _FECHA_EN_TEXTO.finditer(texto)}
        fecha = _FECHA_EN_TEXTO.search(label)
        return (not dias or bool(dias & _dias_nombrados(label))) and (
            not fechas or not fecha or fecha.group(0).lower() in fechas
        )

    async def sin_respaldo(self, texto: str | None) -> str | None:
        """Kora: por qué este texto promete algo que no pasó, o None.

        En vivo (29 nov): Kora escribió una lista de horarios sin consultar la
        agenda, y luego dijo «Confirmado ✅» sin reservar nada.
        """
        if not texto or self.booking_confirmation:
            return None
        if _BOTON_ESCRITO.search(texto):
            # Kora (31 dic, ensayo): copió del historial «[Agendar cita]», que no es un botón.
            return (
                "escribiste un botón a mano entre corchetes y el cliente no puede tocarlo. Los botones "
                "los manda la herramienta. Si dijo que sí a una hora que le ofreciste, llama "
                "reschedule_session (ya tiene cita) o book_session (no tiene) ahora; si pide el botón, "
                "show_services; si no, contéstale sin corchetes"
            )
        if (
            "?" not in texto
            and _MENCIONA_HORA.search(texto)
            and _DICE_CONFIRMADA.search(texto)
        ):
            return (
                "dice que la cita quedó confirmada, pero en este turno NO se "
                "reservó nada. Si el cliente ya dijo que sí a un horario que le "
                "ofreciste, llama book_session (o reschedule_session) ahora; si "
                "no, pregúntale. Nunca digas que quedó si la herramienta no lo hizo"
            )
        ultimo = _sin_acentos((self._textos_cliente or [""])[-1] or "")
        if (
            not self._cita_activa
            and not self.booked
            and "?" not in texto
            and _horas_en_texto(texto)
            and _DICE_APARTADA.search(_sin_acentos(texto))
        ):
            # Kora (31 dic, ensayo): dio su nombre y le dijo «Queda apartado: Corte hoy a las
            # 2:45», sin guardar nada ni preguntarle.
            return (
                "dice que la cita ya quedó apartada y NO hay ninguna guardada. Si ya dijo que sí, llama "
                "book_session ahora; si solo dio su nombre, pregúntale «¿Te aparto <servicio> el <día> a "
                "las <hora>? Son <precio>.»"
            )
        if not self.proposed and not self.booked and "?" in texto and _horas_en_texto(texto):
            # Kora (31 dic, en vivo): a las 2:36 volvió a pedir «ahorita» y, sin consultar, le
            # repitió las 2:25 que le había ofrecido a las 2:17.
            pide_ya = self._ahorita and _AHORITA.search(ultimo) and not _NO_ES_AHORITA.search(ultimo)
            nombradas = _lo_prometido(await self._ctx.store.get_offered_slots(self._conv.id), texto)
            limite = datetime.now(timezone.utc) - timedelta(seconds=YA_PASO_S)
            if pide_ya or (nombradas and all(s.start_utc < limite for s in nombradas)):
                return (
                    "le ofreces una hora sin haber consultado la agenda ahora, y la de antes ya pasó o ya "
                    "no vale. Llama propose_slots con la fecha de hoy y el servicio, y dile solo la hora "
                    "que te devuelva"
                )
        if (
            _DICE_QUE_YA_QUEDO.search(_sin_acentos(texto))
            and (_DICE_QUE_SI.search(ultimo) or _QUIERE_MOVER.search(ultimo))
            and not self._es_la_cita_que_tiene(texto)
        ):
            # Kora (28 dic, ensayo): «¿Te muevo… al miércoles?» → «Sí» → «quedó movida»,
            # sin llamar la herramienta: la agenda seguía en el martes.
            return (
                "dice que la cita ya quedó, pero en este turno NO se movió ni se reservó nada. "
                "Si el cliente dijo que sí a la hora que le ofreciste, llama "
                "reschedule_session (o book_session si no tenía cita) ahora; si no, "
                "pregúntale. Nunca digas que quedó si la herramienta no lo hizo"
            )
        if (
            not self.cancelacion
            and _PIDE_CANCELAR.search(ultimo)
            and _DICE_CANCELADA.search(_sin_acentos(texto))
        ):
            return (
                "dice que la cita quedó cancelada, pero en este turno NO se "
                "canceló nada. Si el cliente pidió cancelar, llama cancel_booking "
                "con su confirmación ahora; si no está claro, pregúntale. Nunca "
                "digas que quedó cancelada si la herramienta no lo hizo"
            )
        horas = _horas_en_texto(texto)
        a_mano = len(_LINEA_DE_PRECIO.findall(texto)) >= 3 or (
            # En vivo (1 dic): «¿qué servicio querés: corte clásico (GTQ 50) o
            # corte + barba (GTQ 80)?» — opciones a mano en vez del menú.
            "?" in texto and len(_PRECIO.findall(texto)) >= 2 and not self.proposed
        )
        if a_mano and not self.servicios_mostrados and not self._pregunto_servicio and not (
            self._sin_menu and (self._cita_activa or not self._pagina)
        ):
            # En vivo (1 dic): escribió el menú a mano en vez de mandar la lista.
            return (
                "escribiste la lista de servicios a mano. Para eso está "
                "show_services (con recurso si ya eligió barbero); si es un "
                "cliente que vuelve y no ha elegido barbero, show_barbers"
            )
        if self.lista_enviada and len(horas) >= 3:
            return (
                "le repetiste la lista de horas, que ya le llegó. Solo pregúntale "
                "en una frase a qué hora le va mejor"
            )
        # Sin consulta de un día en este turno (o solo se preguntó el día), cada
        # hora que escriba tiene que estar entre las ya ofrecidas.
        if len(horas) >= 2 and (not self.proposed or self.solo_dias):
            tz = _zona_del_negocio(self._ctx)
            ofrecidas = {
                (s.start_utc.astimezone(tz).hour, s.start_utc.astimezone(tz).minute)
                for s in await self._ctx.store.get_offered_slots(self._conv.id)
            }
            # La hora de la cita que ya tiene no es una oferta: se la está recordando.
            for opciones in _horas_en_texto(_HORA_24.sub(_a_12, _texto((self._cita_activa or {}).get("label")) or "")):
                ofrecidas |= set(opciones)
            if self._horario_en_conocimiento():
                ofrecidas |= self._horas_del_conocimiento()
            if any(not (opciones & ofrecidas) for opciones in horas):
                if self._horario_en_conocimiento():
                    return (
                        "da un horario que NO es el del negocio. Contéstale con el horario "
                        "de atención que está en su conocimiento, sin cambiarlo"
                    )
                return (
                    "le ofreces horarios que NO salieron de la agenda. Llama "
                    "propose_slots (con servicio y recurso) y dile solo lo que te "
                    "devuelva"
                )
        return None

    def pie_de_tarjeta(self) -> str:
        """La confirmación sin «Listo, tu cita quedó…»: eso ya lo dice la imagen."""
        return self.finalize_reply("").partition("\n\n")[2]

    def finalize_reply(self, text: str) -> str:
        """Booking confirmation is authoritative, not left to model wording.

        El enlace se nombra neutro: la reunión la entrega un conector (Zoom,
        Google Meet o la sala fija del negocio) y ninguno de los dos CRM dice
        cuál — `/api/bot/bookings` manda `meetingLink` a secas y
        `/api/brains/agenda/book` tampoco trae el proveedor del enlace (los
        `deliveryStates` del contrato v2 son la sincronización con calendario
        y Zoom, no de dónde es el enlace). Decir "Zoom" a quien le llegó un
        Meet es justo la clase de dato inventado que el agente no dice.
        """
        data = self.booking_confirmation
        if not data:
            # Kora: el saludo ya salió junto a la lista o a las tarjetas; otro
            # texto encima llegaría DESPUÉS y repetido.
            if self.callar_respuesta:
                return ""
            return self._en_su_trato(text) or ""
        label = data.get("label") or "el horario acordado"
        servicio = data.get("service")
        # El texto es fijo (no lo redacta el modelo), así que tiene que hablar
        # como el negocio: AGENT_TRATO=usted para quien trata de usted.
        usted = str(getattr(self._ctx.settings, "agent_trato", "") or "").strip().lower() == "usted"
        su, te_llegara, autorizaste = (
            ("su", "le llegará", "autorizó") if usted else ("tu", "te llegará", "autorizaste")
        )
        # Agenda por recurso: la etiqueta ya dice con quién ("con Luis").
        cita = f"{su} cita de {servicio}" if servicio else f"{su} cita"
        estado = "movida" if data.get("movida") else "confirmada"
        fin = "" if str(label).rstrip().endswith(".") else "."
        parts = [f"Listo, {cita} quedó {estado} para {label}{fin}"]
        if data.get("meeting_url"):
            parts.append(f"Enlace de la reunión: {data['meeting_url']}")
        elif data.get("link_pending"):
            parts.append(f"El enlace de la videollamada {te_llegara} por aquí en un momento.")
        if data.get("instructions"):
            parts.append(f"Antes de {su} cita: {data['instructions']}")
        if data.get("reminder_consent"):
            parts.append(f"También quedaron activados los recordatorios que {autorizaste}.")
        lugar = data.get("location") or {}
        if lugar.get("ubicacion") or lugar.get("maps_url"):
            lineas = [f"📍 {lugar['ubicacion']}" if lugar.get("ubicacion") else "📍 Así llegas:"]
            if lugar.get("maps_url"):
                lineas.append(str(lugar["maps_url"]))
            parts.append("\n".join(lineas))
        if self.pidio_otra_cita:
            parts.append(UNA_CITA_POR_CHAT)
        aviso = aviso_de_prueba(self._profile.instructions)
        if aviso:
            parts.append(aviso)
        return "\n\n".join(parts)

    async def _horas_primero(
        self, fecha: str | None, recurso: str | None, servicios: list[str]
    ) -> dict[str, Any]:
        """Kora: preguntó horas sin haber escogido servicio.

        El dueño (1 dic): «si pregunta la hora dale la hora y luego los
        servicios para que luego seleccione el servicio y luego el barbero».
        Las horas se consultan con el primer servicio del catálogo, solo como
        referencia: con eso no se reserva.
        """
        if not fecha:
            self.proposed = True
            self.solo_dias = True
            return {
                "ok": True,
                "pregunta_el_dia": True,
                "instrucciones": (
                    "Todavía no sabes el día: en UNA frase pregúntale «¿Para qué "
                    "día quieres ver las horas?». NO le mandes servicios ni "
                    "barberos todavía. Cuando te diga el día, llama propose_slots "
                    "con fecha=AAAA-MM-DD (sin servicio)."
                ),
            }
        catalogo: dict[str, Any] = {"service": servicios[0]}
        if recurso:
            catalogo["resource"] = recurso
        try:
            consulta = await self._ctx.crm.consultar_huecos(
                self._crm_conv_id,
                date=fecha,
                limit=MAX_OFFERED,
                per_day=OFFER_PER_DAY,
                days=OFFER_DAYS,
                **catalogo,
            )
        except AgendaUnavailable:
            return self._sin_agenda()
        except CatalogoRechazado as exc:
            return _catalogo_para_llm(exc, None, recurso)
        query = consulta.get("query") if isinstance(consulta.get("query"), dict) else None
        huecos = await self._huecos_del_dia(fecha, consulta["slots"], query, consulta)
        if not huecos.get("ok"):
            return huecos
        textos = self._textos_cliente or []
        ultimo = textos[-1] if textos else ""
        libres = huecos.get("horas_libres") or []
        if self._sin_menu and self._quiere_ya():
            return await self._en_vez_de_lista(servicios=servicios)
        if self._quiere_ya():
            # Si alcanza el tiempo depende del servicio: primero que lo escoja.
            return {
                "ok": True,
                "fecha": fecha,
                "falta_servicio": True,
                "instrucciones": (
                    "Todavía no sabes qué se va a hacer, y de eso depende si da tiempo ahorita. NO le "
                    "prometas hora: llama show_services con un saludo corto que diga que ya revisas si "
                    "hay lugar ahorita y que escoja el servicio. Cuando lo escoja, llama propose_slots."
                ),
            }
        if not _dijo_hora(textos):
            # Paso 1: solo las horas. El dueño (1 dic): primero los horarios,
            # responde la hora, y luego los servicios.
            out: dict[str, Any] = {
                "ok": True,
                "fecha": fecha,
                "horas_primero": True,
                "lista_enviada": bool(huecos.get("lista_enviada")),
                "horas_libres": libres,
                "instrucciones": (
                    (
                        "Ya le llegaron las horas libres de ese día: NO las repitas. "
                        if huecos.get("lista_enviada")
                        else "Mándale `horarios_del_dia` TAL CUAL. "
                    )
                    + "En UNA frase corta pregúntale a qué hora le queda mejor. "
                    "Si contesta con un número suelto («1», «10») es esa hora de "
                    "la lista: NO le preguntes si se refiere a ella. "
                    "Todavía NO le mandes servicios ni barberos, y NO reserves. "
                    "Cuando te diga la hora, llama show_services (sin recurso)."
                ),
            }
            if not huecos.get("lista_enviada"):
                out["horarios_del_dia"] = huecos.get("horarios_del_dia")
            return out
        # Paso 2: ya dijo la hora. Si está libre, ahora sí el menú.
        tz = _zona_del_negocio(self._ctx)
        ofrecidos = await self._ctx.store.get_offered_slots(self._conv.id)
        pedida = _hora_ya_pedida(textos, ofrecidos, tz)
        if pedida is None:
            return {
                "ok": True,
                "fecha": fecha,
                "horas_primero": True,
                "horas_libres": libres,
                "instrucciones": (
                    f"Horas libres ese día: {', '.join(libres)}. Si la que pidió "
                    "está ahí, dile que sí y llama show_services (sin recurso); si "
                    "no, díselo y pregúntale otra. NO reserves todavía."
                ),
            }
        if pedida[1] is None:
            return {
                "ok": True,
                "fecha": fecha,
                "horas_primero": True,
                "hora_libre": False,
                "horas_libres": libres,
                "instrucciones": (
                    f"«{ultimo}» NO está libre ese día. Díselo en una frase y "
                    "pregúntale otra de las horas libres (nómbrale las más "
                    "cercanas). Todavía NO le mandes servicios."
                ),
            }
        if self._sin_menu:
            self._pregunto_servicio = True
            hora = _hora12(pedida[1].start_utc.astimezone(tz))
            return {
                "ok": True,
                "fecha": fecha,
                "horas_primero": True,
                "hora_libre": True,
                "hora": hora,
                "servicios_validos": servicios,
                "instrucciones": (
                    f"Las {hora} SÍ están libres. En UNA frase corta díselo y pregúntale qué servicio "
                    "quiere, nombrando los de `servicios_validos`. NO reserves todavía y no llames "
                    "show_services. Cuando conteste, llama propose_slots con fecha y ese servicio."
                ),
            }
        menu = False
        if not self.servicios_mostrados:
            try:
                await self._ctx.crm.mostrar_servicios(self._crm_conv_id, recurso, None)
                menu = True
                self.servicios_mostrados = True
            except CrmConflict as exc:
                if exc.code in ("ai_paused", "window_closed"):
                    raise
            except CrmError as exc:
                logger.warning("tools: no pude mandar el menú tras la hora: %s", exc)
        siguiente = (
            "propose_slots con fecha, servicio = ese y recurso"
            if recurso
            else "show_barbers con servicio = ese"
        )
        return {
            "ok": True,
            "fecha": fecha,
            "horas_primero": True,
            "hora_libre": True,
            "hora": _hora12(pedida[1].start_utc.astimezone(tz)),
            "menu_enviado": menu,
            "instrucciones": (
                f"Las {_hora12(pedida[1].start_utc.astimezone(tz))} SÍ están libres "
                "(NO digas con qué barbero: eso lo escoge después)"
                + (
                    " y ya le llegó la lista de servicios. NO la repitas"
                    if menu
                    else " (la lista de servicios no salió: nómbrale los servicios)"
                )
                + ". En UNA frase corta dile que esa hora está libre y que escoja "
                "su servicio («Ver servicios»). NO reserves todavía. Cuando escoja "
                f"el servicio, llama {siguiente}."
            ),
        }

    def _pide_cancelar(self) -> dict[str, Any] | None:
        """Si lo último que escribió es cancelar, nada de tarjetas ni listas."""
        if not self._textos_cliente or not _PIDE_CANCELAR.search(_sin_acentos(self._textos_cliente[-1])):
            return None
        return {
            "ok": False,
            "error": "pidio_cancelar",
            "detalle": (
                "El cliente pidió CANCELAR: NO le mandes tarjetas ni listas. "
                "Llama cancel_booking con confirmacion = lo que escribió."
            ),
        }

    def _pregunta_horas(self) -> bool:
        """¿Va por el camino de las horas primero? (y aún no se consultó en este turno).

        Sí cuando pregunta qué horas hay, o cuando contesta con una hora a esa
        pregunta (sus 2 mensajes de antes).
        """
        if self.proposed or not self._textos_cliente:
            return False
        textos = self._textos_cliente
        if _PREGUNTA_HORAS.search(_sin_acentos(textos[-1])):
            return True
        return _dijo_hora(textos) and any(
            _PREGUNTA_HORAS.search(_sin_acentos(t or "")) for t in textos[-3:-1]
        )

    async def saludar_con_enlace(self) -> bool:
        """El que vuelve y solo saluda recibe su saludo con el botón «Agendar cita»."""
        platica = [_sin_acentos(t or "") for t in self._textos_platica or []]
        if not self._pagina or not platica or not all(_SOLO_SALUDO.match(t) for t in platica):
            return False
        nombre = (self._nombre_guardado or "").split()
        hola = f"¡Hola de nuevo, {nombre[0]}! 👋" if nombre else "¡Hola de nuevo! 👋"
        try:
            return bool(await self._mandar_enlace(hola, servicios=True))
        except CrmError:
            return False  # pausada o sin ventana: lo resuelve el camino de siempre

    async def _mandar_enlace(
        self, saludo: str | None = None, *, servicios: bool = False, forzar: bool = False
    ) -> dict[str, Any] | None:
        """Kora: el botón «Agendar cita», una vez por pedido; None = sigue por el chat.

        No va a quien ya dijo un día o una hora (se le agenda de una vez), ni a
        quien pregunta el horario de atención. Con `servicios` (el modelo iba a
        mandar la lista) se repite si vuelve a saludar, y al que pregunta por
        servicios o precios le van los precios arriba del botón.
        """
        if self._enlace_ahora:
            return self._enlace_ahora
        textos = self._textos_cliente
        if not self._pagina or self._cita_activa or self.cancelacion or not textos:
            return None
        ultimo = _sin_acentos(textos[-1] or "")
        precios = servicios and bool(_PIDE_PRECIOS.search(ultimo))
        otra_vez = precios or forzar or cita_pagina.pide_enlace(ultimo) or (
            servicios and bool(_SOLO_SALUDO.match(ultimo))
        )
        if not otra_vez:
            if self._enlace_enviado or self.servicios_mostrados or self.lista_enviada:
                return None
            platica = self._textos_platica
            flujo = [t or "" for t in (self._textos_elegidos() if platica is None else platica)]
            if self._quiere_ya() or _dia_dicho(flujo, _zona_del_negocio(self._ctx)) or any(_pidio_hora(t) or _FECHA_EN_TEXTO.search(t) for t in flujo):
                return None
            if _PIDE_MENU.search(ultimo) or self._horario_en_conocimiento():
                return None
        try:
            texto = await self._ctx.crm.mandar_enlace(
                self._crm_conv_id, cita_pagina.solo_saludo(saludo), precios=precios
            )
        except CrmError as exc:
            if isinstance(exc, CrmConflict) and exc.code in ("ai_paused", "window_closed"):
                raise
            # Sin botón no se queda sin cita: la agenda por el chat.
            logger.warning("tools: no salió el botón de la página (%s) — sigue por el chat", exc)
            self._pagina = False
            return None
        self._enlace_enviado = True
        self.textos_enviados.append(f"{texto}\n{cita_pagina.MARCA_ENLACE}")
        self.callar_respuesta = True
        self._enlace_ahora = {
            "ok": True,
            "enlace_enviado": True,
            "instrucciones": (
                "Ya le llegó tu saludo (si lo mandaste) y el botón «Agendar cita» para apartar su "
                "cita en la página. No escribas nada más y no llames otra herramienta."
            ),
        }
        return self._enlace_ahora

    async def _en_vez_de_lista(self, saludo: str | None = None, servicios: list[str] | None = None) -> dict[str, Any]:
        """Kora: lo que va donde antes salía la lista «Ver servicios».

        El botón, si no lo ha recibido y no pidió una hora; si ya va agendando
        por el chat, el modelo le pregunta el servicio en una frase.
        """
        textos = [t or "" for t in (self._textos_elegidos() if self._textos_platica is None else self._textos_platica)]
        horario = self._horario_en_conocimiento()
        con_hora = self._quiere_ya() or any(_pidio_hora(t) for t in textos)
        if not self._enlace_enviado and not con_hora and not horario:
            enlace = await self._mandar_enlace(saludo, servicios=True, forzar=True)
            if enlace:
                return enlace
        self._pregunto_servicio = True
        validos = servicios or await self._servicios_del_catalogo()
        return {
            "ok": True,
            "falta_servicio": True,
            "servicios_validos": validos,
            "instrucciones": (
                (
                    "Preguntó el horario de atención: contéstale con lo que dice el conocimiento del "
                    "negocio y no le preguntes nada más."
                    if horario
                    else "En UNA frase corta pregúntale qué servicio quiere, nombrando los de `servicios_validos`"
                    + (", y dile que con eso revisas si hay lugar ahorita (NO se lo prometas)" if self._quiere_ya() else "")
                    + ". Cuando conteste, llama propose_slots con ese servicio."
                )
                + " Aquí ya NO hay lista ni botón «Ver servicios»: no le digas que toque nada ni llames show_services otra vez."
            ),
        }

    async def _avisar_cita_activa(self) -> dict[str, Any] | None:
        """Kora: si ya tiene cita, se le dice ANTES de tarjetas y menú.

        Una vez por flujo, y no si ya dijo que la quiere mover o cancelar.
        """
        cita = self._cita_activa
        flujo = self._textos_flujo
        if not cita or self.cancelacion or self._cita_avisada or flujo is None:
            return None
        if any(
            _QUIERE_MOVER.search(_sin_acentos(t or "")) or _PIDE_CANCELAR.search(_sin_acentos(t or ""))
            for t in flujo
        ):
            return None
        propios = [t for t in flujo if not (t or "").strip().startswith("/")]
        texto = texto_cita_activa(cita, self._nombre_guardado if len(propios) <= 1 else None)
        try:
            await self._ctx.crm.send_message(self._crm_conv_id, texto)
        except CrmError as exc:
            logger.warning("tools: no pude avisar de la cita activa: %s", exc)
            return None
        self.textos_enviados.append(texto)
        self.callar_respuesta = True
        self._cita_avisada = True
        return {
            "ok": False,
            "error": "ya_tiene_cita",
            "aviso_enviado": True,
            "instrucciones": (
                "Ya le llegó el aviso de la cita que tiene y la pregunta de si la "
                "mueve o la cancela. No escribas nada más; espera su respuesta. "
                "Si quiere moverla: show_barbers/show_services como siempre y "
                "reschedule_session. Si quiere cancelarla: cancel_booking."
            ),
        }

    def _si_ya_tiene_cita(self, horas: dict[str, Any]) -> dict[str, Any]:
        """Kora (31 dic, en vivo): con cita el lunes pidió «ahorita»; le ofreció la hora, dijo
        «tu cita del lunes sigue igual» y al «sí» le contestó que no se podía. Va una por
        cliente: desde la oferta se le pregunta si la mueve."""
        cita = self._cita_activa
        if not cita or self.cancelacion or self.booked or not horas.get("ok"):
            return horas
        cual = _HORA_24.sub(_a_12, _texto(cita.get("label")) or "la que agendó")
        servicio = _texto(cita.get("service"))
        horas["ya_tiene_cita"] = cual
        horas["instrucciones"] = (
            f"{horas.get('instrucciones') or ''} OJO: el cliente YA TIENE una cita ({cual}"
            f"{', ' + servicio if servicio else ''}) y va UNA por cliente. NO le ofrezcas otra aparte ni "
            "digas que la que tiene sigue igual: en el mismo mensaje recuérdale esa cita y pregúntale si "
            "se la MUEVES a la hora que escoja («Ya tienes tu cita del … ¿Te la paso para … a las …?»). "
            "Ya tienes su nombre: no se lo pidas. Cuando diga que sí, llama reschedule_session con ese "
            "start_utc, NUNCA book_session."
            + (f" Al moverla sigue siendo de {servicio}: si pidió otro servicio, díselo." if servicio else "")
        ).strip()
        return horas

    def _textos_elegidos(self) -> list[str]:
        """Donde se busca lo que ya escogió: el flujo entero o, sin él, lo reciente."""
        if self._textos_flujo is not None:
            return self._textos_flujo[-VENTANA_FLUJO:]
        return (self._textos_cliente or [])[-(VENTANA_DICHO + 1):]

    async def _servicio_del_flujo(self) -> str | None:
        """El servicio que ya escogió en este flujo, salvo que pida ver el menú."""
        textos = self._textos_flujo
        if not textos or _PIDE_MENU.search(_sin_acentos(textos[-1] or "")):
            return None
        servicios = await self._servicios_del_catalogo()
        return _servicio_dicho(textos[-VENTANA_FLUJO:], servicios) if servicios else None

    async def _servicio_previo(self, recurso: str) -> str | None:
        """El servicio que escogió justo antes de tocar «Elegir a <recurso>».

        Solo cuenta si lo último que escribió es ese botón y el servicio está
        en los dos mensajes de antes. Los nombres válidos los da el CRM (el
        422 de la agenda sin servicio).
        """
        textos = self._textos_cliente or []
        if len(textos) < 2 or not _ELEGIR.match(textos[-1]):
            return None
        servicios = await self._servicios_del_catalogo(recurso)
        return _servicio_dicho(textos[-3:-1], servicios) if servicios else None

    async def _servicios_del_catalogo(self, recurso: str | None = None) -> list[str]:
        """Los nombres de servicio válidos (el 422 de la agenda sin servicio)."""
        extra = {"resource": recurso} if recurso else {}
        try:
            await self._ctx.crm.consultar_huecos(
                self._crm_conv_id, limit=1, per_day=1, days=1, **extra
            )
        except CatalogoRechazado as exc:
            if exc.code == "service_required":
                return list(exc.services)
        except CrmError:
            pass
        return []

    async def _ultima_propuesta(self) -> str:
        """Lo último que le escribió el agente antes de lo que acaba de contestar."""
        mensajes = await self._ctx.store.recent_messages(self._conv.id, 12)
        i = len(mensajes)
        while i and mensajes[i - 1].role == "user":
            i -= 1
        return (mensajes[i - 1].content or "") if i and mensajes[i - 1].role == "assistant" else ""

    async def _oferta_con_lo_elegido(self, start_utc: Any, de_la_cita: str | None = None) -> dict[str, Any] | None:
        """Antes de reservar: la oferta tiene que ser del servicio y barbero escogidos.

        Las horas de «horas primero» se consultan con un servicio de
        referencia; si el modelo reserva con ellas, quedaría otro servicio. Se
        vuelve a consultar ESE día con lo que escogió el cliente (sin mandarle
        nada) y, si la hora sigue libre, se reserva sobre esa oferta. None =
        seguir con la reserva; un dict = no se reserva y por qué.

        `de_la_cita`: al mover, el servicio de la cita que ya tiene.
        """
        textos = self._textos_cliente
        inicio = _parse_utc(str(start_utc or ""))
        if not textos or inicio is None:
            return None
        servicios = await self._servicios_del_catalogo()
        elegidos = self._textos_elegidos()
        propuestos = _servicios_en(await self._ultima_propuesta(), servicios)
        if len(propuestos) > 1:
            return {
                "ok": False,
                "error": "un_servicio_por_cita",
                "detalle": (
                    f"NO reservé: le propusiste {' y '.join(propuestos)}, y aquí va UNA cita de UN "
                    "servicio. Díselo en una frase y pregúntale cuál aparta; el otro lo ve con el barbero."
                ),
            }
        # Kora (27 dic, ensayo): «corte para mi hijo» → «¿Te aparto Corte de niño…?» → «sí»
        # quedaba como Corte. Manda el servicio al que dijo que sí.
        dicho = de_la_cita or (_servicio_dicho(elegidos, servicios) if servicios else None)
        servicio = _el_mas_preciso((propuestos or [None])[0], dicho)
        if not servicio:
            return None
        recurso = _barbero_elegido(elegidos)
        tz = _zona_del_negocio(self._ctx)
        fecha = inicio.astimezone(tz).date().isoformat()
        catalogo: dict[str, Any] = {"service": servicio}
        if recurso:
            catalogo["resource"] = recurso
        if self._ahorita and -YA_PASO_S <= (inicio - datetime.now(timezone.utc)).total_seconds() < 20 * 60:
            # Le ofrecí las 2:15 y dijo «sí» a las 2:18: que no se le pierda.
            catalogo["conservar"] = _iso_z(inicio)
        try:
            consulta = await self._ctx.crm.consultar_huecos(
                self._crm_conv_id,
                date=fecha,
                limit=MAX_OFFERED,
                per_day=OFFER_PER_DAY,
                days=OFFER_DAYS,
                **catalogo,
            )
        except CrmError as exc:
            logger.warning("tools: no pude rehacer la oferta antes de reservar: %s", exc)
            return None
        slots = _slots_from_payload(self._conv.id, consulta.get("slots") or [], limit=MAX_OFFERED_DIA)
        if not slots:
            return None
        await self._ctx.store.replace_offered_slots(self._conv.id, slots)
        if any(s.start_utc == inicio for s in slots):
            return None
        con = f" con {recurso}" if recurso else ""
        return {
            "ok": False,
            "error": "hora_no_libre",
            "detalle": (
                f"NO reservé: para {servicio}{con} esa hora ya no está libre ese "
                "día. Díselo en una frase y pregúntale otra de estas horas."
                if inicio > datetime.now(timezone.utc)
                else "NO hice nada: esa hora YA PASÓ. Díselo en una frase y ofrécele la primera de estas horas."
            ),
            "horas_libres": [x.label.rsplit(",", 1)[-1].strip() for x in slots],
            "slots": _slots_for_llm(slots),
        }

    def _en_su_trato(self, texto: str | None) -> str | None:
        de_tu = str(getattr(self._ctx.settings, "agent_trato", "") or "tu").strip().lower() == "tu"
        return hablar_de_tu(texto) if texto and de_tu else texto

    async def _show_barbers(self, args: dict[str, Any]) -> dict[str, Any]:
        if self.barberos_mostrados:
            return {
                "ok": False,
                "error": "ya_mostrados",
                "detalle": "las tarjetas ya salieron en este turno; no las vuelvas a mandar",
            }
        # El servicio solo filtra cuando el cliente YA lo escogió de la lista;
        # si el modelo lo supone, escondería a quien el cliente quería.
        servicio = _texto(args.get("servicio")) if self._servicio_escogido(args.get("servicio")) else None
        saludo = self._en_su_trato(_texto(args.get("saludo")))
        # Kora (5 dic): tras cancelar, «Quiero una para el lunes» → «¡Hola de
        # nuevo, Eldin!» a media conversación.
        if saludo and self._textos_cliente is not None and len(
            [t for t in self._textos_cliente if not (t or "").strip().startswith("/")]
        ) > 1:
            saludo = None
        cancelar = self._pide_cancelar()
        if cancelar:
            return cancelar
        aviso = await self._avisar_cita_activa()
        if aviso:
            return aviso
        enlace = await self._mandar_enlace(saludo, servicios=True)
        if enlace:
            return enlace
        if not servicio and self._pregunta_horas():
            return await self._propose_slots({})
        try:
            result = await self._ctx.crm.mostrar_barberos(self._crm_conv_id, servicio, saludo)
        except CrmConflict as exc:
            if exc.code in ("ai_paused", "window_closed"):
                raise
            if exc.code == "ya_eligio":
                # Kora: escogió el servicio de la lista de UN barbero; las
                # tarjetas otra vez serían un retroceso. Se consulta su agenda.
                recurso = _texto(exc.payload.get("recurso"))
                elegido = _texto(exc.payload.get("servicio"))
                if recurso and elegido:
                    huecos = await self._propose_slots({"servicio": elegido, "recurso": recurso})
                    if huecos.get("ok"):
                        huecos["al_pedir_el_si"] = _pregunta_del_si(huecos)
                    huecos["nota"] = (
                        f"ya había elegido a {recurso} y «{elegido}»: NO le mandes "
                        "tarjetas ni le preguntes con quién. Dile lo libre."
                    )
                    return huecos
            if exc.code == "un_solo_barbero":
                # Kora: un solo barbero (la barbería del tío): no hay a quién
                # escoger. Con servicio, a su agenda; sin él, el menú.
                if not servicio:
                    if saludo and "barber" in _sin_acentos(saludo):
                        saludo = None
                    return await self._show_services({"saludo": saludo} if saludo else {})
                huecos = await self._propose_slots({"servicio": servicio})
                if huecos.get("ok"):
                    huecos["al_pedir_el_si"] = _pregunta_del_si(huecos)
                huecos["nota"] = (
                    "Hay un solo barbero: NO le preguntes con quién ni le hables "
                    "de barberos."
                )
                return huecos
            return {
                "ok": False,
                "error": "sin_tarjetas",
                "detalle": (
                    "no se pudieron mostrar las tarjetas; pregúntale con quién "
                    "prefiere nombrando a los barberos del catálogo, o si le da igual"
                ),
            }
        self.barberos_mostrados = True
        if saludo:
            self.textos_enviados.append(saludo)
            self.callar_respuesta = True
        return {
            "ok": True,
            "mostrados": result.get("barberos") or [],
            "saludo_enviado": bool(saludo),
            "instrucciones": (
                "Ya le llegaron las tarjetas con la foto de cada barbero. En UN "
                "mensaje corto pídele que toque «Elegir» en el que quiera o que te "
                "diga si le da igual. No repitas la lista de barberos. Cuando "
                "elija («Elegir a X»), llama show_services con recurso = X."
            ),
        }

    async def _show_services(self, args: dict[str, Any]) -> dict[str, Any]:
        recurso = _texto(args.get("recurso"))
        saludo = self._en_su_trato(_texto(args.get("saludo")))
        # Kora: la bienvenida va solo en el PRIMER mensaje. En vivo (1 dic), a
        # media conversación el cliente escribió «Corte» y le llegó otra vez
        # «¡Hola! Soy Kora…» con el menú.
        if saludo and self._textos_cliente is not None and len(self._textos_cliente) > 1:
            saludo = None
        cancelar = self._pide_cancelar()
        if cancelar:
            return cancelar
        aviso = await self._avisar_cita_activa()
        if aviso:
            return aviso
        enlace = await self._mandar_enlace(saludo, servicios=True)
        if enlace:
            return enlace
        if not recurso and not self.servicios_mostrados and self._pregunta_horas():
            return await self._propose_slots({})
        # Kora (5 dic, en vivo): ya había escogido «Corte + barba», dijo la
        # hora y le llegó el menú otra vez.
        if not self.servicios_mostrados:
            ya = await self._servicio_del_flujo()
            if ya:
                huecos = await self._propose_slots({"servicio": ya, **({"recurso": recurso} if recurso else {})})
                if huecos.get("error") not in _ERRORES_DE_CATALOGO:
                    if huecos.get("ok"):
                        huecos["al_pedir_el_si"] = _pregunta_del_si(huecos)
                    huecos["nota"] = (
                        f"ya había escogido «{ya}»: NO le mandes la lista de "
                        "servicios ni le preguntes el servicio otra vez."
                    )
                    return huecos
        if self.servicios_mostrados:
            return {
                "ok": False,
                "error": "ya_mostrados",
                "detalle": "la lista ya salió en este turno; no la vuelvas a mandar",
            }
        if recurso:
            # Kora: si escogió el servicio ANTES de tocar «Elegir a X», la
            # lista de X sería preguntarle dos veces: se pasa a la agenda.
            previo = await self._servicio_previo(recurso)
            if previo:
                huecos = await self._propose_slots({"servicio": previo, "recurso": recurso})
                if huecos.get("error") not in _ERRORES_DE_CATALOGO:
                    if huecos.get("ok"):
                        huecos["al_pedir_el_si"] = _pregunta_del_si(huecos)
                    huecos["nota"] = (
                        f"ya había escogido «{previo}» y ahora a {recurso}: NO le "
                        "mandes la lista de servicios ni le preguntes el servicio."
                    )
                    return huecos
        if self._sin_menu:
            return await self._en_vez_de_lista(saludo)
        try:
            result = await self._ctx.crm.mostrar_servicios(self._crm_conv_id, recurso, saludo)
        except CrmConflict as exc:
            if exc.code in ("ai_paused", "window_closed"):
                raise
            if exc.code == "ya_escogio":
                escogido = _texto(exc.payload.get("servicio")) or "ese servicio"
                return {
                    "ok": False,
                    "error": "ya_escogio",
                    "servicio": escogido,
                    "detalle": (
                        f"el cliente ya escogió «{escogido}»: NO le mandes el menú "
                        f"otra vez. Llama show_barbers con servicio = «{escogido}»."
                    ),
                }
            validos = exc.payload.get("recursos_validos")
            out: dict[str, Any] = {
                "ok": False,
                "error": "sin_lista",
                "detalle": (
                    "no se pudo mandar la lista; pregúntale qué servicio quiere "
                    "nombrando los del catálogo con su precio"
                ),
            }
            if validos:
                out["recursos_validos"] = validos
            return out
        self.servicios_mostrados = True
        if saludo:
            self.textos_enviados.append(saludo)
            self.callar_respuesta = True
        if not recurso:
            return {
                "ok": True,
                "menu": True,
                "servicios": result.get("servicios") or [],
                "saludo_enviado": bool(saludo),
                "instrucciones": (
                    "Ya le llegó el menú de servicios con sus precios. Si mandaste "
                    "saludo, no escribas nada más. Si no, en UNA frase corta pídele "
                    "que toque «Ver servicios». Cuando elija un servicio, llama "
                    "show_barbers con servicio = ese."
                ),
            }
        return {
            "ok": True,
            "barbero": result.get("barbero") or recurso,
            "servicios": result.get("servicios") or [],
            "saludo_enviado": bool(saludo),
            "instrucciones": (
                "Ya le llegó la lista de servicios con precios y lo que incluye. "
                "En UNA frase corta pídele que toque «Ver servicios» y elija uno. "
                "No repitas la lista ni los precios. Cuando elija, propose_slots "
                "con servicio = ese y recurso = este barbero."
            ),
        }

    async def _cancel_booking(self, args: dict[str, Any]) -> dict[str, Any]:
        confirmacion = " ".join(str(args.get("confirmacion") or "").split())
        if not confirmacion:
            return {
                "ok": False,
                "error": "falta_confirmacion",
                "detalle": "solo se cancela cuando el cliente lo pide; manda en confirmacion lo que escribió",
            }
        try:
            result = await self._ctx.crm.cancelar_cita(self._crm_conv_id, confirmacion)
        except AgendaUnavailable:
            return self._sin_agenda()
        except CrmConflict as exc:
            if exc.code == "no_booking":
                return {
                    "ok": False,
                    "error": "sin_cita",
                    "detalle": "el cliente no tiene ninguna cita por delante; díselo y ofrécele agendar",
                }
            raise
        minutos = result.get("minutosAntes")
        # «a las 1:00 pm» → «a la 1:00 pm» (la etiqueta viene así del CRM).
        etiqueta = re.sub(r"\ba las 1:", "a la 1:", _texto(result.get("label")) or "")
        self.cancelacion = etiqueta or "su cita"
        out: dict[str, Any] = {
            "ok": True,
            "cancelada": self.cancelacion,
            "minutos_antes": minutos,
            "instrucciones": (
                "dile por su nombre (el que él te dio; si no lo sabes, sin "
                "nombre) que su cita quedó cancelada, con el día y la hora tal "
                "cual dice «cancelada». Si las reglas del negocio piden avisar "
                "con cierta anticipación y minutos_antes es menor que eso, "
                "recuérdale con amabilidad, en UNA frase y sin regañar, que la "
                "próxima vez avise con esa anticipación. Cierra preguntándole si "
                "quiere agendar para otro día o en qué más le puedes ayudar."
            ),
        }
        return out

    async def _reschedule_session(self, args: dict[str, Any]) -> dict[str, Any]:
        # Kora (27 dic, ensayo): las horas se consultan con el primer servicio del
        # catálogo, y al mover una de Corte + barba quedaba como Corte (35 min, Q35).
        actual = _texto((self._cita_activa or {}).get("service"))
        if actual:
            rehecha = await self._oferta_con_lo_elegido(args.get("start_utc"), actual)
            if rehecha is not None:
                return rehecha
        falta = await self._falta_el_si(
            args.get("start_utc"), f"¿Te muevo tu cita{' de ' + actual if actual else ''} al"
        )
        if falta is not None:
            return falta
        chosen, error = await self._resolve_offered(args, "reschedule_session")
        if error is not None or chosen is None:
            return error or {"ok": False, "error": "slot_no_ofrecido"}
        try:
            if getattr(self._ctx.crm, "supports_agenda_v2", False):
                if not args.get("selection_token"):
                    return {"ok": False, "error": "selection_required", "detalle": "consulta list_bookings y pide elegir la cita antes de mover"}
                result = await self._ctx.crm.reschedule_booking(self._crm_conv_id, _iso_z(chosen.start_utc), selection_token=str(args["selection_token"]))
            else:
                result = await self._ctx.crm.reschedule_booking(self._crm_conv_id, _iso_z(chosen.start_utc))
        except SlotTaken as exc:
            fresh = _slots_from_payload(self._conv.id, exc.slots)
            await self._ctx.store.replace_offered_slots(self._conv.id, fresh)
            return {
                "ok": False,
                "error": "slot_taken",
                "detalle": "ese horario se acaba de ocupar; discúlpate breve y ofrece estas alternativas",
                "slots": _slots_for_llm(fresh),
            }
        except SlotNotOffered as exc:
            return await self._resync_offer(exc, "reschedule_session")
        except AgendaUnavailable:
            return self._sin_agenda()
        except CrmConflict as exc:
            if exc.code == "no_booking":
                return {
                    "ok": False,
                    "error": "sin_cita",
                    "detalle": "el lead no tiene cita por delante; usa book_session",
                }
            raise
        await self._ctx.store.clear_offered_slots(self._conv.id)
        self.booked = True
        nombre = _nombre_cliente(args)
        if nombre and self._nombre_valido(nombre):
            self.nombre_reservado = nombre
            try:
                await self._ctx.crm.put_ficha(self._crm_conv_id, {"nombre": nombre})
            except CrmError as exc:  # best-effort: la cita ya se movió
                logger.warning("tools: no pude guardar el nombre tras mover: %s", exc)
        meeting_url, link_pending = _meeting(result)
        presencial = result.get("presencial") is True
        if presencial:
            meeting_url, link_pending = None, False
        out: dict[str, Any] = {
            "ok": True,
            "label": chosen.label or result.get("label"),
            "meeting_url": meeting_url,
            "enlace_pendiente": link_pending,
            "instrucciones": _instrucciones_de_cita(
                movida=True,
                meeting_url=meeting_url,
                link_pending=link_pending,
                presencial=presencial,
                indicaciones=_texto(result.get("instructions")),
            ),
        }
        if _texto(result.get("service")):
            out["servicio"] = _texto(result.get("service"))
        # "con Luis" solo cuando el cliente elige (el CRM manda resourceLabel):
        # la cabina que asigna el sistema no se le menciona.
        if _texto(result.get("resource")) and _texto(result.get("resourceLabel")):
            out["con"] = _texto(result.get("resource"))
        if presencial:
            out["presencial"] = True
        # Kora: la confirmación de la cita movida también es fija (con la
        # sucursal y el link de Maps), no la redacta el modelo.
        self.booking_confirmation = {
            "label": chosen.label or result.get("label"),
            "meeting_url": meeting_url,
            "link_pending": link_pending,
            "reminder_consent": False,
            "service": _texto(result.get("service")),
            "instructions": _texto(result.get("instructions")),
            "location": _ubicacion(result),
            "movida": True,
        }
        return out

    async def _route_out(self) -> dict[str, Any]:
        # "dio_diy" es el valor del enum `resultado` en el gateway del CRM
        # (006); el nombre de la herramienta es genérico, el cable no cambia.
        await self._ctx.crm.put_ficha(
            self._crm_conv_id, {"calificado": False, "resultado": "dio_diy"}
        )
        self.routed_out = True
        out: dict[str, Any] = {"ok": True}
        if self._profile.resources:
            out["recursos"] = self._profile.resources
            out["instrucciones"] = "comparte estos recursos al despedirte, puerta abierta"
        return out

    def _handoff(self, args: dict[str, Any]) -> dict[str, Any]:
        # El dueño (27 nov): cancelar se hace en ese momento, sin pasarlo a una persona.
        cancelar = None if self.cancelacion else self._pide_cancelar()
        if cancelar and not _QUIERE_PERSONA.search(_sin_acentos((self._textos_cliente or [""])[-1])):
            return cancelar
        if pregunta_tecnica((self._textos_cliente or [""])[-1]):
            return {
                "ok": False,
                "error": "no_hace_falta",
                "detalle": (
                    "No pases la conversación por esto ni digas que alguien le va a escribir. Dile en "
                    "una frase que eres el asistente de la barbería, que no das detalles técnicos, y "
                    "pregúntale si le ayudas con una cita."
                ),
            }
        self.handoff_reason = str(args.get("reason") or "lead_request")
        return {
            "ok": True,
            "nota": (
                "el pase a humano se ejecutará después de tu mensaje de despedida"
            ),
        }
