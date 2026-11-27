"""Kora: al reservar, el nombre y apellido del cliente viaja a la ficha.

El CRM del fork (eedigitalforge/vocero-crm, rama kora) lo guarda como nombre
del contacto, que es el que se ve en Citas.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

import httpx
import pytest

from app.state import OfferedSlot
from app.tools import TOOL_SCHEMAS, ToolRuntime
from tests.conftest import CRM_CONV_ID, CRM_URL, IDENTITY, make_ctx

SLOT_DT = datetime(2026, 7, 20, 16, 0, tzinfo=timezone.utc)


@pytest.fixture
async def runtime():
    ctx = make_ctx()
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    await ctx.store.replace_offered_slots(
        conv.id,
        [OfferedSlot(conversation_id=conv.id, start_utc=SLOT_DT, end_utc=None, label="lunes 20 de julio, 10:00 am")],
    )
    yield ToolRuntime(ctx, conv, CRM_CONV_ID)
    await ctx.crm.aclose()


def _params(nombre: str) -> dict:
    return next(t for t in TOOL_SCHEMAS if t["function"]["name"] == nombre)["function"]["parameters"]


def test_reservar_y_mover_exigen_nombre():
    assert "nombre" in _params("book_session")["required"]
    assert "nombre" in _params("reschedule_session")["required"]
    assert "nombre" in _params("update_ficha")["properties"]


async def test_book_manda_el_nombre_a_la_ficha(runtime, respx_mock):
    respx_mock.post(f"{CRM_URL}/api/bot/bookings").mock(
        return_value=httpx.Response(201, json={"bookingId": "bk_1", "label": "lunes 20 de julio, 10:00 am"})
    )
    ficha = respx_mock.put(f"{CRM_URL}/api/bot/ficha").mock(return_value=httpx.Response(200, json={}))
    result = await runtime.execute(
        "book_session",
        {"start_utc": "2026-07-20T16:00:00Z", "dia_confirmado": "sí", "nombre": "  Javier   Aguirre "},
    )
    assert result["ok"] is True
    body = json.loads(ficha.calls[0].request.content)
    assert body["ficha"]["nombre"] == "Javier Aguirre"
    assert body["ficha"]["resultado"] == "agendo"


async def test_book_sin_nombre_no_manda_nombre(runtime, respx_mock):
    respx_mock.post(f"{CRM_URL}/api/bot/bookings").mock(
        return_value=httpx.Response(201, json={"bookingId": "bk_1", "label": "x"})
    )
    ficha = respx_mock.put(f"{CRM_URL}/api/bot/ficha").mock(return_value=httpx.Response(200, json={}))
    await runtime.execute("book_session", {"start_utc": "2026-07-20T16:00:00Z", "dia_confirmado": "sí"})
    assert "nombre" not in json.loads(ficha.calls[0].request.content)["ficha"]
