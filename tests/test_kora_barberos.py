"""Kora: Nea muestra las tarjetas de barberos con foto (una vez por turno)."""
from __future__ import annotations

import json

import httpx
import pytest

from app.tools import TOOL_SCHEMAS, ToolRuntime, tool_schemas
from tests.conftest import CRM_CONV_ID, CRM_URL, IDENTITY, make_ctx

BARBEROS = f"{CRM_URL}/api/bot/barberos"


@pytest.fixture
async def runtime():
    ctx = make_ctx()
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    yield ToolRuntime(ctx, conv, CRM_CONV_ID, textos_cliente=["quiero un corte"])
    await ctx.crm.aclose()


def test_show_barbers_solo_con_agenda():
    con = {t["function"]["name"] for t in tool_schemas(agenda_enabled=True)}
    sin = {t["function"]["name"] for t in tool_schemas(agenda_enabled=False)}
    assert "show_barbers" in con
    assert "show_barbers" not in sin
    params = next(t for t in TOOL_SCHEMAS if t["function"]["name"] == "show_barbers")["function"]["parameters"]
    assert params["required"] == []


async def test_manda_las_tarjetas_de_todos_los_barberos(runtime, respx_mock):
    ruta = respx_mock.post(BARBEROS).mock(
        return_value=httpx.Response(200, json={"enviadas": 2, "barberos": ["Carlos", "José"], "conFoto": 2})
    )
    # El modelo supone un servicio que el cliente no escogió: salen TODOS.
    res = await runtime.execute("show_barbers", {"servicio": "Corte clásico"})
    assert res["ok"] is True
    assert res["mostrados"] == ["Carlos", "José"]
    assert "Elegir" in res["instrucciones"]
    body = json.loads(ruta.calls[0].request.content)
    assert body == {"conversationId": CRM_CONV_ID}


async def test_una_sola_vez_por_turno(runtime, respx_mock):
    ruta = respx_mock.post(BARBEROS).mock(
        return_value=httpx.Response(200, json={"enviadas": 3, "barberos": ["Carlos"], "conFoto": 0})
    )
    await runtime.execute("show_barbers", {})
    res = await runtime.execute("show_barbers", {})
    assert res["error"] == "ya_mostrados"
    assert ruta.call_count == 1
    assert json.loads(ruta.calls[0].request.content) == {"conversationId": CRM_CONV_ID}


async def test_sin_barberos_sigue_preguntando(runtime, respx_mock):
    respx_mock.post(BARBEROS).mock(
        return_value=httpx.Response(404, json={"error": {"code": "sin_barberos", "message": "x"}})
    )
    res = await runtime.execute("show_barbers", {})
    assert res["ok"] is False
    assert res["error"] == "sin_tarjetas"
    assert runtime.barberos_mostrados is False


SERVICIOS = f"{CRM_URL}/api/bot/servicios"


def test_show_services_sin_barbero_es_el_menu():
    params = next(t for t in TOOL_SCHEMAS if t["function"]["name"] == "show_services")["function"]["parameters"]
    assert params["required"] == []
    assert {"recurso", "saludo"} <= set(params["properties"])
    assert "show_services" in {t["function"]["name"] for t in tool_schemas(agenda_enabled=True)}


async def test_manda_la_lista_del_barbero_elegido(runtime, respx_mock):
    ruta = respx_mock.post(SERVICIOS).mock(
        return_value=httpx.Response(200, json={"servicios": ["Corte clásico", "Corte + barba"], "barbero": "Carlos"})
    )
    res = await runtime.execute("show_services", {"recurso": "Carlos"})
    assert res["ok"] is True
    assert res["barbero"] == "Carlos"
    assert "Ver servicios" in res["instrucciones"]
    assert json.loads(ruta.calls[0].request.content) == {"conversationId": CRM_CONV_ID, "recurso": "Carlos"}
    otra = await runtime.execute("show_services", {"recurso": "Carlos"})
    assert otra["error"] == "ya_mostrados"
    assert ruta.call_count == 1


async def test_barbero_desconocido_trae_los_validos(runtime, respx_mock):
    respx_mock.post(SERVICIOS).mock(
        return_value=httpx.Response(
            404,
            json={"error": {"code": "sin_barbero", "message": "x"}, "recursos_validos": ["Carlos", "José"]},
        )
    )
    res = await runtime.execute("show_services", {"recurso": "Pedro"})
    assert res["error"] == "sin_lista"
    assert res["recursos_validos"] == ["Carlos", "José"]


def test_confirmacion_con_ubicacion(runtime):
    runtime.booking_confirmation = {
        "label": "mañana sábado 28 a las 9:00 a. m. con Carlos",
        "service": "Corte clásico",
        "location": {"ubicacion": "Zona 10, Ciudad de Guatemala", "maps_url": "https://maps.app.goo.gl/abc"},
    }
    texto = runtime.finalize_reply("x")
    assert "📍 Zona 10, Ciudad de Guatemala\nhttps://maps.app.goo.gl/abc" in texto


def test_ubicacion_ignora_links_que_no_son_https():
    from app.tools import _ubicacion

    assert _ubicacion({"location": {"ubicacion": "Zona 1", "mapsUrl": "javascript:x"}}) == {"ubicacion": "Zona 1"}
    assert _ubicacion({"location": {"ubicacion": " ", "mapsUrl": None}}) is None
    assert _ubicacion({}) is None



async def test_menu_del_cliente_nuevo_con_saludo_y_sin_mas_texto(runtime, respx_mock):
    ruta = respx_mock.post(SERVICIOS).mock(
        return_value=httpx.Response(200, json={"servicios": ["Corte clásico", "Corte + barba"], "barbero": None})
    )
    res = await runtime.execute("show_services", {"saludo": "¡Hola! 👋 Soy Kora"})
    assert res["ok"] is True and res["menu"] is True
    assert json.loads(ruta.calls[0].request.content) == {"conversationId": CRM_CONV_ID, "saludo": "¡Hola! 👋 Soy Kora"}
    assert runtime.textos_enviados == ["¡Hola! 👋 Soy Kora"]
    assert runtime.finalize_reply("¡Hola! ¿Qué te hacemos hoy?") == ""


async def test_barberos_filtrados_solo_si_el_cliente_escogio_el_servicio(respx_mock):
    ctx = make_ctx()
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    rt = ToolRuntime(ctx, conv, CRM_CONV_ID, textos_cliente=["hola", "Corte + barba"])
    ruta = respx_mock.post(BARBEROS).mock(
        return_value=httpx.Response(200, json={"enviadas": 3, "barberos": ["Carlos", "Andrés", "José"], "conFoto": 3})
    )
    await rt.execute("show_barbers", {"servicio": "Corte + barba"})
    assert json.loads(ruta.calls[0].request.content) == {"conversationId": CRM_CONV_ID, "servicio": "Corte + barba"}
    await ctx.crm.aclose()


async def test_cliente_que_vuelve_saludo_antes_de_las_tarjetas(respx_mock):
    ctx = make_ctx()
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    rt = ToolRuntime(ctx, conv, CRM_CONV_ID, textos_cliente=["hola"], nombre_guardado="Eldin Arita")
    ruta = respx_mock.post(BARBEROS).mock(
        return_value=httpx.Response(200, json={"enviadas": 3, "barberos": ["Carlos"], "conFoto": 3})
    )
    saludo = "¡Hola de nuevo, Eldin! ¿Con qué barbero querés que te atendamos?"
    res = await rt.execute("show_barbers", {"saludo": saludo})
    assert res["saludo_enviado"] is True
    # 27 dic: el dueño pidió tú; el «querés» del modelo se corrige.
    assert json.loads(ruta.calls[0].request.content) == {
        "conversationId": CRM_CONV_ID, "saludo": saludo.replace("querés", "quieres")
    }
    assert rt.finalize_reply("¡Hola de nuevo!") == ""
    # el nombre guardado vale para reservar sin volver a pedirlo
    assert rt._nombre_valido("eldin arita") is True
    await ctx.crm.aclose()


async def test_si_ya_escogio_no_repite_el_menu(runtime, respx_mock):
    respx_mock.post(SERVICIOS).mock(
        return_value=httpx.Response(
            409, json={"error": {"code": "ya_escogio", "message": "x"}, "servicio": "Corte + barba"}
        )
    )
    res = await runtime.execute("show_services", {"saludo": "¡Hola!"})
    assert res["error"] == "ya_escogio"
    assert res["servicio"] == "Corte + barba"
    assert "show_barbers" in res["detalle"]
    assert runtime.callar_respuesta is False  # no salió nada: Nea sí escribe



def test_confirmacion_de_cita_movida(runtime):
    runtime.booking_confirmation = {
        "label": "miércoles 2 de diciembre, 11:00 a. m. con José",
        "service": "Corte + barba",
        "location": {"ubicacion": "Sucursal Zona 4", "maps_url": "https://maps.app.goo.gl/x"},
        "movida": True,
    }
    texto = runtime.finalize_reply("x")
    assert texto.startswith("Listo, tu cita de Corte + barba quedó movida para miércoles 2")
    assert "📍 Sucursal Zona 4\nhttps://maps.app.goo.gl/x" in texto
