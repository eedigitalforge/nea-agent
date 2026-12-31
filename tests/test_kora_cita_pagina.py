"""Kora: la cita que el cliente aparta en la página (app/cita_pagina.py)."""
from __future__ import annotations

import json
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest

from app import cita_pagina, cita_vieja
from app.followup import FollowupWorker
from app.llm import LlmReply, ToolCall
from app.state import InboundMessage, utcnow
from app.turn import run_turn
from tests.conftest import CRM_URL, IDENTITY, crm_context, make_ctx, make_settings, mock_crm_basics

ENLACE = f"{CRM_URL}/api/bot/enlace"
TARJETA = f"{CRM_URL}/api/bot/tarjeta"
SERVICIOS = f"{CRM_URL}/api/bot/servicios"
TEXTO = "Elige aquí el servicio, el día y la hora que te sirvan."
MENSAJE = (
    "Listo, Andrés. Tu cita quedó agendada para el jueves 7 de enero a las 10:00 a. m.\n\n"
    "✂️ Corte · Q35 · 35 min\n\n¿Así está bien tu cita? Toca el botón y te mando tu tarjeta. Si quieres cambiar algo, escríbeme."
)
CITA = {"id": "bk", "label": "jueves, 7 de enero, 10:00", "startUtc": "2027-01-07T16:00:00Z", "service": "Corte"}


def _herramienta(nombre: str, **args) -> LlmReply:
    return LlmReply(content=None, tool_calls=[ToolCall(id="t1", name=nombre, arguments=args)])


class Caso:
    def __init__(self, respx_mock, *, activa=True, cita=None, ultima=None):
        self.ctx = make_ctx(make_settings(agent_trato="tu"))
        self.cita, self.ultima, self.enviados = cita, ultima, []
        rutas = mock_crm_basics(respx_mock)

        def contexto(_):
            c = crm_context()
            c["booking"] = {"next": self.cita, "lastClosed": None}
            if getattr(self, "nombre", None):
                c["contact"]["ficha"] = {"nombre": self.nombre}
            if activa:
                c["paginaReservas"] = {"ultima": self.ultima}
            return httpx.Response(200, json=c)

        rutas["context"].mock(side_effect=contexto)
        rutas["messages"].mock(
            side_effect=lambda q: (self.enviados.append(json.loads(q.content)["text"]), httpx.Response(200, json={"messageId": "m"}))[1]
        )
        self.enlace = respx_mock.post(ENLACE).mock(return_value=httpx.Response(201, json={"texto": TEXTO}))
        self.tarjeta = respx_mock.post(TARJETA).mock(return_value=httpx.Response(200, json={"texto": "¡Te esperamos!"}))
        respx_mock.get(f"{CRM_URL}/api/bot/availability").mock(
            return_value=httpx.Response(422, json={"error": {"code": "service_required"}, "services": ["Corte", "Cejas"]})
        )
        self.lista = respx_mock.post(SERVICIOS).mock(return_value=httpx.Response(200, json={"servicios": ["Corte"], "barbero": None}))

    def aparta(self):
        self.cita = CITA
        self.ultima = {"mensaje": MENSAJE, "en": utcnow().isoformat()}

    async def escribe(self, texto, *replies, tipo="text"):
        self.ctx.llm.replies = list(replies)
        self.ctx.llm.calls.clear()
        self.n = getattr(self, "n", 0) + 1
        await run_turn(self.ctx, IDENTITY, [InboundMessage(wa_message_id=f"w{self.n}", identity=IDENTITY, type=tipo, text=texto)])

    async def memoria(self):
        conv = await self.ctx.store.get_or_create_conversation(IDENTITY)
        return [m.content for m in await self.ctx.store.recent_messages(conv.id, 100)]


NADA = LlmReply(content="", tool_calls=[])


@pytest.fixture
def sin_estricto(respx_mock):
    respx_mock._assert_all_called = False
    return respx_mock


async def test_hola_manda_el_boton_y_no_la_lista(sin_estricto):
    c = Caso(sin_estricto)
    await c.escribe("Hola", _herramienta("show_services", saludo="¡Hola! Soy Kora. ¿Qué servicio quieres? Toca «Ver servicios» 👇"))
    assert len(c.ctx.llm.calls) == 1
    assert json.loads(c.enlace.calls[0].request.content)["saludo"] == "¡Hola! Soy Kora."
    assert not c.lista.called and c.enviados == []
    assert (await c.memoria())[-1] == f"{TEXTO}\n[Agendar cita]"


async def test_apagada_todo_sigue_igual(sin_estricto):
    c = Caso(sin_estricto, activa=False)
    await c.escribe("Hola", _herramienta("show_services", saludo="¡Hola!"), NADA)
    assert c.lista.called and not c.enlace.called


@pytest.mark.parametrize("texto", ["Quiero un corte mañana", "¿Tienes a las 4?", "Corte el 7 de enero"])
async def test_no_va_a_quien_ya_dijo_cuando(sin_estricto, texto):
    c = Caso(sin_estricto)
    sin_estricto.get(f"{CRM_URL}/api/bot/availability").mock(side_effect=lambda q: httpx.Response(200, json={"slots": []}) if "service" in q.url.params else httpx.Response(422, json={"error": {"code": "service_required"}, "services": ["Corte", "Cejas"]}))
    await c.escribe(texto, _herramienta("show_services"), LlmReply(content="Claro, dime.", tool_calls=[]), LlmReply(content="Claro.", tool_calls=[]))
    assert not c.enlace.called and not c.lista.called


@pytest.mark.parametrize("texto", ["¿Qué servicios tienen?", "¿Cuál es el precio?", "¿Cuánto cobran?"])
async def test_si_pregunta_servicios_van_los_precios_con_el_boton(sin_estricto, texto):
    c = Caso(sin_estricto)
    await c.escribe("Hola", _herramienta("show_services", saludo="¡Hola!"), NADA)
    await c.escribe(texto, _herramienta("show_services"), NADA)
    assert c.enlace.call_count == 2 and not c.lista.called
    assert json.loads(c.enlace.calls[1].request.content)["precios"] is True


@pytest.mark.parametrize("cita", [None, CITA])
async def test_la_lista_vieja_no_sale_nunca(sin_estricto, cita):
    """En vivo (31 dic): al segundo «Hola» le llegó la lista «Ver servicios»."""
    c = Caso(sin_estricto, cita=cita)
    sin_estricto.post(f"{CRM_URL}/api/bot/barberos").mock(return_value=httpx.Response(409, json={"error": {"code": "un_solo_barbero"}}))
    sin_estricto.post(f"{CRM_URL}/api/bot/handoff").mock(return_value=httpx.Response(200, json={"ok": True}))
    for texto in ("Hola", "Hola", "quiero una cita", "para mañana", "a las 3", "¿tienes ahorita?", "¿qué hacen?", "no sé", "otro"):
        for h in ("show_services", "show_barbers", "propose_slots"):
            await c.escribe(texto, _herramienta(h), LlmReply(content="¿Qué servicio quieres: Corte o Cejas?", tool_calls=[]), LlmReply(content="Dime.", tool_calls=[]))
    assert not c.lista.called


async def test_un_dia_sin_servicio_recibe_el_boton(sin_estricto):
    c = Caso(sin_estricto)
    await c.escribe("Quiero una cita para mañana", _herramienta("show_services"), NADA)
    assert c.enlace.call_count == 1 and not c.lista.called


async def test_una_vez_por_pedido_y_otra_si_lo_pide(sin_estricto):
    c = Caso(sin_estricto)
    await c.escribe("Hola", _herramienta("show_services", saludo="¡Hola!"), NADA)
    await c.escribe("mejor por aquí", _herramienta("show_services"), LlmReply(content="¿Qué servicio quieres: Corte o Cejas?", tool_calls=[]))
    assert c.enlace.call_count == 1 and not c.lista.called
    assert c.enviados == ["¿Qué servicio quieres: Corte o Cejas?"]
    assert any("ya le llegó el botón" in str(m["content"]) for m in c.ctx.llm.calls[0]["messages"] if m["role"] == "system")
    await c.escribe("no me abre el link", _herramienta("show_services"), NADA)
    assert c.enlace.call_count == 2


async def test_si_el_boton_no_sale_agenda_por_el_chat(sin_estricto):
    c = Caso(sin_estricto)
    c.enlace.mock(return_value=httpx.Response(502, json={"error": {"code": "meta_error"}}))
    await c.escribe("Hola", _herramienta("show_services", saludo="¡Hola!"), LlmReply(content="¡Hola! ¿Qué servicio quieres: Corte o Cejas?", tool_calls=[]))
    assert not c.lista.called and c.enviados == ["¡Hola! ¿Qué servicio quieres: Corte o Cejas?"]


async def test_se_entera_de_la_cita_en_orden_y_una_sola_vez(sin_estricto):
    c = Caso(sin_estricto)
    await c.escribe("Hola", _herramienta("show_services", saludo="¡Hola!"), NADA)
    c.aparta()
    await c.escribe("gracias", LlmReply(content="¡Con gusto!", tool_calls=[]))
    m = await c.memoria()
    assert m[-3:] == [MENSAJE, "gracias", "¡Con gusto!"]
    await c.escribe("¿dónde queda?", LlmReply(content="En San Pedro.", tool_calls=[]))
    assert (await c.memoria()).count(MENSAJE) == 1
    conv = await c.ctx.store.get_or_create_conversation(IDENTITY)
    assert conv.phase != "descubrimiento"


@pytest.mark.parametrize("texto,tipo", [("Sí, así está bien", "interactive"), ("Confirmado", "interactive"), ("Así está bien", "text"), ("está bien, gracias", "text"), ("Sí", "text"), ("si, confirmo", "text"), ("ok gracias", "text"), ("Claro que sí", "text")])
async def test_confirmado_manda_la_tarjeta_sin_el_modelo(sin_estricto, texto, tipo):
    c = Caso(sin_estricto)
    c.aparta()
    await c.escribe(texto, tipo=tipo)
    assert c.tarjeta.call_count == 1 and c.ctx.llm.calls == [] and c.enviados == []
    assert (await c.memoria())[-1] == "¡Te esperamos!"


@pytest.mark.parametrize("texto", ["¿puedo llevar a mi hijo?", "sí pero más tarde", "no podré ir"])
async def test_lo_que_no_es_un_si_va_al_modelo(sin_estricto, texto):
    c = Caso(sin_estricto)
    c.aparta()
    await c.escribe(texto, LlmReply(content="Dime.", tool_calls=[]))
    assert not c.tarjeta.called


async def test_si_despues_de_otra_pregunta_no_es_confirmar(sin_estricto):
    c = Caso(sin_estricto)
    c.aparta()
    await c.escribe("¿la puedo mover?", LlmReply(content="Claro, ¿para qué día?", tool_calls=[]))
    await c.escribe("sí", LlmReply(content="Dime el día.", tool_calls=[]))
    assert not c.tarjeta.called


async def test_sin_tarjeta_va_en_texto(sin_estricto):
    c = Caso(sin_estricto)
    c.aparta()
    c.tarjeta.mock(return_value=httpx.Response(502, json={"error": {"code": "tarjeta_fallo"}}))
    await c.escribe("Confirmado", tipo="interactive")
    assert len(c.enviados) == 1 and "jueves, 7 de enero, 10:00" in c.enviados[0]


async def test_boton_viejo_sin_cita_va_al_modelo(sin_estricto):
    c = Caso(sin_estricto)
    await c.escribe("Confirmado", LlmReply(content="No veo tu cita, ¿te agendo otra?", tool_calls=[]), tipo="interactive")
    assert not c.tarjeta.called and c.enviados


async def test_quien_aparto_en_la_pagina_no_recibe_el_empujon(sin_estricto):
    c = Caso(sin_estricto)
    await c.escribe("Hola", _herramienta("show_services", saludo="¡Hola!"), NADA)
    conv = await c.ctx.store.get_or_create_conversation(IDENTITY)
    await c.ctx.store.update_conversation(conv.id, followup_due_at=utcnow() - timedelta(minutes=1))
    c.aparta()
    c.ctx.llm.calls.clear()
    await FollowupWorker(c.ctx).tick()
    assert c.enviados == [] and c.ctx.llm.calls == []


def test_si_el_equipo_la_mueve_se_nota():
    m = [SimpleNamespace(role="assistant", content=MENSAJE)]
    assert cita_vieja.desfase(m, {"next": {"label": "jueves, 7 de enero, 10:00 a. m."}}) is None
    movida = cita_vieja.desfase(m, {"next": {"label": "viernes, 8 de enero, 10:00 a. m."}})
    assert movida is not None and movida.que_paso == "movida"


def test_solo_saludo():
    assert cita_pagina.solo_saludo("¡Hola de nuevo, Ana! ¿Con qué barbero quieres? Toca «Elegir» 👇") == "¡Hola de nuevo, Ana!"
    assert cita_pagina.solo_saludo("¡Hola! 👋 Soy Kora, la asistente de El Quetzal.") == "¡Hola! 👋 Soy Kora, la asistente de El Quetzal."
    assert cita_pagina.solo_saludo("¿Qué servicio quieres?") is None


async def _otro_dia(c, *mensajes):
    """Una plática de hace dos días, ya guardada."""
    conv = await c.ctx.store.get_or_create_conversation(IDENTITY)
    for role, texto in mensajes:
        m = await c.ctx.store.add_message(conv.id, role, texto)
        if m is None:
            m = (await c.ctx.store.recent_messages(conv.id, 1))[-1]
        m.created_at -= timedelta(days=2)


async def test_el_que_vuelve_y_saluda_recibe_el_boton(respx_mock):
    """En vivo (31 dic): Eldin ya había platicado; a «Hola» le contestaron sin botón."""
    c = Caso(respx_mock)
    await _otro_dia(c, ("user", "Quiero corte para el viernes"), ("assistant", "¿A qué hora?\n[Agendar cita]"))
    await c.escribe("Hola")
    assert json.loads(c.enlace.calls[0].request.content)["saludo"].startswith("¡Hola de nuevo")
    assert (await c.ctx.store.recent_messages(1, 1))[-1].content == f"{TEXTO}\n{cita_pagina.MARCA_ENLACE}"
    assert c.enviados == [] and c.ctx.llm.calls == []


async def test_conocido_sin_platica_guardada_tambien(respx_mock):
    """Tras empezar de cero no queda historial, pero su nombre sí."""
    c = Caso(respx_mock)
    c.nombre = "Marta Paz"
    await c.escribe("Buenas tardes")
    assert json.loads(c.enlace.calls[0].request.content)["saludo"] == "¡Hola de nuevo, Marta! 👋"
    assert c.ctx.llm.calls == []


@pytest.mark.parametrize("otra", ["Buenas", "Hola", "Buena días", "Hola buenas tardes"])
async def test_saluda_dos_veces_y_recibe_el_boton_otra_vez(respx_mock, otra):
    c = Caso(respx_mock)
    await _otro_dia(c, ("user", "Hola"), ("assistant", "¡Hola!"))
    await c.escribe("Hola")
    await c.escribe(otra)
    assert len(c.enlace.calls) == 2 and not c.lista.called
    assert c.enviados == [] and c.ctx.llm.calls == []


async def test_con_cita_o_a_media_platica_no_se_mete(respx_mock):
    c = Caso(respx_mock, cita=CITA)
    await _otro_dia(c, ("user", "Hola"), ("assistant", "¡Hola!"))
    await c.escribe("Hola", LlmReply(content="Hola, dime.", tool_calls=[]))
    assert not c.enlace.called
    c.cita = None
    await c.escribe("¿cuánto cuesta?", LlmReply(content="Q35.", tool_calls=[]))
    await c.escribe("Hola", LlmReply(content="Dime.", tool_calls=[]))
    assert not c.enlace.called


async def test_lo_que_dijo_otro_dia_no_le_quita_el_boton(respx_mock):
    c = Caso(respx_mock)
    await _otro_dia(c, ("user", "Quiero corte para el viernes a las 4"), ("assistant", "Listo, dime tu nombre"))
    await c.escribe("quiero una cita", LlmReply(content=None, tool_calls=[ToolCall(id="t", name="show_services", arguments={})]))
    assert c.enlace.called
