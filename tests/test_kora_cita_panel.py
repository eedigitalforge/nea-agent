"""Kora — cita cancelada o movida DESDE EL PANEL (pedido del mentor, 5 dic).

En vivo: el equipo canceló la cita del lunes 7 desde el panel y, cuando el
cliente contestó «Radio», el agente le dijo «¡te esperamos el lunes a las
8:00 a. m. con Carlos!». El CRM ya lo sabía; el historial no.
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import httpx

from app import cita_vieja
from app.llm import LlmReply
from app.state import InboundMessage
from app.turn import run_turn
from tests.conftest import IDENTITY, crm_context, make_ctx, mock_crm_basics

CONFIRMADA = (
    "Listo, tu cita de Corte + barba quedó confirmada para lunes, 7 de diciembre, "
    "8:00 a. m. con Carlos.\n\nAntes de tu cita: Llegá 5 minutos antes."
)
VIEJA = {"label": "lunes, 7 de diciembre, 08:00", "service": "Corte + barba", "resource": "Carlos"}
PASADA = {"label": "lunes, 30 de noviembre, 09:00", "endUtc": "2026-11-30T15:45:00.000Z"}


def _m(role, content):
    return SimpleNamespace(role=role, content=content)


HISTORIAL = [_m("user", "Si por favor, Eldin Arita"), _m("assistant", CONFIRMADA)]


def _booking(next=None, unresolved=None, lastClosed=None):
    return {"timezone": "America/Guatemala", "next": next, "unresolved": unresolved, "lastClosed": lastClosed}


# --- detección ------------------------------------------------------------


def test_lee_la_cita_en_12_y_en_24_horas():
    a = cita_vieja.leer_cita(CONFIRMADA)
    b = cita_vieja.leer_cita(VIEJA["label"])
    assert a.clave == b.clave == (7, "diciembre", 8 * 60)
    assert a.texto == "lunes, 7 de diciembre, 8:00 a. m."
    assert cita_vieja.leer_cita("sábado 5 de diciembre a las 2:30 p. m.").minutos == 14 * 60 + 30


def test_sigue_vigente_no_hay_desfase():
    assert cita_vieja.desfase(HISTORIAL, _booking(next={**VIEJA, "status": "agendada"})) is None


def test_cancelada_desde_el_panel():
    d = cita_vieja.desfase(
        HISTORIAL,
        _booking(unresolved=PASADA, lastClosed={**VIEJA, "status": "cancelada", "cancelledBy": "equipo"}),
    )
    assert d is not None and d.que_paso == "cancelada"
    assert "YA NO está vigente" in d.nota and "CANCELÓ" in d.nota
    assert "No le avises de esto por tu cuenta" in d.nota


def test_movida_desde_el_panel():
    d = cita_vieja.desfase(
        HISTORIAL, _booking(next={**VIEJA, "label": "lunes, 7 de diciembre, 10:00", "status": "agendada"})
    )
    assert d is not None and d.que_paso == "movida"
    assert "lunes, 7 de diciembre, 10:00 a. m. con Carlos" in d.nota


def test_cancelada_por_whatsapp_no_es_desfase():
    historial = HISTORIAL + [_m("user", "cancelala"), _m("assistant", "Listo, tu cita de Corte + barba quedó cancelada.")]
    assert cita_vieja.desfase(historial, _booking(lastClosed={**VIEJA, "status": "cancelada", "cancelledBy": "agente"})) is None


def test_movida_por_whatsapp_es_la_nueva():
    historial = HISTORIAL + [
        _m("assistant", "Listo, tu cita quedó movida para martes, 8 de diciembre, 9:00 a. m. con Carlos."),
    ]
    nueva = {**VIEJA, "label": "martes, 8 de diciembre, 09:00", "status": "agendada"}
    assert cita_vieja.desfase(historial, _booking(next=nueva)) is None


def test_ya_paso_lo_cubre_el_contexto():
    assert cita_vieja.desfase(HISTORIAL, _booking(unresolved={**VIEJA, "status": "agendada"})) is None


def test_sin_bloque_de_agenda_no_se_afirma_nada():
    assert cita_vieja.desfase(HISTORIAL, None) is None


def test_respuestas_que_la_dan_por_vigente():
    d = cita_vieja.desfase(HISTORIAL, _booking(lastClosed={**VIEJA, "status": "cancelada"}))
    assert cita_vieja.habla_de_la_vieja("¡Te esperamos el lunes a las 8:00 a. m. con Carlos! 💈", d)
    assert cita_vieja.habla_de_la_vieja("Tu cita es el 7 de diciembre", d)
    assert cita_vieja.habla_de_la_vieja("¡Gracias por contarnos! 🙌", d) is None
    assert cita_vieja.habla_de_la_vieja("Tu cita del lunes 7 a las 8:00 a. m. se canceló. ¿Agendamos otra?", d) is None
    assert cita_vieja.habla_de_la_vieja("No tenés ninguna cita por delante. ¿Querés agendar?", d) is None


def test_movida_la_hora_nueva_si_se_puede_decir():
    d = cita_vieja.desfase(
        HISTORIAL, _booking(next={**VIEJA, "label": "lunes, 7 de diciembre, 10:00", "status": "agendada"})
    )
    assert cita_vieja.habla_de_la_vieja("Tu cita es el lunes 7 de diciembre a las 10:00 a. m. con Carlos", d) is None
    assert cita_vieja.habla_de_la_vieja("Te esperamos el lunes a las 8:00 a. m.", d)


# --- turno completo -------------------------------------------------------


async def _turno(respx_mock, booking, replies, texto="¿a qué hora es mi cita?"):
    ctx = make_ctx()
    rutas = mock_crm_basics(respx_mock)
    contexto = crm_context()
    contexto["booking"] = booking
    rutas["context"].mock(return_value=httpx.Response(200, json=contexto))
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    await ctx.store.add_message(conv.id, "user", "Si por favor, Eldin Arita")
    await ctx.store.add_message(conv.id, "assistant", CONFIRMADA)
    ctx.llm.replies = list(replies)
    await run_turn(ctx, IDENTITY, [InboundMessage(wa_message_id="p-1", identity=IDENTITY, type="text", text=texto)])
    enviados = [json.loads(c.request.content)["text"] for c in rutas["messages"].calls]
    await ctx.crm.aclose()
    return ctx, enviados


async def test_cancelada_en_el_panel_no_se_le_confirma(respx_mock):
    ctx, enviados = await _turno(
        respx_mock,
        _booking(unresolved=PASADA, lastClosed={**VIEJA, "status": "cancelada", "cancelledBy": "equipo"}),
        [
            LlmReply(content="¡Te esperamos el lunes a las 8:00 a. m. con Carlos! 💈"),
            LlmReply(content="Esa cita se canceló: ya no la tenés en la agenda. ¿Querés agendar otra?"),
        ],
    )
    primera = ctx.llm.calls[0]["messages"]
    assert any(m["role"] == "system" and "ESTADO REAL DE LA CITA" in str(m["content"]) for m in primera)
    assert any(m["role"] == "assistant" and "ya NO está vigente" in str(m["content"]) for m in primera)
    assert "te esperamos" not in " ".join(enviados).lower()
    assert any("se canceló" in t for t in enviados)
    # Lo guardado sigue siendo lo que el cliente vio (la nota es solo para el modelo).
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    guardados = [m.content for m in await ctx.store.recent_messages(conv.id, 10)]
    assert CONFIRMADA in guardados


async def test_movida_en_el_panel_dice_la_hora_nueva(respx_mock):
    _, enviados = await _turno(
        respx_mock,
        _booking(next={**VIEJA, "label": "lunes, 7 de diciembre, 10:00", "status": "agendada"}),
        [LlmReply(content="Tu cita es el lunes 7 de diciembre a las 10:00 a. m. con Carlos 💈")],
    )
    assert enviados == ["Tu cita es el lunes 7 de diciembre a las 10:00 a. m. con Carlos 💈"]


async def test_sin_cambios_en_el_panel_no_hay_nota(respx_mock):
    ctx, enviados = await _turno(
        respx_mock,
        _booking(next={**VIEJA, "status": "agendada"}),
        [LlmReply(content="Tu cita es el lunes 7 de diciembre a las 8:00 a. m. con Carlos 💈")],
    )
    assert not any("ESTADO REAL DE LA CITA" in str(m["content"]) for m in ctx.llm.calls[0]["messages"])
    assert enviados == ["Tu cita es el lunes 7 de diciembre a las 8:00 a. m. con Carlos 💈"]
