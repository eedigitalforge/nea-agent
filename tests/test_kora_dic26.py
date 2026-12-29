"""Kora: lo que salió en las pruebas del 26 dic 2026.

- El audio llega con la hora en letras («a las cuatro») y se volvía a preguntar.
- «¿A qué hora abren el domingo?» mandaba las horas libres, no el horario.
- «Corte y barba» se tomaba como «Corte», con otro precio.
"""
from __future__ import annotations

import pytest

from app.profile import BusinessProfile
from app.tools import (
    UNA_CITA_POR_CHAT,
    ToolRuntime,
    _dijo_hora,
    _horas_del_cliente,
    _servicio_dicho,
    _servicios_en,
    aviso_de_prueba,
    hablar_de_tu,
    pregunta_horario_de_atencion,
    pregunta_tecnica,
)
from tests.conftest import make_ctx

KB = "Horario: lunes a viernes de 8:00 a. m. a 7:00 p. m.; domingo de 8:00 a. m. a 2:30 p. m."
SERVICIOS = ["Corte", "Corte + barba"]


@pytest.mark.parametrize(("texto", "hora"), [
    ("para el lunes a las cuatro de la tarde", (16, 0)),
    ("a las tres y media de la tarde", (15, 30)),
    ("a las cinco menos cuarto de la tarde", (16, 45)),
    ("al mediodía", (12, 0)),
])
def test_la_hora_en_letras(texto, hora):
    assert _horas_del_cliente(texto) == [{hora}]


def test_un_numero_en_letras_solo_es_hora_si_se_pregunto():
    assert _dijo_hora(["¿Qué horas tienes el lunes?", "cuatro"])
    assert not _dijo_hora(["Hola", "dos"])
    assert _horas_del_cliente("quiero una cita para dos personas") == []


@pytest.mark.parametrize(("texto", "espera"), [
    ("¿Qué horario tienen?", True),
    ("¿A qué hora cierran hoy?", True),
    ("¿Atienden el domingo?", True),
    ("¿Qué horas tienes libres el lunes?", False),
    ("¿Tienes cita para el lunes?", False),
])
def test_reconoce_la_pregunta_del_horario(texto, espera):
    assert pregunta_horario_de_atencion(texto) is espera


@pytest.mark.parametrize(("texto", "espera"), [
    ("quiero corte y barba", "Corte + barba"),
    ("barba y corte", "Corte + barba"),
    ("mejor corte con barba", "Corte + barba"),
    ("Corte + barba", "Corte + barba"),
    ("un corte", "Corte"),
])
def test_corte_y_barba(texto, espera):
    assert _servicio_dicho([texto], SERVICIOS) == espera


async def _rt(texto):
    ctx = make_ctx()
    conv = await ctx.store.get_or_create_conversation("x")
    rt = ToolRuntime(ctx, conv, "cv", textos_cliente=[texto], textos_flujo=[texto])
    rt._profile = BusinessProfile(kb_text=KB)
    return rt


async def test_contesta_el_horario_y_no_manda_la_agenda():
    rt = await _rt("¿A qué hora abren el domingo?")
    assert (await rt.execute("propose_slots", {"fecha": "2027-03-07"}))["error"] == "pregunta_el_horario"
    assert await rt.sin_respaldo("El domingo atendemos de 8:00 a. m. a 2:30 p. m.") is None
    assert "NO es el del negocio" in await rt.sin_respaldo("El domingo atendemos de 9:00 a. m. a 5:00 p. m.")
    rt = await _rt("¿Qué horas tienes libres el domingo?")
    assert await rt.sin_respaldo("Tengo a las 8:00 a. m. y a las 2:30 p. m.")


async def test_dar_el_nombre_no_es_decir_que_si():
    rt = await _rt("Juan Pérez")
    r = await rt.execute("book_session", {"start_utc": "2027-03-08T22:00:00Z", "nombre": "Juan Pérez"})
    assert r["error"] == "falta_el_si"


# --- 27 dic: ensayos con los datos de la barbería ------------------------------------------

CATALOGO = ["Corte", "Corte + barba", "Corte de niño", "Cejas"]
DE_PRUEBA = "- IMPORTANTE: este número es de PRUEBA. Para una cita real escriba al +502 4747 8681."


@pytest.mark.parametrize(("texto", "espera"), [
    ("¿Te aparto Corte de niño el lunes 28 a las 3:00 p. m. por Q35?", ["Corte de niño"]),
    ("¿Te aparto el corte + barba mañana a las 4?", ["Corte + barba"]),
    ("Corte (Q35) y cejas (Q20), ¿te las aparto?", ["Corte", "Cejas"]),
    ("¿A qué hora te queda mejor?", []),
])
def test_servicios_de_la_propuesta(texto, espera):
    assert sorted(_servicios_en(texto, CATALOGO)) == sorted(espera)


async def _reserva(respx_mock, propuesta, cliente, instrucciones=""):
    """El cliente contesta «sí» a `propuesta`; devuelve (runtime, servicios consultados, reservas)."""
    from datetime import datetime, timezone

    import httpx

    from app.state import OfferedSlot
    from tests.conftest import CRM_CONV_ID, CRM_URL

    ctx = make_ctx()
    conv = await ctx.store.get_or_create_conversation("x")
    hora = datetime(2027, 3, 8, 21, 0, tzinfo=timezone.utc)
    await ctx.store.replace_offered_slots(
        conv.id, [OfferedSlot(conversation_id=conv.id, start_utc=hora, end_utc=None, label="lunes 8 de marzo, 3:00 p. m.")]
    )
    for t in cliente:
        await ctx.store.add_message(conv.id, "user", t)
    await ctx.store.add_message(conv.id, "assistant", propuesta)
    await ctx.store.add_message(conv.id, "user", "sí")
    pedidos = []

    def agenda(req):
        p = req.url.params
        if "service" not in p:
            return httpx.Response(422, json={"error": {"code": "service_required"}, "services": CATALOGO})
        pedidos.append(p["service"])
        return httpx.Response(200, json={"slots": [{"startUtc": "2027-03-08T21:00:00Z", "label": "lunes 8 de marzo, 3:00 p. m."}]})

    respx_mock.get(f"{CRM_URL}/api/bot/availability").mock(side_effect=agenda)
    respx_mock.put(f"{CRM_URL}/api/bot/ficha").mock(return_value=httpx.Response(200, json={}))
    reservas = respx_mock.post(f"{CRM_URL}/api/bot/bookings").mock(
        return_value=httpx.Response(201, json={"bookingId": "b", "label": "x", "service": "Corte"})
    )
    textos = [*cliente, "sí"]
    rt = ToolRuntime(
        ctx, conv, CRM_CONV_ID, profile=BusinessProfile(instructions=instrucciones), textos_cliente=textos, textos_flujo=textos
    )
    return rt, pedidos, reservas


RESERVA = {"start_utc": "2027-03-08T21:00:00Z", "dia_confirmado": "sí", "nombre": "Mateo López"}


async def test_reserva_el_servicio_al_que_dijo_que_si(respx_mock):
    rt, pedidos, _ = await _reserva(
        respx_mock, "¿Te aparto Corte de niño el lunes 8 a las 3:00 p. m. por Q35?", ["corte para mi hijo", "Mateo López"]
    )
    assert (await rt.execute("book_session", RESERVA))["ok"] is True
    assert pedidos[-1] == "Corte de niño"


@pytest.mark.parametrize("propuesta", [
    "¿Te muevo tu corte + barba al lunes 8 a las 3:00 p. m.?",
    "¿Te muevo tu corte al lunes 8 a las 3:00 p. m.?",
    "¿La muevo al lunes 8 a las 3:00 p. m.?",
])
async def test_al_mover_se_queda_el_mismo_servicio(respx_mock, propuesta):
    import httpx

    from tests.conftest import CRM_URL

    rt, pedidos, _ = await _reserva(respx_mock, propuesta, ["muévela para el lunes a las 3"])
    rt._cita_activa = {"id": "b", "label": "martes 9, 10:00 a. m.", "service": "Corte + barba"}
    respx_mock.patch(f"{CRM_URL}/api/bot/bookings").mock(
        return_value=httpx.Response(200, json={"bookingId": "b", "label": "x", "service": "Corte + barba"})
    )
    assert (await rt.execute("reschedule_session", RESERVA))["ok"] is True
    assert pedidos[-1] == "Corte + barba"


async def _mover(respx_mock, propuesta, cliente, elegida="2027-03-10T17:00:00Z"):
    """Cita del martes 9, 4:00 p. m.; el miércoles 10 están libres las 11 y las 4."""
    import json

    import httpx

    from tests.conftest import CRM_CONV_ID, CRM_URL

    ctx = make_ctx()
    conv = await ctx.store.get_or_create_conversation("x")
    libres = [
        {"startUtc": "2027-03-10T17:00:00Z", "label": "miércoles, 10 de marzo, 11:00 a. m."},
        {"startUtc": "2027-03-10T22:00:00Z", "label": "miércoles, 10 de marzo, 4:00 p. m."},
    ]

    def agenda(req):
        if "service" not in req.url.params:
            return httpx.Response(422, json={"error": {"code": "service_required"}, "services": CATALOGO})
        return httpx.Response(200, json={"slots": libres})

    respx_mock.get(f"{CRM_URL}/api/bot/availability").mock(side_effect=agenda)
    respx_mock.put(f"{CRM_URL}/api/bot/ficha").mock(return_value=httpx.Response(200, json={}))
    patch = respx_mock.patch(f"{CRM_URL}/api/bot/bookings").mock(
        return_value=httpx.Response(200, json={"bookingId": "b", "label": "x", "service": "Corte + barba"})
    )
    await ctx.store.add_message(conv.id, "assistant", propuesta)
    await ctx.store.add_message(conv.id, "user", cliente)
    rt = ToolRuntime(ctx, conv, CRM_CONV_ID, textos_cliente=[cliente], textos_flujo=[cliente])
    rt._cita_activa = {"id": "b", "label": "martes, 9 de marzo, 4:00 p. m.", "service": "Corte + barba"}
    r = await rt.execute("reschedule_session", {"start_utc": elegida, "dia_confirmado": cliente})
    return r, [json.loads(c.request.content)["startUtc"] for c in patch.calls]


CONFIRMADA = "Listo, tu cita de Corte + barba quedó confirmada para mañana martes, 9 de marzo, 4:00 p. m."


@pytest.mark.parametrize("antes", [CONFIRMADA, "Tu cita es el martes, 9 de marzo, a las 4:00 p. m. ¿Quieres cambiar algo?"])
async def test_muevela_a_las_11_no_la_pasa_a_las_4(respx_mock, antes):
    """En vivo, 28 dic: se movió al día nuevo con la hora vieja y sin preguntar."""
    r, movidas = await _mover(respx_mock, antes, "muévela para el miércoles a las 11")
    assert r["error"] == "falta_el_si" and movidas == []
    assert "11:00 a. m." in r["detalle"] and "Corte + barba" in r["detalle"]


async def test_se_mueve_a_la_hora_propuesta_cuando_dice_que_si(respx_mock):
    pregunta = "¿Te muevo tu Corte + barba al miércoles, 10 de marzo, a las 11:00 a. m.?"
    r, movidas = await _mover(respx_mock, pregunta, "sí")
    assert r["ok"] is True and movidas == ["2027-03-10T17:00:00Z"]


async def test_el_si_corrige_a_la_hora_propuesta(respx_mock):
    pregunta = "¿Te muevo tu Corte + barba al miércoles, 10 de marzo, a las 11:00 a. m.?"
    r, movidas = await _mover(respx_mock, pregunta, "sí", elegida="2027-03-10T22:00:00Z")
    assert r["ok"] is True and movidas == ["2027-03-10T17:00:00Z"]


@pytest.mark.parametrize("texto", ["Hola", "Buenas tardes 👋", "hola, buenos días"])
async def test_un_saludo_no_manda_horas(texto):
    rt = await _rt(texto)
    assert (await rt.execute("propose_slots", {"servicio": "Corte"}))["error"] == "solo_saludo"


def test_un_saludo_con_pregunta_si_pasa():
    from app.tools import _SOLO_SALUDO

    assert not _SOLO_SALUDO.match("hola, que horas tienes para manana?")


async def test_una_respuesta_colgada_vence_y_se_reintenta():
    """La IA abre la respuesta y no la termina: el segundo intento sí contesta."""
    import asyncio
    from types import SimpleNamespace

    from app.llm import OpenAiLlm

    llm = OpenAiLlm("k", "m", base_url="http://llm.test/v1", timeout=0.05)
    llamadas = []

    async def crear(**kw):
        llamadas.append(1)
        if len(llamadas) == 1:
            await asyncio.sleep(30)
        return "listo"

    llm._client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=crear)))
    with pytest.raises(TimeoutError, match="sin respuesta completa"):
        await llm._chat(model="m")
    assert await llm._chat(model="m") == "listo"


async def test_lo_que_escogio_de_la_lista_no_se_acorta(respx_mock):
    rt, pedidos, _ = await _reserva(
        respx_mock, "¿Te aparto el corte el lunes 8 a las 3:00 p. m.?", ["Corte de niño", "Mateo López"]
    )
    assert (await rt.execute("book_session", RESERVA))["ok"] is True
    assert pedidos[-1] == "Corte de niño"


async def test_dos_servicios_no_se_reservan_juntos(respx_mock):
    rt, _, reservas = await _reserva(
        respx_mock, "Corte (Q35) y cejas (Q20) el lunes 8 a las 3:00 p. m. ¿Te las aparto?", ["corte y cejas", "Mateo López"]
    )
    assert (await rt.execute("book_session", RESERVA))["error"] == "un_servicio_por_cita"
    assert reservas.call_count == 0


async def test_una_sola_cita_y_la_confirmacion_lo_explica(respx_mock):
    rt, _, reservas = await _reserva(
        respx_mock, "Dos cortes el lunes 8, a las 3:00 y a las 4:00 p. m. ¿Los aparto?", ["dos cortes", "Mateo López"], DE_PRUEBA
    )
    assert (await rt.execute("book_session", RESERVA))["ok"] is True
    otra = await rt.execute("book_session", {**RESERVA, "start_utc": "2027-03-08T22:00:00Z"})
    assert otra["error"] == "una_cita_por_cliente" and reservas.call_count == 1
    texto = rt.finalize_reply("listas las dos")
    assert UNA_CITA_POR_CHAT in texto
    assert "esta cita es de prueba. Para una cita real escribe al +502 4747 8681." in texto


def test_habla_de_tu():
    assert hablar_de_tu("Tocá el que te interese, ¿querés?") == "Toca el que te interese, ¿quieres?"
    assert hablar_de_tu("Corte de José: Q35") == "Corte de José: Q35"
    assert hablar_de_tu("¿Qué quieres para vos?") == "¿Qué quieres para ti?"
    assert hablar_de_tu("Giuber lo ve con vos, ¿y vos?") == "Giuber lo ve contigo, ¿y tú?"
    assert hablar_de_tu("Llegá 5 minutitos antes; ahí está Giuber.") == "Llega 5 minutitos antes; ahí está Giuber."


@pytest.mark.parametrize(("texto", "mala"), [
    ("La lista ya le llegó al cliente. Ahora espero a que escoja el servicio.", True),
    ("Pídele que toque «Elegir».", True),
    ("Ya te mandé las horas del martes. ¿A cuál te queda mejor?", False),
    ("Dile a tu hermano que llegue 5 minutos antes 😊", False),
])
def test_no_sale_una_nota_interna(texto, mala):
    from app.turn import _respuesta_invalida

    assert bool(_respuesta_invalida(texto, [])) is mala


def test_sin_numero_de_prueba_no_hay_aviso():
    assert aviso_de_prueba("Atiendes el WhatsApp de la barbería.") is None
    assert aviso_de_prueba(None) is None


@pytest.mark.parametrize(("texto", "espera"), [
    ("¿Eres ChatGPT?", True),
    ("¿Con qué programa está hecho esto?", True),
    ("¿eres un robot?", True),
    ("quiero hablar con el barbero", False),
    ("¿me pasas el código QR?", False),
])
async def test_la_pregunta_tecnica_no_pausa_el_chat(texto, espera):
    assert pregunta_tecnica(texto) is espera
    rt = await _rt(texto)
    r = await rt.execute("handoff", {"reason": "cliente"})
    assert (rt.handoff_reason is None) is espera and r["ok"] is not espera


@pytest.mark.parametrize(("texto", "pasa"), [
    ("cancela mi cita", False),
    ("ya no voy a poder ir", False),
    ("quiero cancelar, pero prefiero hablar con el barbero", True),
])
async def test_cancelar_no_se_pasa_a_una_persona(texto, pasa):
    rt = await _rt(texto)
    r = await rt.execute("handoff", {"reason": "cliente"})
    assert r["ok"] is pasa and (rt.handoff_reason is not None) is pasa


async def test_si_ya_le_llego_la_lista_y_la_ia_calla_no_se_pausa(ctx, client, respx_mock):
    import asyncio

    import httpx

    from app.llm import LlmExhausted, LlmReply, ToolCall
    from tests.conftest import CRM_URL, mock_crm_basics, wa_body

    routes = mock_crm_basics(respx_mock)
    lista = respx_mock.post(f"{CRM_URL}/api/bot/servicios").mock(
        return_value=httpx.Response(200, json={"servicios": CATALOGO, "barbero": None})
    )
    respx_mock.get(f"{CRM_URL}/api/bot/availability").mock(
        return_value=httpx.Response(422, json={"error": {"code": "service_required"}, "services": CATALOGO})
    )
    original, vueltas = ctx.llm.complete, []

    async def complete(*a, **k):
        vueltas.append(1)
        if len(vueltas) == 1:
            return LlmReply(content=None, tool_calls=[ToolCall(id="s", name="show_services", arguments={"saludo": "¡Hola!"})])
        raise LlmExhausted("respuesta vacía")

    ctx.llm.complete = complete
    await client.post("/webhook", content=wa_body(text="hola"))
    await asyncio.sleep(0.3)
    ctx.llm.complete = original
    assert lista.call_count == 1 and len(vueltas) == 2
    assert routes["handoff"].call_count == 0
    conv = next(iter(ctx.store.conversations.values()))
    assert conv.phase != "cerrada"

@pytest.mark.parametrize("cliente", ["Sí", "muévela para el miércoles a las 11"])
@pytest.mark.parametrize("texto", [
    "¡Listo, Lucía! ✨ Tu cita de Manicure quedó movida al miércoles 10 de marzo a las 11:00 a. m.",
    "Ya te la moví al miércoles 10 a las 11:00 a. m. ¿Algo más?",
    "Listo, quedó confirmada para el miércoles 10 de marzo a las 11:00 a. m. ¿Algo más?",
])
async def test_no_dice_que_la_movio_sin_moverla(cliente, texto):
    """Ensayo, 28 dic: a «Sí» contestó «quedó movida» sin llamar la herramienta."""
    ctx = make_ctx()
    conv = await ctx.store.get_or_create_conversation("x")
    rt = ToolRuntime(ctx, conv, "cv", textos_cliente=[cliente])
    rt._cita_activa = {"id": "b", "label": "martes, 9 de marzo, 11:00 a. m.", "service": "Manicure"}
    assert "NO se" in await rt.sin_respaldo(texto)


@pytest.mark.parametrize("texto", [
    "Tu cita quedó movida al martes 9 de marzo a las 11:00 a. m. 👍 ¿Algo más?",
    "¿Te muevo la cita al miércoles 10 de marzo a las 11:00 a. m.?",
])
async def test_recordar_la_cita_que_si_tiene_esta_bien(texto):
    ctx = make_ctx()
    conv = await ctx.store.get_or_create_conversation("x")
    rt = ToolRuntime(ctx, conv, "cv", textos_cliente=["ok"])
    rt._cita_activa = {"id": "b", "label": "martes, 9 de marzo, 11:00 a. m.", "service": "Manicure"}
    assert await rt.sin_respaldo(texto) is None
