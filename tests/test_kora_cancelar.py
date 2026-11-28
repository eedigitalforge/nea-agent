"""Kora: el agente cancela la próxima cita del cliente, con su confirmación."""
from __future__ import annotations

import json

import httpx
import pytest

from app.tools import TOOL_SCHEMAS, ToolRuntime, tool_schemas
from tests.conftest import CRM_CONV_ID, CRM_URL, IDENTITY, make_ctx

BOOKINGS = f"{CRM_URL}/api/bot/bookings"


@pytest.fixture
async def runtime():
    ctx = make_ctx()
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    yield ToolRuntime(ctx, conv, CRM_CONV_ID, textos_cliente=["quiero cancelar mi cita", "sí"])
    await ctx.crm.aclose()


def test_cancel_booking_esta_en_el_catalogo_estandar_y_no_en_v2():
    nombres = {t["function"]["name"] for t in tool_schemas(agenda_enabled=True)}
    assert "cancel_booking" in nombres
    v2 = {t["function"]["name"] for t in tool_schemas(agenda_enabled=True, agenda_v2=True)}
    assert "cancel_booking" not in v2
    sin_agenda = {t["function"]["name"] for t in tool_schemas(agenda_enabled=False)}
    assert "cancel_booking" not in sin_agenda
    params = next(t for t in TOOL_SCHEMAS if t["function"]["name"] == "cancel_booking")["function"]["parameters"]
    assert params["required"] == ["confirmacion"]


async def test_cancela_y_avisa_si_fue_tarde(runtime, respx_mock):
    ruta = respx_mock.delete(BOOKINGS).mock(
        return_value=httpx.Response(
            200,
            json={"ok": True, "bookingId": "bk_1", "startUtc": "2026-12-01T16:00:00.000Z",
                  "label": "mañana martes 1 a las 10:00 am", "minutosAntes": 45},
        )
    )
    res = await runtime.execute("cancel_booking", {"confirmacion": "sí"})
    assert res["ok"] is True
    assert res["cancelada"] == "mañana martes 1 a las 10:00 am"
    assert res["minutos_antes"] == 45
    assert "anticipación" in res["instrucciones"]
    body = json.loads(ruta.calls[0].request.content)
    assert body == {"conversationId": CRM_CONV_ID, "confirmacion": "sí"}
    assert runtime.handoff_reason is None  # no es handoff


async def test_sin_confirmacion_no_llama_al_crm(runtime, respx_mock):
    ruta = respx_mock.delete(BOOKINGS).mock(return_value=httpx.Response(200, json={}))
    res = await runtime.execute("cancel_booking", {"confirmacion": "  "})
    assert res["error"] == "falta_confirmacion"
    assert ruta.call_count == 0


async def test_sin_cita_por_delante(runtime, respx_mock):
    respx_mock.delete(BOOKINGS).mock(
        return_value=httpx.Response(404, json={"error": {"code": "not_found", "message": "No hay una cita activa que cancelar"}})
    )
    res = await runtime.execute("cancel_booking", {"confirmacion": "sí"})
    assert res["error"] == "sin_cita"
