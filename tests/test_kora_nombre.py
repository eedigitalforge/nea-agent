"""Kora: la cita lleva el nombre y apellido que el CLIENTE escribió.

El CRM del fork (eedigitalforge/vocero-crm, rama kora) lo guarda como nombre
del contacto, que es el que se ve en Citas. Sin ese nombre no se reserva.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

import httpx
import pytest

from app.state import OfferedSlot
from app.tools import TOOL_SCHEMAS, ToolRuntime, _nombre_dicho
from tests.conftest import CRM_CONV_ID, CRM_URL, IDENTITY, make_ctx

SLOT_DT = datetime(2026, 7, 20, 16, 0, tzinfo=timezone.utc)


async def _runtime(textos: list[str]):
    ctx = make_ctx()
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    await ctx.store.replace_offered_slots(
        conv.id,
        [OfferedSlot(conversation_id=conv.id, start_utc=SLOT_DT, end_utc=None, label="lunes 20 de julio, 10:00 am")],
    )
    return ToolRuntime(ctx, conv, CRM_CONV_ID, textos_cliente=textos), ctx


def _params(nombre: str) -> dict:
    return next(t for t in TOOL_SCHEMAS if t["function"]["name"] == nombre)["function"]["parameters"]


def test_reservar_exige_nombre():
    assert "nombre" in _params("book_session")["required"]
    assert "nombre" in _params("reschedule_session")["properties"]
    assert "nombre" in _params("update_ficha")["properties"]


def test_nombre_dicho():
    textos = ["Quiero un corte para mañana", "a las 9", "Me llamo Javier Aguirre."]
    assert _nombre_dicho("Javier Aguirre", textos)
    assert _nombre_dicho("javier aguirre", textos)
    assert not _nombre_dicho("Eldin Arita", textos)  # el del perfil o de antes
    assert not _nombre_dicho("Javier Aguirre", ["a las 9"])
    assert not _nombre_dicho(None, textos)


async def test_book_sin_nombre_del_cliente_no_reserva(respx_mock):
    runtime, ctx = await _runtime(["Quiero un corte para mañana", "a las 9"])
    bookings = respx_mock.post(f"{CRM_URL}/api/bot/bookings").mock(
        return_value=httpx.Response(201, json={"bookingId": "bk_1", "label": "x"})
    )
    result = await runtime.execute(
        "book_session", {"start_utc": "2026-07-20T16:00:00Z", "dia_confirmado": "a las 9", "nombre": "Eldin Arita"}
    )
    assert result["ok"] is False
    assert result["error"] == "falta_nombre"
    assert bookings.call_count == 0
    # el horario sigue reservable
    assert len(await ctx.store.get_offered_slots(runtime._conv.id)) == 1
    await ctx.crm.aclose()


async def test_book_con_nombre_del_cliente_lo_manda_a_la_ficha(respx_mock):
    runtime, ctx = await _runtime(["a las 9", "Javier   Aguirre", "sí"])
    # Antes de reservar se lee el catálogo (este negocio no agenda por servicio).
    respx_mock.get(f"{CRM_URL}/api/bot/availability").mock(
        return_value=httpx.Response(200, json={"slots": [], "query": None})
    )
    respx_mock.post(f"{CRM_URL}/api/bot/bookings").mock(
        return_value=httpx.Response(201, json={"bookingId": "bk_1", "label": "lunes 20 de julio, 10:00 am"})
    )
    ficha = respx_mock.put(f"{CRM_URL}/api/bot/ficha").mock(return_value=httpx.Response(200, json={}))
    result = await runtime.execute(
        "book_session",
        {"start_utc": "2026-07-20T16:00:00Z", "dia_confirmado": "a las 9", "nombre": "  Javier   Aguirre "},
    )
    assert result["ok"] is True
    body = json.loads(ficha.calls[0].request.content)
    assert body["ficha"]["nombre"] == "Javier Aguirre"
    assert body["ficha"]["resultado"] == "agendo"
    await ctx.crm.aclose()


async def test_update_ficha_no_guarda_nombre_que_el_cliente_no_dijo(respx_mock):
    runtime, ctx = await _runtime(["hola"])
    ficha = respx_mock.put(f"{CRM_URL}/api/bot/ficha").mock(return_value=httpx.Response(200, json={}))
    await runtime.execute("update_ficha", {"nombre": "Eldin Arita", "notas": "Servicio: Corte"})
    body = json.loads(ficha.calls[0].request.content)
    assert "nombre" not in body["ficha"]
    assert body["ficha"]["notas"] == "Servicio: Corte"
    await ctx.crm.aclose()
