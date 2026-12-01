"""Kora: lo que el cliente ya dijo no se le vuelve a preguntar.

En vivo (1 dic 2026): «Qué horas tienes disponibles el jueves» → Kora preguntó
el servicio → «Corte clásico» → tarjetas → «Elegir a José» → le mandó OTRA VEZ
la lista de servicios de José → «Corte clásico» → «¿Para qué día?» (ya había
dicho el jueves). Y la lista de horas salió de todos los barberos, no de José.
"""
from __future__ import annotations

import json
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

import httpx

from app.tools import ToolRuntime, _barbero_elegido, _dia_dicho
from tests.conftest import CRM_CONV_ID, CRM_URL, IDENTITY, make_ctx

AVAILABILITY = f"{CRM_URL}/api/bot/availability"
SERVICIOS = f"{CRM_URL}/api/bot/servicios"
MENSAJES = f"{CRM_URL}/api/bot/messages"
CDMX = ZoneInfo("America/Mexico_City")
MARTES = datetime(2027, 3, 2, 18, 0, tzinfo=timezone.utc)  # martes 12:00 CDMX
CATALOGO = ["Corte clásico", "Corte + barba", "Arreglo de barba"]


def test_lee_el_dia_que_ya_dijo():
    assert _dia_dicho(["Qué horas tienes disponibles el jueves", "Corte clásico"], CDMX, MARTES) == "2027-03-04"
    assert _dia_dicho(["Para mañana"], CDMX, MARTES) == "2027-03-03"
    assert _dia_dicho(["pasado mañana"], CDMX, MARTES) == "2027-03-04"
    assert _dia_dicho(["hoy en la tarde"], CDMX, MARTES) == "2027-03-02"
    assert _dia_dicho(["El miércoles en la mañana"], CDMX, MARTES) == "2027-03-03"
    # «en la mañana» es la franja, no el día; y «qué días» pregunta, no escoge.
    assert _dia_dicho(["en la mañana porfa"], CDMX, MARTES) is None
    assert _dia_dicho(["el jueves", "qué días tenés?"], CDMX, MARTES) is None
    assert _dia_dicho(["el jueves o el viernes"], CDMX, MARTES) is None


def test_lee_el_barbero_que_toco():
    assert _barbero_elegido(["Corte", "Elegir a José", "Corte clásico"]) == "José"
    assert _barbero_elegido(["Corte", "mañana"]) is None


def _crudo(dia: str, hhmm: str) -> dict[str, str]:
    local = datetime.fromisoformat(f"{dia}T{hhmm}:00").replace(tzinfo=CDMX)
    utc = local.astimezone(timezone.utc)
    return {"startUtc": utc.strftime("%Y-%m-%dT%H:%M:00.000Z"), "label": f"{dia}, {hhmm}", "dayIso": dia}


def _agenda(request: httpx.Request) -> httpx.Response:
    params = request.url.params
    if "service" not in params:
        return httpx.Response(422, json={"error": {"code": "service_required"}, "services": CATALOGO})
    dia = params.get("date")
    return httpx.Response(
        200,
        json={
            "slots": [_crudo(dia, h) for h in ["09:00", "09:30"]],
            "query": {"date": dia, "status": "available"},
            "service": {"name": params["service"], "price": "GTQ 50"},
            "resource": params.get("resource"),
        },
    )


async def test_tras_elegir_barbero_no_repite_servicios_ni_el_dia(respx_mock):
    ctx = make_ctx()
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    rt = ToolRuntime(
        ctx, conv, CRM_CONV_ID,
        textos_cliente=["/cliente", "Qué horas tienes disponibles el jueves", "Corte clásico", "Elegir a José"],
    )
    agenda = respx_mock.get(AVAILABILITY).mock(side_effect=_agenda)
    servicios = respx_mock.post(SERVICIOS).mock(return_value=httpx.Response(200, json={"servicios": CATALOGO}))
    envio = respx_mock.post(MENSAJES).mock(return_value=httpx.Response(200, json={"messageId": "m"}))

    result = await rt.execute("show_services", {"recurso": "José"})

    assert servicios.call_count == 0
    params = agenda.calls[-1].request.url.params
    assert params["service"] == "Corte clásico" and params["resource"] == "José"
    assert date.fromisoformat(params["date"]).weekday() == 3  # jueves
    assert result["lista_enviada"] is True
    assert "· con José" in json.loads(envio.calls[0].request.content)["text"]
    assert "NO le mandes la lista de servicios" in result["nota"]
    await ctx.crm.aclose()


async def test_sin_servicio_previo_si_manda_la_lista_del_barbero(respx_mock):
    ctx = make_ctx()
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    rt = ToolRuntime(ctx, conv, CRM_CONV_ID, textos_cliente=["hola", "Elegir a José"])
    respx_mock.get(AVAILABILITY).mock(side_effect=_agenda)
    servicios = respx_mock.post(SERVICIOS).mock(
        return_value=httpx.Response(200, json={"servicios": CATALOGO, "barbero": "José"})
    )
    result = await rt.execute("show_services", {"recurso": "José"})
    assert servicios.call_count == 1 and result["ok"] is True
    await ctx.crm.aclose()


async def test_si_el_modelo_olvida_al_barbero_se_consulta_con_el(respx_mock):
    ctx = make_ctx()
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    rt = ToolRuntime(
        ctx, conv, CRM_CONV_ID,
        textos_cliente=["Corte clásico", "Elegir a José", "Corte clásico", "Para el jueves"],
    )
    agenda = respx_mock.get(AVAILABILITY).mock(side_effect=_agenda)
    respx_mock.post(MENSAJES).mock(return_value=httpx.Response(200, json={"messageId": "m"}))
    await rt.execute("propose_slots", {"servicio": "Corte clásico", "fecha": "2027-03-04"})
    assert agenda.calls[-1].request.url.params["resource"] == "José"
    await ctx.crm.aclose()


async def test_dos_precios_a_mano_no_salen():
    ctx = make_ctx()
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    rt = ToolRuntime(ctx, conv, CRM_CONV_ID)
    texto = "¡Hola de nuevo! ¿Qué servicio querés: corte clásico (GTQ 50) o corte + barba (GTQ 80)?"
    assert "show_services" in await rt.sin_respaldo(texto)
    await ctx.crm.aclose()


# El dueño (1 dic): «si pregunta la hora dale la hora y luego los servicios
# para que luego de eso seleccione el servicio y luego el barbero».
BARBEROS = f"{CRM_URL}/api/bot/barberos"


def _rt(ctx, conv, textos):
    return ToolRuntime(ctx, conv, CRM_CONV_ID, textos_cliente=textos)


async def test_pregunta_horas_le_llegan_solo_las_horas(respx_mock):
    ctx = make_ctx()
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    rt = _rt(ctx, conv, ["Qué horas tenés el viernes"])
    agenda = respx_mock.get(AVAILABILITY).mock(side_effect=_agenda)
    barberos = respx_mock.post(BARBEROS).mock(return_value=httpx.Response(200, json={}))
    servicios = respx_mock.post(SERVICIOS).mock(return_value=httpx.Response(200, json={"servicios": CATALOGO}))
    envio = respx_mock.post(MENSAJES).mock(return_value=httpx.Response(200, json={"messageId": "m"}))

    # Aunque el modelo quiera mandar tarjetas, primero van las horas.
    result = await rt.execute("show_barbers", {"saludo": "¡Hola de nuevo!"})

    assert barberos.call_count == 0
    params = agenda.calls[-1].request.url.params
    assert date.fromisoformat(params["date"]).weekday() == 4  # viernes
    assert "resource" not in params
    texto = json.loads(envio.calls[0].request.content)["text"]
    assert " 9:00   9:30" in texto and "· con" not in texto
    # El menú todavía no: primero escoge la hora.
    assert servicios.call_count == 0
    assert result["horas_primero"] and result["lista_enviada"]
    assert "a qué hora le queda mejor" in result["instrucciones"]
    assert "NO le mandes servicios" in result["instrucciones"]
    await ctx.crm.aclose()


async def test_pregunta_horas_sin_dia_le_pregunta_el_dia(respx_mock):
    ctx = make_ctx()
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    rt = _rt(ctx, conv, ["Qué horas tenés?"])
    respx_mock.get(AVAILABILITY).mock(side_effect=_agenda)
    envio = respx_mock.post(MENSAJES).mock(return_value=httpx.Response(200, json={"messageId": "m"}))
    result = await rt.execute("show_services", {})
    assert result["pregunta_el_dia"] is True
    assert envio.call_count == 0
    await ctx.crm.aclose()


async def test_dice_la_hora_y_ahora_si_le_llega_el_menu(respx_mock):
    ctx = make_ctx()
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    rt = _rt(ctx, conv, ["Qué horas tenés el viernes", "a las 9:30"])
    respx_mock.get(AVAILABILITY).mock(side_effect=_agenda)
    servicios = respx_mock.post(SERVICIOS).mock(return_value=httpx.Response(200, json={"servicios": CATALOGO}))
    envio = respx_mock.post(MENSAJES).mock(return_value=httpx.Response(200, json={"messageId": "m"}))
    # El modelo manda el menú como le dijeron; el sistema revisa la hora antes.
    result = await rt.execute("show_services", {})
    assert envio.call_count == 0  # la lista de horas no se repite
    assert servicios.call_count == 1
    assert not json.loads(servicios.calls[0].request.content).get("recurso")
    assert result["hora_libre"] is True and result["menu_enviado"] is True
    assert "show_barbers con servicio" in result["instrucciones"]
    await ctx.crm.aclose()


async def test_hora_ocupada_no_pasa_al_menu(respx_mock):
    ctx = make_ctx()
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    rt = _rt(ctx, conv, ["Qué horas tenés el viernes", "a las 11"])
    respx_mock.get(AVAILABILITY).mock(side_effect=_agenda)
    servicios = respx_mock.post(SERVICIOS).mock(return_value=httpx.Response(200, json={"servicios": CATALOGO}))
    result = await rt.execute("propose_slots", {})
    assert servicios.call_count == 0
    assert result["hora_libre"] is False and "NO está libre" in result["instrucciones"]
    await ctx.crm.aclose()


async def test_con_el_barbero_la_hora_pedida_ocupada_se_dice(respx_mock):
    ctx = make_ctx()
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    rt = _rt(ctx, conv, ["Qué horas tenés el viernes", "a las 11", "Corte clásico", "Elegir a José"])
    respx_mock.get(AVAILABILITY).mock(side_effect=_agenda)
    envio = respx_mock.post(MENSAJES).mock(return_value=httpx.Response(200, json={"messageId": "m"}))
    result = await rt.execute("show_services", {"recurso": "José"})
    assert result["lista_enviada"] is True and envio.call_count == 1
    assert "«a las 11»" in result["instrucciones"] and "NO está libre" in result["instrucciones"]
    await ctx.crm.aclose()


async def test_la_hora_que_ya_dijo_no_se_le_vuelve_a_preguntar(respx_mock):
    ctx = make_ctx()
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    rt = _rt(ctx, conv, ["Qué horas tenés el viernes", "a las 9:30", "Corte clásico", "Elegir a José"])
    agenda = respx_mock.get(AVAILABILITY).mock(side_effect=_agenda)
    servicios = respx_mock.post(SERVICIOS).mock(return_value=httpx.Response(200, json={"servicios": CATALOGO}))
    envio = respx_mock.post(MENSAJES).mock(return_value=httpx.Response(200, json={"messageId": "m"}))
    result = await rt.execute("show_services", {"recurso": "José"})
    assert servicios.call_count == 0 and envio.call_count == 0
    params = agenda.calls[-1].request.url.params
    assert params["service"] == "Corte clásico" and params["resource"] == "José"
    assert result["hora_ya_pedida"] == "a las 9:30"
    assert "pídele el «sí» de una" in result["instrucciones"]
    await ctx.crm.aclose()


def test_cancelar_corta_la_hora_de_la_cita_anterior():
    from app.state import OfferedSlot
    from app.tools import _hora_ya_pedida

    local = datetime(2027, 3, 5, 15, 0, tzinfo=CDMX)
    slot = OfferedSlot(conversation_id=1, start_utc=local.astimezone(timezone.utc), end_utc=None, label="x")
    assert _hora_ya_pedida(["3 de la tarde", "Si", "Cancelá mi cita", "Elegir a José"], [slot], CDMX) is None
    assert _hora_ya_pedida(["3 de la tarde", "Corte", "Elegir a José"], [slot], CDMX)[1] is slot


def test_un_1_tras_ver_horarios_es_la_1():
    """En vivo (1 dic, 20:18): «1» → «¿Te referís a la 1:00 p. m.?» → «Si» → … lista otra vez."""
    from app.state import OfferedSlot
    from app.tools import _dijo_hora, _hora_ya_pedida

    local = datetime(2027, 3, 5, 13, 0, tzinfo=CDMX)
    slot = OfferedSlot(conversation_id=1, start_utc=local.astimezone(timezone.utc), end_utc=None, label="x")
    assert _dijo_hora(["Qué horas tienes para el viernes", "1"])
    assert not _dijo_hora(["hola", "1"])  # sin ver horarios, un 1 no se adivina
    textos = ["Qué horas tienes para el viernes", "1", "Si", "Corte clásico", "Elegir a José"]
    assert _hora_ya_pedida(textos, [slot], CDMX) == ("1", slot)


async def test_reserva_con_el_servicio_que_escogio_no_el_de_referencia(respx_mock):
    """En vivo (1 dic, 18:50): escogió Corte + barba y se reservó Corte clásico."""
    from app.state import OfferedSlot

    ctx = make_ctx()
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    inicio = datetime(2027, 3, 5, 9, 30, tzinfo=CDMX).astimezone(timezone.utc)
    # La oferta guardada es la de referencia (horas primero).
    await ctx.store.replace_offered_slots(
        conv.id, [OfferedSlot(conversation_id=conv.id, start_utc=inicio, end_utc=None, label="viernes 5, 9:30 a. m.")]
    )
    rt = ToolRuntime(
        ctx, conv, CRM_CONV_ID,
        textos_cliente=["Qué horas tenés el viernes", "a las 9:30", "Corte + barba", "Elegir a José", "Si"],
        nombre_guardado="Eldin Arita",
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
    assert params["service"] == "Corte + barba" and params["resource"] == "José"
    assert params["date"] == "2027-03-05"
    assert reserva.call_count == 1
    await ctx.crm.aclose()


async def test_si_con_lo_escogido_la_hora_no_esta_no_reserva(respx_mock):
    from app.state import OfferedSlot

    ctx = make_ctx()
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    inicio = datetime(2027, 3, 5, 11, 0, tzinfo=CDMX).astimezone(timezone.utc)
    await ctx.store.replace_offered_slots(
        conv.id, [OfferedSlot(conversation_id=conv.id, start_utc=inicio, end_utc=None, label="viernes 5, 11:00 a. m.")]
    )
    rt = ToolRuntime(
        ctx, conv, CRM_CONV_ID,
        textos_cliente=["a las 11", "Corte + barba", "Elegir a José", "Si"],
        nombre_guardado="Eldin Arita",
    )
    respx_mock.get(AVAILABILITY).mock(side_effect=_agenda)
    reserva = respx_mock.post(f"{CRM_URL}/api/bot/bookings").mock(return_value=httpx.Response(201, json={}))
    result = await rt.execute(
        "book_session", {"start_utc": inicio.isoformat(), "dia_confirmado": "Si", "nombre": "Eldin Arita"}
    )
    assert result["ok"] is False and result["error"] == "hora_no_libre"
    assert "Corte + barba con José" in result["detalle"]
    assert reserva.call_count == 0
    await ctx.crm.aclose()


async def test_pide_cancelar_no_salen_tarjetas(respx_mock):
    """En vivo (1 dic, 19:45): «Cancela mi cita» → tarjetas de barberos."""
    ctx = make_ctx()
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    rt = _rt(ctx, conv, ["Cancela mi cita"])
    barberos = respx_mock.post(BARBEROS).mock(return_value=httpx.Response(200, json={}))
    result = await rt.execute("show_barbers", {"saludo": "¡Hola de nuevo!"})
    assert result["error"] == "pidio_cancelar" and barberos.call_count == 0
    assert "cancel_booking" in result["detalle"]
    await ctx.crm.aclose()


async def test_una_cita_por_cliente(respx_mock):
    ctx = make_ctx()
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    rt = ToolRuntime(
        ctx, conv, CRM_CONV_ID, textos_cliente=["Si"], nombre_guardado="Eldin Arita",
        cita_activa={"label": "sábado 5 a las 1:00 pm", "startUtc": "2026-12-05T19:00:00Z"},
    )
    reserva = respx_mock.post(f"{CRM_URL}/api/bot/bookings").mock(return_value=httpx.Response(201, json={}))
    result = await rt.execute(
        "book_session", {"start_utc": "2026-12-04T15:00:00Z", "dia_confirmado": "Si", "nombre": "Eldin Arita"}
    )
    assert result["error"] == "ya_tiene_cita" and "sábado 5" in result["detalle"]
    assert "reschedule_session" in result["detalle"] and reserva.call_count == 0
    await ctx.crm.aclose()


async def test_un_solo_barbero_no_hay_tarjetas(respx_mock):
    """La barbería del tío: un solo barbero, sin tarjetas ni «¿con quién?»."""
    ctx = make_ctx()
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    rt = _rt(ctx, conv, ["Qué horas tenés el viernes", "a las 9:30", "Corte clásico"])
    respx_mock.post(BARBEROS).mock(
        return_value=httpx.Response(409, json={"error": {"code": "un_solo_barbero"}, "recurso": "Don Beto"})
    )
    agenda = respx_mock.get(AVAILABILITY).mock(side_effect=_agenda)
    envio = respx_mock.post(MENSAJES).mock(return_value=httpx.Response(200, json={"messageId": "m"}))
    result = await rt.execute("show_barbers", {"servicio": "Corte clásico"})
    params = agenda.calls[-1].request.url.params
    assert params["service"] == "Corte clásico" and "resource" not in params
    assert result["hora_ya_pedida"] == "a las 9:30" and envio.call_count == 0
    assert "Hay un solo barbero" in result["nota"]
    await ctx.crm.aclose()


async def test_un_solo_barbero_cliente_que_vuelve_ve_el_menu(respx_mock):
    ctx = make_ctx()
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    rt = _rt(ctx, conv, ["hola"])
    respx_mock.post(BARBEROS).mock(
        return_value=httpx.Response(409, json={"error": {"code": "un_solo_barbero"}, "recurso": "Don Beto"})
    )
    servicios = respx_mock.post(SERVICIOS).mock(return_value=httpx.Response(200, json={"servicios": CATALOGO}))
    result = await rt.execute("show_barbers", {"saludo": "¡Hola de nuevo! ¿Con qué barbero querés?"})
    assert servicios.call_count == 1 and result["menu"] is True
    assert not json.loads(servicios.calls[0].request.content).get("saludo")  # hablaba de barberos
    await ctx.crm.aclose()
