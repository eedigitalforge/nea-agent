"""El «sí» del lead reserva la hora que el bot PROPUSO, no una vecina de la lista.

Caso real (2026-09-30, barbería): el bot ofreció «5:00 pm con Marcos», el lead
dijo «sí» y el modelo mandó el start_utc de las 6:00 pm, que también estaba
entre los ofrecidos.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app.state import OfferedSlot
from app.tools import ToolRuntime
from tests.conftest import CRM_CONV_ID, CRM_URL, IDENTITY, make_ctx

# jueves 1 de octubre, hora de CDMX (UTC-6)
BASE = datetime(2026, 10, 1, 22, 30, tzinfo=timezone.utc)  # 4:30 pm
HORAS = ["4:30 pm", "5:00 pm", "5:30 pm", "6:00 pm"]


def _iso(dt: datetime) -> str:
    return dt.isoformat().replace("+00:00", "Z")


@pytest.fixture
async def rt(respx_mock):
    ctx = make_ctx()
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    await ctx.store.replace_offered_slots(
        conv.id,
        [
            OfferedSlot(
                conversation_id=conv.id,
                start_utc=BASE + timedelta(minutes=30 * i),
                end_utc=None,
                label=f"mañana jueves 1 de octubre a las {h} con Marcos",
            )
            for i, h in enumerate(HORAS)
        ],
    )
    bookings = respx_mock.post(f"{CRM_URL}/api/bot/bookings").mock(
        return_value=httpx.Response(201, json={"bookingId": "bk_1", "label": "x"})
    )
    respx_mock.put(f"{CRM_URL}/api/bot/ficha").mock(
        return_value=httpx.Response(200, json={"ficha": {}, "stageMoved": True})
    )
    yield ToolRuntime(ctx, conv, CRM_CONV_ID), ctx, conv, bookings
    await ctx.crm.aclose()


def _reservado(bookings) -> str:
    return json.loads(bookings.calls[0].request.content)["startUtc"]


async def test_si_a_las_5_no_reserva_las_6(rt):
    runtime, ctx, conv, bookings = rt
    await ctx.store.add_message(conv.id, "user", "Quiero un corte con Marcos mañana a las 5")
    await ctx.store.add_message(
        conv.id, "assistant",
        "¡Qué gusto, Kevin! Sí hay lugar: mañana jueves 1 de octubre, corte clásico con Marcos a las 5:00 pm, $250. ¿Te lo aparto? ✂️",
    )
    await ctx.store.add_message(conv.id, "user", "sí")
    seis = _iso(BASE + timedelta(minutes=90))
    result = await runtime.execute("book_session", {"start_utc": seis, "dia_confirmado": "sí"})
    assert result["ok"] is True
    assert _reservado(bookings) == _iso(BASE + timedelta(minutes=30))  # 5:00 pm


async def test_si_el_lead_pide_otra_hora_se_respeta(rt):
    runtime, ctx, conv, bookings = rt
    await ctx.store.add_message(conv.id, "assistant", "Tengo mañana a las 5:00 pm con Marcos. ¿Te lo aparto?")
    await ctx.store.add_message(conv.id, "user", "mejor a las 6 pm")
    seis = _iso(BASE + timedelta(minutes=90))
    result = await runtime.execute("book_session", {"start_utc": seis, "dia_confirmado": "mejor a las 6 pm"})
    assert result["ok"] is True
    assert _reservado(bookings) == seis


async def test_eligio_una_de_las_prometidas(rt):
    runtime, ctx, conv, bookings = rt
    await ctx.store.add_message(conv.id, "assistant", "Tengo 4:30 pm o 6:00 pm con Marcos, ¿cuál prefieres?")
    await ctx.store.add_message(conv.id, "user", "la segunda")
    seis = _iso(BASE + timedelta(minutes=90))
    result = await runtime.execute("book_session", {"start_utc": seis, "dia_confirmado": "la segunda"})
    assert result["ok"] is True
    assert _reservado(bookings) == seis


async def test_varias_prometidas_y_eligio_otra_se_rechaza(rt):
    runtime, ctx, conv, bookings = rt
    await ctx.store.add_message(conv.id, "assistant", "Tengo 4:30 pm o 6:00 pm con Marcos, ¿cuál prefieres?")
    await ctx.store.add_message(conv.id, "user", "va")
    cinco = _iso(BASE + timedelta(minutes=30))
    result = await runtime.execute("book_session", {"start_utc": cinco, "dia_confirmado": "va"})
    assert result["ok"] is False
    assert result["error"] == "slot_distinto_al_prometido"
    assert [s["label"][-18:] for s in result["slots_ofrecidos"]] == ["4:30 pm con Marcos", "6:00 pm con Marcos"]
    assert bookings.call_count == 0


async def test_sin_hora_en_el_mensaje_no_interviene(rt):
    runtime, ctx, conv, bookings = rt
    await ctx.store.add_message(conv.id, "assistant", "Perfecto, ¿te la aparto?")
    await ctx.store.add_message(conv.id, "user", "sí")
    seis = _iso(BASE + timedelta(minutes=90))
    result = await runtime.execute("book_session", {"start_utc": seis, "dia_confirmado": "sí"})
    assert result["ok"] is True
    assert _reservado(bookings) == seis
