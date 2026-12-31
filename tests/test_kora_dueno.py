"""Kora — modo dueño: resumen al saludar, bloquear por chat y avisos de citas."""
from __future__ import annotations

import json
from datetime import timedelta

import httpx
import pytest

from app import dueno
from app.llm import LlmReply, ToolCall
from app.state import utcnow
from tests.conftest import CRM_CONV_ID, CRM_URL, make_ctx, make_settings

AGENDA = f"{CRM_URL}/api/bot/dueno/agenda"
BLOQUEOS = f"{CRM_URL}/api/bot/dueno/bloqueos"
MENSAJES = f"{CRM_URL}/api/bot/messages"
DUENO = "50255551234"

DATA = {
    "desde": "2026-12-01",
    "hasta": "2026-12-01",
    "hoy": "2026-12-01",
    "citas": [
        {"fecha": "2026-12-01", "hora": "15:00", "estado": "agendada", "cliente": "Ana López", "servicio": "Corte clásico", "barbero": None},
        {"fecha": "2026-12-01", "hora": "09:00", "estado": "agendada", "cliente": "Juan Pérez", "servicio": "Corte + barba", "barbero": None},
        {"fecha": "2026-12-01", "hora": "11:00", "estado": "cancelada", "cliente": "Luis Rey", "servicio": "Arreglo de barba", "barbero": None},
    ],
    "bloqueos": [{"fecha": "2026-12-01", "hora": "14:00", "duracionMin": 60, "barbero": None}],
}


def test_saludos_si_pedidos_no():
    for t in ["hola", "Hola!", "Buenos días ☀️", "buenas tardes Kora", "ola", "Buen día"]:
        assert dueno.es_saludo(t), t
    for t in ["hola, no voy a estar el martes", "agenda de mañana", "¿qué tengo el sábado?", ""]:
        assert not dueno.es_saludo(t), t


def test_es_dueno_solo_con_la_lista():
    assert dueno.es_dueno(make_settings(owner_wa_ids=DUENO), DUENO)
    assert not dueno.es_dueno(make_settings(owner_wa_ids=DUENO), "50299998888")
    assert not dueno.es_dueno(make_settings(owner_wa_ids=""), DUENO)


def test_resumen_del_dia():
    texto = dueno.resumen(DATA)
    assert texto.splitlines()[0] == "📅 *Hoy martes 1 de diciembre*"
    assert "✅ 9:00 a. m. — Juan Pérez · Corte + barba" in texto
    assert "✅ 3:00 p. m. — Ana López · Corte clásico" in texto
    assert texto.index("9:00 a. m.") < texto.index("3:00 p. m.")
    assert "❌ Canceló: 11:00 a. m. — Luis Rey · Arreglo de barba" in texto
    assert "🚫 Bloqueado de 2:00 p. m. a 3:00 p. m." in texto
    assert "Total: 2 citas." in texto


def test_dia_sin_citas():
    texto = dueno.resumen({"desde": "2026-12-02", "hasta": "2026-12-02", "hoy": "2026-12-01", "citas": [], "bloqueos": []})
    assert texto == "📅 *Mañana miércoles 2 de diciembre*\nSin citas por ahora."


@pytest.fixture
async def ctx_dueno():
    ctx = make_ctx(make_settings(owner_wa_ids=DUENO))
    conv = await ctx.store.get_or_create_conversation(DUENO)
    yield ctx, conv
    await ctx.crm.aclose()


async def _enviar_falso(enviados):
    async def enviar(ctx, conv_id, crm_conv_id, texto):
        enviados.append(texto)
        return True

    return enviar


async def test_al_saludar_manda_la_agenda_de_hoy(ctx_dueno, respx_mock):
    ctx, conv = ctx_dueno
    ruta = respx_mock.get(AGENDA).mock(return_value=httpx.Response(200, json=DATA))
    enviados: list[str] = []
    await dueno.turno_dueno(ctx, conv, CRM_CONV_ID, "Buenos días", await _enviar_falso(enviados))
    assert ruta.call_count == 1
    assert ctx.llm.calls == []  # el resumen no lo redacta el modelo
    assert "Esta es tu agenda" in enviados[0] and "Juan Pérez" in enviados[0]
    assert "no voy a estar el martes de 2 a 3" in enviados[0]


async def test_bloquea_por_chat(ctx_dueno, respx_mock):
    ctx, conv = ctx_dueno
    await ctx.store.add_message(conv.id, "user", "no voy a estar el martes de 2 a 3")
    ctx.llm.replies = [
        LlmReply(content=None, tool_calls=[ToolCall(id="b", name="bloquear_horario", arguments={"fecha": "2027-03-02", "desde": "14:00", "hasta": "15:00"})]),
        LlmReply(content="Listo, ya lo bloqueé."),
    ]
    ruta = respx_mock.post(BLOQUEOS).mock(
        return_value=httpx.Response(
            201,
            json={
                "bloqueado": {"fecha": "2027-03-02", "desde": "14:00", "hasta": "15:00", "barbero": None},
                "citasEnEseHorario": [{"hora": "14:00", "cliente": "Ana López", "servicio": "Corte clásico", "barbero": None}],
            },
        )
    )
    enviados: list[str] = []
    await dueno.turno_dueno(ctx, conv, CRM_CONV_ID, "no voy a estar el martes de 2 a 3", await _enviar_falso(enviados))
    cuerpo = json.loads(ruta.calls[0].request.content)
    assert cuerpo["fecha"] == "2027-03-02" and cuerpo["desde"] == "14:00" and cuerpo["hasta"] == "15:00"
    assert cuerpo["recurso"] is None
    texto = enviados[0]
    assert "bloqueé el" in texto and "de 2:00 p. m. a 3:00 p. m. 🚫" in texto and "p. m.." not in texto
    assert "ya había 1 cita en ese horario (no la cancelé)" in texto
    assert "• 2:00 p. m. — Ana López · Corte clásico" in texto


async def test_desbloquea(ctx_dueno, respx_mock):
    ctx, conv = ctx_dueno
    ctx.llm.replies = [
        LlmReply(content=None, tool_calls=[ToolCall(id="d", name="desbloquear_horario", arguments={"fecha": "2027-03-02"})]),
        LlmReply(content="ok"),
    ]
    ruta = respx_mock.delete(BLOQUEOS).mock(return_value=httpx.Response(200, json={"quitados": 1}))
    enviados: list[str] = []
    await dueno.turno_dueno(ctx, conv, CRM_CONV_ID, "ya voy a estar el martes", await _enviar_falso(enviados))
    assert ruta.call_count == 1
    assert "quité el bloqueo" in enviados[0] and "(todo el día)" in enviados[0]


class _Runtime:
    def __init__(self, **kw):
        self.booking_confirmation = kw.get("booking_confirmation")
        self.cancelacion = kw.get("cancelacion")
        self.nombre_reservado = kw.get("nombre_reservado")


def test_textos_de_aviso():
    nueva = dueno.texto_de_aviso(
        _Runtime(booking_confirmation={"label": "miércoles 2 de diciembre, 5:00 p. m. con José", "service": "Afeitado con navaja"}, nombre_reservado="Eldin Arita"),
        None,
    )
    assert nueva == "📅 *Nueva cita*\nEldin Arita · Afeitado con navaja\nmiércoles 2 de diciembre, 5:00 p. m. con José"
    movida = dueno.texto_de_aviso(_Runtime(booking_confirmation={"label": "jueves 3", "movida": True}), "Ana")
    assert movida.startswith("🔁 *Cita movida*\nAna")
    cancel = dueno.texto_de_aviso(_Runtime(cancelacion="lunes 30 de noviembre, 10:00 a. m."), "Luis")
    assert cancel == "❌ *Cita cancelada*\nLuis\nEra: lunes 30 de noviembre, 10:00 a. m.\nEse horario ya quedó libre."
    assert dueno.texto_de_aviso(_Runtime(), "x") is None


async def test_aviso_solo_con_la_ventana_abierta(respx_mock):
    ctx = make_ctx(make_settings(owner_wa_ids=DUENO))
    ruta = respx_mock.post(MENSAJES).mock(return_value=httpx.Response(200, json={"ok": True}))
    conv = await ctx.store.get_or_create_conversation(DUENO)
    # Nunca escribió: no se puede avisar gratis.
    await dueno.avisar_al_dueno(ctx, "📅 *Nueva cita*")
    assert ruta.call_count == 0
    # Escribió hace 1 h: sí.
    await ctx.store.update_conversation(conv.id, crm_conversation_id="cv_dueno", last_inbound_at=utcnow() - timedelta(hours=1))
    await dueno.avisar_al_dueno(ctx, "📅 *Nueva cita*")
    assert ruta.call_count == 1
    assert json.loads(ruta.calls[0].request.content)["conversationId"] == "cv_dueno"
    # Hace 25 h: ventana cerrada, no se manda (sería una plantilla pagada).
    await ctx.store.update_conversation(conv.id, last_inbound_at=utcnow() - timedelta(hours=25))
    await dueno.avisar_al_dueno(ctx, "📅 *Nueva cita*")
    assert ruta.call_count == 1
    await ctx.crm.aclose()


async def test_turno_completo_del_dueno_no_lo_atiende_como_cliente(respx_mock):
    from app.state import InboundMessage
    from app.turn import run_turn
    from tests.conftest import IDENTITY, mock_crm_basics

    ctx = make_ctx(make_settings(owner_wa_ids=IDENTITY))
    rutas = mock_crm_basics(respx_mock)
    agenda = respx_mock.get(AGENDA).mock(return_value=httpx.Response(200, json=DATA))
    await run_turn(ctx, IDENTITY, [InboundMessage(wa_message_id="d-1", identity=IDENTITY, type="text", text="Buenos días")])
    assert agenda.call_count == 1
    assert ctx.llm.calls == []
    enviado = json.loads(rutas["messages"].calls[-1].request.content)["text"]
    assert "Esta es tu agenda" in enviado and "Juan Pérez" in enviado
    assert rutas["ficha"].call_count == 0  # el dueño no es un lead
    await ctx.crm.aclose()


async def test_un_cliente_cancela_y_el_dueno_se_entera(respx_mock):
    from app.state import InboundMessage
    from app.turn import run_turn
    from tests.conftest import IDENTITY, mock_crm_basics

    ctx = make_ctx(make_settings(owner_wa_ids=DUENO))
    rutas = mock_crm_basics(respx_mock)
    duenoconv = await ctx.store.get_or_create_conversation(DUENO)
    await ctx.store.update_conversation(duenoconv.id, crm_conversation_id="cv_dueno", last_inbound_at=utcnow() - timedelta(hours=2))
    respx_mock.delete(f"{CRM_URL}/api/bot/bookings").mock(
        return_value=httpx.Response(200, json={"ok": True, "label": "lunes 30 de noviembre, 10:00 a. m.", "minutosAntes": 900})
    )
    ctx.llm.replies = [
        LlmReply(content=None, tool_calls=[ToolCall(id="c", name="cancel_booking", arguments={"confirmacion": "cancelala"})]),
        LlmReply(content="Listo, tu cita del lunes 30 a las 10:00 a. m. quedó cancelada. ¿Te agendo otro día?"),
    ]
    await run_turn(ctx, IDENTITY, [InboundMessage(wa_message_id="c-1", identity=IDENTITY, type="text", text="cancelala")])
    cuerpos = [json.loads(c.request.content) for c in rutas["messages"].calls]
    al_dueno = [b for b in cuerpos if b["conversationId"] == "cv_dueno"]
    assert len(al_dueno) == 1
    assert al_dueno[0]["text"].startswith("❌ *Cita cancelada*")
    assert "lunes 30 de noviembre, 10:00 a. m." in al_dueno[0]["text"]
    await ctx.crm.aclose()


async def test_el_dueno_prueba_como_cliente_y_vuelve(respx_mock):
    from app.state import InboundMessage
    from app.turn import run_turn
    from tests.conftest import IDENTITY, mock_crm_basics

    ctx = make_ctx(make_settings(owner_wa_ids=IDENTITY))
    rutas = mock_crm_basics(respx_mock)
    respx_mock.get(AGENDA).mock(return_value=httpx.Response(200, json=DATA))

    def ultimo():
        return json.loads(rutas["messages"].calls[-1].request.content)["text"]

    await run_turn(ctx, IDENTITY, [InboundMessage(wa_message_id="m-1", identity=IDENTITY, type="text", text="/cliente")])
    assert ultimo().startswith("🧪 Modo cliente")
    # Ya en modo cliente, el «hola» lo contesta la Kora de los clientes (el modelo).
    await run_turn(ctx, IDENTITY, [InboundMessage(wa_message_id="m-2", identity=IDENTITY, type="text", text="hola")])
    assert len(ctx.llm.calls) >= 1
    assert "Esta es tu agenda" not in ultimo()
    await run_turn(ctx, IDENTITY, [InboundMessage(wa_message_id="m-3", identity=IDENTITY, type="text", text="/dueno")])
    assert ultimo().startswith("👔 Modo dueño")
    llamadas = len(ctx.llm.calls)
    await run_turn(ctx, IDENTITY, [InboundMessage(wa_message_id="m-4", identity=IDENTITY, type="text", text="hola")])
    assert "Esta es tu agenda" in ultimo()
    assert len(ctx.llm.calls) == llamadas
    await ctx.crm.aclose()


def test_un_cliente_normal_no_cambia_de_modo():
    ctx = make_ctx(make_settings(owner_wa_ids=DUENO))
    # cambiar_modo solo se llama para dueños; aun así no rompe con otro texto.
    assert dueno.cambiar_modo(ctx, DUENO, "hola") is None


def test_el_dia_en_una_frase():
    assert dueno.el_dia("2027-03-02", "2027-03-01") == "mañana martes 2 de marzo"
    assert dueno.el_dia("2027-03-01", "2027-03-01") == "hoy lunes 1 de marzo"
    assert dueno.el_dia("2027-03-05", "2027-03-01") == "el viernes 5 de marzo"


def test_detecta_cuando_dice_que_lo_hizo():
    assert dueno.dice_que_lo_hizo("Perfecto, quité el bloqueo del miércoles 2 de diciembre. ✅ Quedó todo disponible ese día.")
    assert dueno.dice_que_lo_hizo("Listo, ya quedó bloqueado el martes")
    assert not dueno.dice_que_lo_hizo("¿Querés que bloquee todo el martes o solo de 2 a 3?")
    assert not dueno.dice_que_lo_hizo("¿Qué día no vas a estar?")


async def test_si_dice_que_desbloqueo_sin_herramienta_se_corrige(ctx_dueno, respx_mock):
    ctx, conv = ctx_dueno
    await ctx.store.add_message(conv.id, "user", "Si voy a estar el miércoles")
    ctx.llm.replies = [
        LlmReply(content="Perfecto, quité el bloqueo del miércoles. ✅"),  # mentira: no llamó nada
        LlmReply(content=None, tool_calls=[ToolCall(id="d", name="desbloquear_horario", arguments={"fecha": "2027-03-03"})]),
        LlmReply(content="ok"),
    ]
    ruta = respx_mock.delete(BLOQUEOS).mock(return_value=httpx.Response(200, json={"quitados": 1}))
    enviados: list[str] = []
    await dueno.turno_dueno(ctx, conv, CRM_CONV_ID, "Si voy a estar el miércoles", await _enviar_falso(enviados))
    assert ruta.call_count == 1
    assert enviados[0].startswith("Listo, quité el bloqueo del miércoles 3 de marzo (todo el día) ✅")
    assert "Ya se puede agendar ahí." in enviados[0]


async def test_si_insiste_sin_herramienta_no_miente(ctx_dueno, respx_mock):
    ctx, conv = ctx_dueno
    ctx.llm.replies = [
        LlmReply(content="Listo, quité el bloqueo."),
        LlmReply(content="Ya quedó libre, tranquilo."),
    ]
    enviados: list[str] = []
    await dueno.turno_dueno(ctx, conv, CRM_CONV_ID, "ya voy a estar", await _enviar_falso(enviados))
    assert enviados == [dueno.en_su_trato(ctx, dueno.SIN_HACER)]


async def test_el_modo_cliente_sobrevive_un_redeploy():
    """En vivo (1 dic, 20:25): tras un redeploy, «Cancela mi cita» cayó en modo dueño."""
    from app.state import BotMessage

    ctx = make_ctx(make_settings(owner_wa_ids=DUENO))
    conv = await ctx.store.get_or_create_conversation(DUENO)
    await ctx.store.add_message(conv.id, "user", "/cliente")
    await ctx.store.add_message(conv.id, "user", "Qué horas tenés el viernes")
    ctx.modo_cliente.clear()  # «redeploy»: la memoria se pierde
    assert await dueno.modo_cliente_vigente(ctx, DUENO, conv.id) is True

    await ctx.store.add_message(conv.id, "user", "/dueño")
    assert await dueno.modo_cliente_vigente(ctx, DUENO, conv.id) is False

    # Un /cliente de hace más de 12 horas ya no cuenta: el «buenos días» da la agenda.
    otra = await ctx.store.get_or_create_conversation("50255550000")
    viejo = BotMessage(id=999, conversation_id=otra.id, role="user", content="/cliente",
                       created_at=utcnow() - timedelta(hours=13))
    ctx.store.messages.append(viejo)
    assert await dueno.modo_cliente_vigente(ctx, "50255550000", otra.id) is False
    await ctx.crm.aclose()
