"""Kora demo — lo escogido vale en todo el flujo, no solo en los últimos 5 mensajes.

En vivo (5 dic, 05:16 UTC): «Corte + barba» → «Elegir a José» → «Lunes» →
«Martes» (José no trabaja esos días) → «Miércoles» → «12» → le llegó el menú
OTRA VEZ → «Corte + barba» → «Si» → la cita quedó con Carlos, no con José.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx

from app.state import OfferedSlot
from app.tools import ToolRuntime, _dijo_hora
from app.turn import _textos_del_flujo
from tests.conftest import CRM_CONV_ID, CRM_URL, IDENTITY, make_ctx

AVAILABILITY = f"{CRM_URL}/api/bot/availability"
SERVICIOS = f"{CRM_URL}/api/bot/servicios"
MENSAJES = f"{CRM_URL}/api/bot/messages"
CATALOGO = ["Corte clásico", "Corte + barba", "Arreglo de barba"]
CDMX = ZoneInfo("America/Mexico_City")

FLUJO = [
    "/cliente",
    "Los conocí por Facebook",
    "Corte + barba",
    "Elegir a José",
    "Lunes",
    "Martes",
    "Miércoles",
    "12",
]


def _crudo(dia: str, hhmm: str) -> dict[str, str]:
    local = datetime.fromisoformat(f"{dia}T{hhmm}:00").replace(tzinfo=CDMX)
    utc = local.astimezone(timezone.utc)
    return {"startUtc": utc.strftime("%Y-%m-%dT%H:%M:00.000Z"), "label": f"{dia}, {hhmm}", "dayIso": dia}


def _agenda(request: httpx.Request) -> httpx.Response:
    params = request.url.params
    if "service" not in params:
        return httpx.Response(422, json={"error": {"code": "service_required"}, "services": CATALOGO})
    dia = params.get("date") or (datetime.now(CDMX) + timedelta(days=3)).date().isoformat()
    return httpx.Response(
        200,
        json={
            "slots": [_crudo(dia, h) for h in ["11:00", "12:00", "12:30"]],
            "query": {"date": dia, "status": "available"},
            "service": {"name": params["service"], "price": "GTQ 80"},
            "resource": params.get("resource"),
        },
    )


def _m(role, content):
    return SimpleNamespace(role=role, content=content)


def test_el_flujo_empieza_despues_de_la_ultima_cita_cerrada():
    mensajes = [
        _m("user", "Corte clásico"),
        _m("user", "Elegir a Carlos"),
        _m("user", "Si"),
        _m("assistant", "Listo, tu cita de Corte clásico quedó confirmada para el lunes."),
        _m("user", "Corte + barba"),
        _m("user", "Elegir a José"),
    ]
    assert _textos_del_flujo(mensajes) == ["Corte + barba", "Elegir a José"]
    assert _textos_del_flujo([_m("user", "hola")]) == ["hola"]


def test_un_numero_tras_escoger_el_dia_es_la_hora():
    assert _dijo_hora(["Miércoles", "12"]) is True
    assert _dijo_hora(["el jueves", "3"]) is True
    assert _dijo_hora(["Corte + barba", "2"]) is False


async def test_reserva_con_jose_aunque_lo_haya_escogido_hace_rato(respx_mock):
    ctx = make_ctx()
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    inicio = datetime(2027, 3, 3, 12, 0, tzinfo=CDMX).astimezone(timezone.utc)
    await ctx.store.replace_offered_slots(
        conv.id, [OfferedSlot(conversation_id=conv.id, start_utc=inicio, end_utc=None, label="miércoles 3, 12:00 p. m.")]
    )
    textos = FLUJO + ["Corte + barba", "Si"]
    rt = ToolRuntime(
        ctx, conv, CRM_CONV_ID,
        textos_cliente=textos, textos_flujo=textos, nombre_guardado="Eldin Arita",
    )
    agenda = respx_mock.get(AVAILABILITY).mock(side_effect=_agenda)
    reserva = respx_mock.post(f"{CRM_URL}/api/bot/bookings").mock(
        return_value=httpx.Response(201, json={"bookingId": "bk", "label": "x", "service": "Corte + barba"})
    )
    respx_mock.put(f"{CRM_URL}/api/bot/ficha").mock(return_value=httpx.Response(200, json={}))
    result = await rt.execute(
        "book_session", {"start_utc": inicio.isoformat(), "dia_confirmado": "Si", "nombre": "Eldin Arita"}
    )
    assert result["ok"] is True
    params = agenda.calls[-1].request.url.params
    assert params["service"] == "Corte + barba"
    assert params["resource"] == "José"
    assert reserva.call_count == 1
    await ctx.crm.aclose()


async def test_ya_escogio_el_servicio_no_le_llega_el_menu_otra_vez(respx_mock):
    ctx = make_ctx()
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    rt = ToolRuntime(ctx, conv, CRM_CONV_ID, textos_cliente=FLUJO, textos_flujo=FLUJO)
    agenda = respx_mock.get(AVAILABILITY).mock(side_effect=_agenda)
    servicios = respx_mock.post(SERVICIOS).mock(return_value=httpx.Response(200, json={"servicios": CATALOGO}))
    envio = respx_mock.post(MENSAJES).mock(return_value=httpx.Response(200, json={"messageId": "m"}))
    result = await rt.execute("show_services", {})
    assert servicios.call_count == 0  # sin menú otra vez
    assert envio.call_count == 0  # ni la lista de horas otra vez: ya dijo «12»
    params = agenda.calls[-1].request.url.params
    assert params["service"] == "Corte + barba" and params["resource"] == "José"
    assert "12:00" in result["horas_libres"]
    assert "Corte + barba" in result["nota"]
    assert "sí" in result["al_pedir_el_si"]
    await ctx.crm.aclose()


async def test_si_pide_ver_los_servicios_si_le_llegan(respx_mock):
    ctx = make_ctx()
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    textos = ["Corte + barba", "Elegir a José", "mejor mandame los servicios otra vez"]
    rt = ToolRuntime(ctx, conv, CRM_CONV_ID, textos_cliente=textos, textos_flujo=textos)
    respx_mock.get(AVAILABILITY).mock(side_effect=_agenda)
    servicios = respx_mock.post(SERVICIOS).mock(return_value=httpx.Response(200, json={"servicios": CATALOGO}))
    await rt.execute("show_services", {})
    assert servicios.call_count == 1
    await ctx.crm.aclose()


async def test_dia_que_el_barbero_no_trabaja_no_es_negocio_cerrado(respx_mock):
    ctx = make_ctx()
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    textos = ["Corte + barba", "Elegir a José", "Lunes"]
    rt = ToolRuntime(ctx, conv, CRM_CONV_ID, textos_cliente=textos, textos_flujo=textos)

    def cerrado(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        return httpx.Response(
            200,
            json={
                "slots": [],
                "query": {"date": params.get("date"), "status": "closed"},
                "service": {"name": params.get("service"), "price": "GTQ 80"},
                "resource": params.get("resource"),
            },
        )

    respx_mock.get(AVAILABILITY).mock(side_effect=cerrado)
    result = await rt.execute("propose_slots", {"servicio": "Corte + barba"})
    assert result["error"] == "dia_sin_horarios"
    assert "José no atiende" in result["detalle"]
    assert "negocio no abre" not in result["detalle"]
    await ctx.crm.aclose()


BARBEROS = f"{CRM_URL}/api/bot/barberos"
CITA = {"label": "miércoles 9 de diciembre, 2:00 p. m.", "service": "Afeitado con navaja", "resource": "José"}


async def test_con_cita_ya_agendada_se_le_avisa_antes_de_las_tarjetas(respx_mock):
    """En vivo (5 dic): «Hola» → tarjetas → José → menú → y recién ahí «ya tenés cita»."""
    ctx = make_ctx()
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    rt = ToolRuntime(
        ctx, conv, CRM_CONV_ID, textos_cliente=["Hola"], textos_flujo=["Hola"],
        cita_activa=CITA, nombre_guardado="Eldin Arita",
    )
    barberos = respx_mock.post(BARBEROS).mock(return_value=httpx.Response(200, json={"enviadas": 3}))
    envio = respx_mock.post(MENSAJES).mock(return_value=httpx.Response(200, json={"messageId": "m"}))
    result = await rt.execute("show_barbers", {"saludo": "¡Hola de nuevo!"})
    assert barberos.call_count == 0
    assert result["error"] == "ya_tiene_cita"
    texto = json.loads(envio.calls[0].request.content)["text"]
    assert texto.startswith("¡Hola de nuevo, Eldin! Ya tienes una cita: miércoles 9 de diciembre, 2:00 p. m.")
    # Barbería del tío: sin nombre de barbero.
    assert "— Afeitado con navaja 💈" in texto and "José" not in texto
    assert "moverla" in texto and "cancelarla" in texto
    assert rt.finalize_reply("lo que sea") == ""  # el modelo no escribe encima
    await ctx.crm.aclose()


async def test_si_quiere_moverla_si_salen_las_tarjetas(respx_mock):
    ctx = make_ctx()
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    textos = ["Hola", "quiero moverla para otro día"]
    rt = ToolRuntime(ctx, conv, CRM_CONV_ID, textos_cliente=textos, textos_flujo=textos, cita_activa=CITA)
    barberos = respx_mock.post(BARBEROS).mock(return_value=httpx.Response(200, json={"enviadas": 3, "barberos": []}))
    await rt.execute("show_barbers", {})
    assert barberos.call_count == 1
    await ctx.crm.aclose()


async def test_ya_avisada_no_se_repite(respx_mock):
    ctx = make_ctx()
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    textos = ["Hola", "solo quería ver los barberos"]
    rt = ToolRuntime(
        ctx, conv, CRM_CONV_ID, textos_cliente=textos, textos_flujo=textos,
        cita_activa=CITA, cita_avisada=True,
    )
    barberos = respx_mock.post(BARBEROS).mock(return_value=httpx.Response(200, json={"enviadas": 3, "barberos": []}))
    await rt.execute("show_barbers", {})
    assert barberos.call_count == 1
    await ctx.crm.aclose()


def test_cita_avisada_se_lee_del_flujo():
    from app.tools import texto_cita_activa
    from app.turn import _cita_avisada

    aviso = texto_cita_activa(CITA)
    assert _cita_avisada([_m("user", "Hola"), _m("assistant", aviso), _m("user", "ok")]) is True
    assert _cita_avisada([_m("assistant", aviso), _m("assistant", "Listo, tu cita quedó cancelada."), _m("user", "Hola")]) is False


async def test_dia_que_no_trabaja_dice_sus_dias(respx_mock):
    ctx = make_ctx()
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    textos = ["Corte + barba", "Elegir a José", "Lunes"]
    rt = ToolRuntime(ctx, conv, CRM_CONV_ID, textos_cliente=textos, textos_flujo=textos)

    def agenda(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        base = {"service": {"name": params.get("service"), "price": "GTQ 80"}, "resource": params.get("resource")}
        if params.get("date"):
            return httpx.Response(200, json={**base, "slots": [], "query": {"date": params["date"], "status": "closed"}})
        hoy = datetime.now(CDMX).date()
        dias = [(hoy + timedelta(days=n)).isoformat() for n in (3, 4)]
        return httpx.Response(200, json={**base, "slots": [_crudo(d, "11:00") for d in dias], "query": {"status": "available"}})

    respx_mock.get(AVAILABILITY).mock(side_effect=agenda)
    result = await rt.execute("propose_slots", {"servicio": "Corte + barba"})
    assert "José no atiende" in result["detalle"]
    assert "tiene espacio estos días" in result["detalle"]
    await ctx.crm.aclose()


def test_el_aviso_dice_la_hora_en_12_horas_y_saluda_aunque_haya_puesto_cliente():
    from app.tools import texto_cita_activa

    texto = texto_cita_activa({"label": "miércoles, 9 de diciembre, 14:00", "service": "Afeitado con navaja", "resource": "José"})
    assert "miércoles, 9 de diciembre, 2:00 p. m. — Afeitado con navaja 💈" in texto
    assert "9:30 a. m." in texto_cita_activa({"label": "jueves 10, 9:30"})
    assert "2:00 p. m." in texto_cita_activa({"label": "jueves 10, 2:00 p. m."})


async def test_aviso_con_nombre_tras_cliente(respx_mock):
    ctx = make_ctx()
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    textos = ["/cliente", "Hola"]
    rt = ToolRuntime(ctx, conv, CRM_CONV_ID, textos_cliente=textos, textos_flujo=textos, cita_activa=CITA, nombre_guardado="Eldin Arita")
    envio = respx_mock.post(MENSAJES).mock(return_value=httpx.Response(200, json={"messageId": "m"}))
    await rt.execute("show_barbers", {})
    assert json.loads(envio.calls[0].request.content)["text"].startswith("¡Hola de nuevo, Eldin!")
    await ctx.crm.aclose()


async def test_tarjetas_a_media_conversacion_sin_saludo(respx_mock):
    ctx = make_ctx()
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    textos = ["Cancelarla", "Quiero una para el lunes"]
    rt = ToolRuntime(ctx, conv, CRM_CONV_ID, textos_cliente=textos, textos_flujo=["Quiero una para el lunes"])
    barberos = respx_mock.post(BARBEROS).mock(return_value=httpx.Response(200, json={"enviadas": 3, "barberos": []}))
    await rt.execute("show_barbers", {"saludo": "¡Hola de nuevo, Eldin!"})
    assert not json.loads(barberos.calls[0].request.content).get("saludo")
    await ctx.crm.aclose()
