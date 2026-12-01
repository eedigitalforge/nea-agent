"""Kora: lo que se le dice al cliente tiene que haber pasado de verdad.

En vivo (29 nov 2026): tras «Elegir a José», Kora escribió una lista de
horarios sin consultar la agenda; al «sí» la reserva rebotó, y al final dijo
«Confirmado ✅» sin reservar nada. Y tras escoger un servicio de la lista de
Andrés, volvió a mandar las tarjetas de todos los barberos.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import httpx
import pytest

from app.state import OfferedSlot
from app.tools import ToolRuntime, _horas_en_texto
from tests.conftest import CRM_CONV_ID, CRM_URL, IDENTITY, make_ctx

AVAILABILITY = f"{CRM_URL}/api/bot/availability"
BARBEROS = f"{CRM_URL}/api/bot/barberos"
CDMX = ZoneInfo("America/Mexico_City")


@pytest.fixture
async def rt_ctx():
    ctx = make_ctx()
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    rt = ToolRuntime(ctx, conv, CRM_CONV_ID)
    yield rt, ctx, conv
    await ctx.crm.aclose()


def _local(dia: str, hhmm: str) -> datetime:
    return datetime.fromisoformat(f"{dia}T{hhmm}:00").replace(tzinfo=CDMX).astimezone(timezone.utc)


def test_lee_las_horas_del_texto():
    assert _horas_en_texto("a las 3:00 p. m. o 9:30 a. m.") == [{(15, 0)}, {(9, 30)}]
    assert _horas_en_texto("las 15:00") == [{(15, 0)}]
    assert _horas_en_texto("a las 2:00") == [{(2, 0), (14, 0)}]


async def test_confirmar_sin_reservar_no_sale(rt_ctx):
    rt, _, _ = rt_ctx
    texto = "¡Listo, Eldin! Confirmado ✅ Arreglo de barba con José, miércoles 2 de diciembre, 2:00 p. m."
    motivo = await rt.sin_respaldo(texto)
    assert motivo and "NO se reservó nada" in motivo


async def test_preguntar_el_si_o_recordar_una_cita_si_sale(rt_ctx):
    rt, _, _ = rt_ctx
    assert await rt.sin_respaldo("¿Te aparto Corte + barba con Andrés el lunes 30 a las 10:00 a. m.? Son GTQ 80.") is None
    assert await rt.sin_respaldo(
        "Ya tenés una cita apartada: mañana lunes 30, 10:00 a. m. ¿Querés dejarla así o moverla?"
    ) is None
    assert await rt.sin_respaldo("Listo, tu cita del lunes 30 a las 10:00 a. m. quedó cancelada.") is None


async def test_con_reserva_hecha_si_sale(rt_ctx):
    rt, _, _ = rt_ctx
    rt.booking_confirmation = {"label": "lunes 30, 10:00 a. m."}
    assert await rt.sin_respaldo("Confirmado ✅ lunes 30 a las 10:00") is None


async def test_horarios_inventados_no_salen(rt_ctx):
    rt, _, _ = rt_ctx
    texto = "Con José tengo:\n- Hoy 3:00 p. m.\n- Hoy 4:30 p. m.\n- Lunes 9:00 a. m."
    motivo = await rt.sin_respaldo(texto)
    assert motivo and "NO salieron de la agenda" in motivo


async def test_horarios_ya_ofrecidos_si_salen(rt_ctx):
    rt, ctx, conv = rt_ctx
    await ctx.store.replace_offered_slots(
        conv.id,
        [
            OfferedSlot(conversation_id=conv.id, start_utc=_local("2026-12-02", h), end_utc=None, label="x")
            for h in ["11:00", "11:30", "14:00", "18:30"]
        ],
    )
    assert await rt.sin_respaldo("El miércoles José tiene libre de 11:00 a. m. a 6:30 p. m. ¿A qué hora?") is None
    assert await rt.sin_respaldo("Tengo 2:00 p. m. o 3:15 p. m., ¿cuál?") is not None


async def test_tras_la_lista_de_un_barbero_no_repite_tarjetas(rt_ctx, respx_mock):
    rt, _, _ = rt_ctx
    respx_mock.post(BARBEROS).mock(
        return_value=httpx.Response(
            409,
            json={"error": {"code": "ya_eligio", "message": "x"}, "recurso": "Andrés", "servicio": "Arreglo de barba"},
        )
    )
    disp = respx_mock.get(AVAILABILITY).mock(
        return_value=httpx.Response(
            200,
            json={
                "slots": [{"startUtc": "2026-12-02T17:00:00.000Z", "label": "miércoles 2, 11:00 a. m.", "dayIso": "2026-12-02"}],
                "query": {"date": None, "coveredUntil": "2026-12-06", "perDay": 3},
                "service": {"name": "Arreglo de barba", "price": "GTQ 35"},
                "resource": "Andrés",
            },
        )
    )
    result = await rt.execute("show_barbers", {"servicio": "Arreglo de barba"})
    params = disp.calls[0].request.url.params
    assert params["service"] == "Arreglo de barba" and params["resource"] == "Andrés"
    assert "NO le mandes tarjetas" in result["nota"]
    assert "Son GTQ 35" in result["al_pedir_el_si"]


async def test_tras_preguntar_el_dia_no_puede_inventar_horas(rt_ctx, respx_mock):
    rt, _, _ = rt_ctx
    respx_mock.get(AVAILABILITY).mock(
        return_value=httpx.Response(
            200,
            json={
                "slots": [{"startUtc": "2026-12-01T15:00:00.000Z", "label": "martes 1, 9:00 a. m.", "dayIso": "2026-12-01"}],
                "query": {"date": None, "coveredUntil": "2026-12-05", "perDay": 3},
            },
        )
    )
    result = await rt.execute("propose_slots", {})
    assert result["pregunta_el_dia"] is True
    motivo = await rt.sin_respaldo("Con José tengo el martes 9:00 a. m., 11:15 a. m. y 3:30 p. m.")
    assert motivo and "NO salieron de la agenda" in motivo


async def test_menu_escrito_a_mano_no_sale(rt_ctx):
    rt, _, _ = rt_ctx
    texto = (
        "¡Claro! ¿Qué servicio te gustaría? Tenemos:\n\n- Corte clásico · GTQ 50 · 45 min\n"
        "- Corte + barba · GTQ 80 · 1 h\n- Arreglo de barba · GTQ 35 · 30 min\n¿Cuál te va mejor?"
    )
    motivo = await rt.sin_respaldo(texto)
    assert motivo and "show_services" in motivo
    assert await rt.sin_respaldo("¿Te aparto Corte + barba con Carlos el jueves a las 3:00 p. m.? Son GTQ 80.") is None


async def test_la_bienvenida_solo_va_en_el_primer_mensaje(respx_mock):
    ctx = make_ctx()
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    ruta = respx_mock.post(f"{CRM_URL}/api/bot/servicios").mock(
        return_value=httpx.Response(200, json={"servicios": ["Corte clásico"], "barbero": None})
    )
    primero = ToolRuntime(ctx, conv, CRM_CONV_ID, textos_cliente=["hola"])
    await primero.execute("show_services", {"saludo": "¡Hola! Soy Kora"})
    assert json.loads(ruta.calls[0].request.content).get("saludo") == "¡Hola! Soy Kora"
    despues = ToolRuntime(ctx, conv, CRM_CONV_ID, textos_cliente=["/cliente", "qué horas tienes mañana", "Corte"])
    await despues.execute("show_services", {"saludo": "¡Hola! Soy Kora"})
    assert not json.loads(ruta.calls[1].request.content).get("saludo")
    await ctx.crm.aclose()
