"""Kora: la cita del historial contra la cita REAL del CRM.

En vivo (demo, 5 dic 2026) el equipo canceló una cita desde el panel. El CRM
ya lo decía en CONTEXTO ACTUAL, pero en el historial seguía «quedó confirmada
para lunes 7, 8:00 a. m.» y el modelo le contestó al cliente «¡te esperamos el
lunes a las 8:00 a. m.!». Pasa igual cuando un barbero se enferma y el dueño
cancela o mueve citas desde el panel.

Aquí, de forma determinista:
- se busca la última cita que el agente confirmó o movió en el historial;
- se compara con el bloque `booking` del contexto del CRM;
- si ya no es la vigente (cancelada o movida desde el panel), el turno lleva
  una nota que manda sobre el historial, y la respuesta que la siga dando por
  vigente se rechaza y se pide otra.

Kora NO le avisa por su cuenta al cliente: eso lo decide el dueño. Solo deja
de hablar de una cita que ya no existe, y si el cliente pregunta, dice la
verdad.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Any

_MESES = (
    "enero", "febrero", "marzo", "abril", "mayo", "junio", "julio",
    "agosto", "septiembre", "setiembre", "octubre", "noviembre", "diciembre",
)
_DIAS = ("lunes", "martes", "miercoles", "jueves", "viernes", "sabado", "domingo")

_FECHA = re.compile(r"(\d{1,2}) de (" + "|".join(_MESES) + r")")
_HORA = re.compile(r"(?<![\d:])(\d{1,2}):(\d{2})(?:\s*([ap])\.?\s*m\b\.?)?")
_DIA_SEMANA = re.compile(r"\b(" + "|".join(_DIAS) + r")\b")
_CONFIRMA = re.compile(r"quedo (confirmada|movida|agendada)")
_CANCELADA_EN_CHAT = "quedo cancelada"
# Una respuesta que habla de la cita vieja PARA decir que ya no está, vale.
_ACLARA = re.compile(r"cancel|ya no|movi|cambi|reprogram|no (la )?veo|no aparece|no tenes|no tienes")


def _norm(texto: str) -> str:
    sin = unicodedata.normalize("NFKD", texto or "")
    return "".join(c for c in sin if not unicodedata.combining(c)).lower()


def _minutos(m: re.Match[str]) -> int:
    hora, minuto, ap = int(m.group(1)), int(m.group(2)), m.group(3)
    if ap == "p" and hora < 12:
        hora += 12
    if ap == "a" and hora == 12:
        hora = 0
    return hora * 60 + minuto


@dataclass(frozen=True)
class Cita:
    """Una cita leída de un texto: día del mes, mes, minutos del día."""

    dia: int
    mes: str
    minutos: int | None
    semana: str | None  # «lunes», sin acento
    texto: str  # cómo decirla: «lunes, 7 de diciembre, 8:00 a. m.»

    @property
    def clave(self) -> tuple[int, str, int | None]:
        return (self.dia, self.mes, self.minutos)


def leer_cita(texto: str) -> Cita | None:
    """La primera fecha (y la hora que la sigue) de un texto."""
    n = _norm(texto)
    fecha = _FECHA.search(n)
    if not fecha:
        return None
    hora = _HORA.search(n, fecha.end())
    antes = n[max(0, fecha.start() - 14): fecha.start()]
    semana = _DIA_SEMANA.findall(antes)
    minutos = _minutos(hora) if hora else None
    dicho = f"{fecha.group(1)} de {fecha.group(2)}"
    if semana:
        dicho = f"{semana[-1]}, {dicho}"
    if minutos is not None:
        h, mi = divmod(minutos, 60)
        dicho += f", {h % 12 or 12}:{mi:02d} {'a. m.' if h < 12 else 'p. m.'}"
    return Cita(
        dia=int(fecha.group(1)),
        mes=fecha.group(2),
        minutos=minutos,
        semana=semana[-1] if semana else None,
        texto=dicho,
    )


def cita_del_historial(mensajes: list[Any]) -> Cita | None:
    """La última cita que el agente dio por confirmada (o movida) en el chat.

    None si después se canceló por el chat: ese flujo ya lo sabe.
    """
    for m in reversed(mensajes):
        if getattr(m, "role", None) != "assistant":
            continue
        n = _norm(getattr(m, "content", "") or "")
        if _CANCELADA_EN_CHAT in n:
            return None
        if _CONFIRMA.search(n):
            return leer_cita(getattr(m, "content", "") or "")
    return None


@dataclass(frozen=True)
class Desfase:
    """La cita del historial ya no es la del CRM."""

    vieja: Cita
    que_paso: str  # "cancelada" | "movida" | "fuera"
    nueva: Cita | None  # si la movieron, a dónde
    nota: str  # para el modelo


def _misma(a: Cita | None, b: Cita | None) -> bool:
    if a is None or b is None:
        return False
    if (a.dia, a.mes) != (b.dia, b.mes):
        return False
    return a.minutos is None or b.minutos is None or a.minutos == b.minutos


def desfase(mensajes: list[Any], booking: Any) -> Desfase | None:
    """¿La cita que el historial da por vigente sigue así en el CRM?

    Sin bloque `booking` no se afirma nada (CRM viejo o agenda apagada).
    """
    if not isinstance(booking, dict):
        return None
    vieja = cita_del_historial(mensajes)
    if vieja is None:
        return None
    nxt = booking.get("next") if isinstance(booking.get("next"), dict) else None
    pasada = booking.get("unresolved") if isinstance(booking.get("unresolved"), dict) else None
    cerrada = booking.get("lastClosed") if isinstance(booking.get("lastClosed"), dict) else None
    real = leer_cita(str(nxt.get("label") or "")) if nxt else None
    if nxt and (real is None or _misma(vieja, real)):
        return None  # sigue igual (o no se puede comparar: no se afirma nada)
    if pasada and _misma(vieja, leer_cita(str(pasada.get("label") or ""))):
        return None  # ya empezó o pasó: eso lo cubre CONTEXTO ACTUAL
    if cerrada and _misma(vieja, leer_cita(str(cerrada.get("label") or ""))):
        if cerrada.get("status") != "cancelada":
            return None  # realizada / no asistió: no es un cambio del panel
        que_paso = "cancelada"
    elif nxt:
        que_paso = "movida"
    else:
        que_paso = "fuera"

    if que_paso == "movida" and real is not None:
        estado = (
            f"El equipo del negocio la MOVIÓ desde su agenda: su cita vigente es "
            f"{real.texto}{_quien(nxt)}."
        )
        si_pregunta = f"dile que su cita quedó para {real.texto}{_quien(nxt)}"
    elif que_paso == "cancelada":
        estado = (
            "El equipo del negocio la CANCELÓ desde su agenda: hoy no tiene "
            "ninguna cita por delante."
        )
        si_pregunta = "dile que esa cita se canceló y ofrécele agendar otra"
    else:
        estado = "Ya no está en la agenda: hoy no tiene ninguna cita por delante."
        si_pregunta = "dile que no la ves en la agenda y ofrécele agendar otra"
    nota = (
        f"ESTADO REAL DE LA CITA (del CRM; manda sobre el historial): la cita del "
        f"{vieja.texto} que aparece confirmada en la conversación YA NO está "
        f"vigente. {estado} NO la menciones como si siguiera en pie (nada de "
        "«te esperamos…» ni «nos vemos el…»). No le avises de esto por tu cuenta "
        f"si no pregunta: contesta lo que escribió. Si pregunta por su cita, {si_pregunta}, "
        "sin inventar el motivo."
    )
    return Desfase(vieja=vieja, que_paso=que_paso, nueva=real if que_paso == "movida" else None, nota=nota)


def _quien(cita: dict[str, Any] | None) -> str:
    recurso = str((cita or {}).get("resource") or "").strip()
    return f" con {recurso}" if recurso else ""


def anotar_historial(messages: list[dict[str, Any]], d: Desfase) -> None:
    """Marca, en lo que ve el modelo (no en la base), la confirmación vieja."""
    for m in reversed(messages):
        if m.get("role") != "assistant" or not isinstance(m.get("content"), str):
            continue
        if _CONFIRMA.search(_norm(m["content"])):
            m["content"] += (
                "\n\n[Nota del sistema, el cliente no la ve: esta cita ya NO está "
                "vigente — " + ("la movió" if d.que_paso == "movida" else "la canceló")
                + " el equipo del negocio desde su agenda.]"
            )
            return


def habla_de_la_vieja(texto: str, d: Desfase | None) -> str | None:
    """Motivo para pedir otra respuesta si da por vigente la cita vieja."""
    if d is None or not texto:
        return None
    n = _norm(texto)
    if _ACLARA.search(n):
        return None
    v = d.vieja
    fecha = f"{v.dia} de {v.mes}" in n
    horas = {_minutos(m) for m in _HORA.finditer(n)}
    misma_hora = v.minutos is not None and v.minutos in horas
    if d.nueva is not None and d.nueva.minutos is not None and d.nueva.minutos in horas:
        return None  # está diciendo la hora nueva
    dia = bool(v.semana) and re.search(rf"\b{v.semana}\b", n) is not None
    if fecha or (misma_hora and (dia or re.search(rf"\b{v.dia}\b", n))):
        return (
            f"habla de la cita del {v.texto} como si siguiera en pie, pero ya no "
            "está vigente (el equipo del negocio la "
            + ("movió" if d.que_paso == "movida" else "canceló")
            + "). Contesta sin darla por vigente; sigue ESTADO REAL DE LA CITA"
        )
    return None
