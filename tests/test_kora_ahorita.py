"""Kora: aceptar al cliente «ahorita» y apuntar a quien entra sin cita (31 dic)."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app import dueno
from app.llm import LlmReply, ToolCall
from app.state import InboundMessage, OfferedSlot
from app.tools import prefiere_mas_tarde, quiere_ahorita
from app.turn import run_turn
from tests.conftest import CRM_CONV_ID, CRM_URL, IDENTITY, crm_context, make_ctx, make_settings, mock_crm_basics

LLEGADAS = f"{CRM_URL}/api/bot/dueno/llegadas"


def _h(herramienta: str, **args) -> LlmReply:
    return LlmReply(content=None, tool_calls=[ToolCall(id="t1", name=herramienta, arguments=args)])


def _dice(texto: str) -> LlmReply:
    return LlmReply(content=texto, tool_calls=[])


@pytest.mark.parametrize("textos", [
    ["¿Tienes espacio ahorita?"], ["Hola", "¿está libre?"], ["¿me atienden ahora mismo?"], ["puedo llegar ya mismo"],
    ["¿tienes ahorita?", "Corte", "Eldin Arita"], ["¿estás desocupado?"], ["hoy, ahorita si se puede"],
])
def test_quiere_ahorita(textos):
    assert quiere_ahorita(textos)


@pytest.mark.parametrize("textos", [
    ["Hola"], ["Quiero un corte mañana"], ["ahorita no puedo, mañana sí"], ["ahorita no puedo"], ["por ahora no"],
    ["¿tienes ahorita?", "mejor más tarde"], ["¿tienes ahorita?", "a las 5"], ["¿tienes ahorita?", "mejor el lunes"],
    ["¿está libre el viernes?"], ["¿tienes para hoy?"], ["¿está libre mañana?"], [], None,
])
def test_no_quiere_ahorita(textos):
    assert not quiere_ahorita(textos)


def test_mejor_mas_tarde():
    assert prefiere_mas_tarde(["¿tienes ahorita?", "mejor más tarde"])
    assert not prefiere_mas_tarde(["mejor más tarde"])
    assert not prefiere_mas_tarde(["Corte mañana", "mejor más tarde"])


class Caso:
    """Corte: hay lugar en 5 minutos (o hasta dentro de 40, si `ocupado`)."""

    def __init__(self, respx_mock, *, activa=True, ocupado=False):
        respx_mock._assert_all_called = False
        self.ctx = make_ctx(make_settings(agent_trato="tu", agent_timezone="Etc/GMT+6"))
        self.enviados: list[str] = []
        self.consultas: list[dict] = []
        self.ocupado, self.minutos = ocupado, 5
        rutas = mock_crm_basics(respx_mock)
        c = crm_context()
        c["paginaReservas"] = {"ultima": None}
        c["contact"]["ficha"] = {"nombre": "Eldin Arita"}
        if activa:
            c["agendaAhorita"] = True
        rutas["context"].mock(return_value=httpx.Response(200, json=c))
        rutas["messages"].mock(side_effect=lambda q: (self.enviados.append(json.loads(q.content)["text"]), httpx.Response(200, json={"messageId": "m"}))[1])
        self.enlace = respx_mock.post(f"{CRM_URL}/api/bot/enlace").mock(return_value=httpx.Response(201, json={"texto": "Elige aquí."}))
        self.lista = respx_mock.post(f"{CRM_URL}/api/bot/servicios").mock(return_value=httpx.Response(200, json={"servicios": ["Corte"], "barbero": None}))
        self.cita = respx_mock.post(f"{CRM_URL}/api/bot/bookings").mock(return_value=httpx.Response(201, json={"bookingId": "bk", "label": "hoy", "service": "Corte", "instructions": "Llega 5 minutos antes.", "location": {"ubicacion": "San Pedro Número 2", "mapsUrl": "https://maps.test/x"}}))
        self.tarjeta = respx_mock.post(f"{CRM_URL}/api/bot/tarjeta").mock(return_value=httpx.Response(200, json={"texto": "¡Te esperamos!"}))
        respx_mock.get(f"{CRM_URL}/api/bot/availability").mock(side_effect=self._agenda)

    def _agenda(self, q):
        p = dict(q.url.params)
        if p.get("limit") == "12":
            self.consultas.append(p)
        if "service" not in p:
            return httpx.Response(422, json={"error": {"code": "service_required"}, "services": ["Corte", "Cejas"]})
        tz = timezone(timedelta(hours=-6))
        base = datetime.now(tz).replace(second=0, microsecond=0)
        horas = [base + timedelta(minutes=40 if self.ocupado else self.minutos), base + timedelta(minutes=95)]
        if p.get("conservar"):
            horas.insert(0, datetime.fromisoformat(p["conservar"].replace("Z", "+00:00")).astimezone(tz))
        slots = [{"startUtc": h.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:00.000Z"), "label": f"hoy, {h.hour % 12 or 12}:{h:%M} {'a. m.' if h.hour < 12 else 'p. m.'}"} for h in horas]
        return httpx.Response(200, json={
            "slots": slots, "query": {"date": p.get("date"), "status": "available"},
            "service": {"name": p["service"], "price": "GTQ 35"}, "ahorita": None if self.ocupado else slots[0]["startUtc"],
        })

    async def escribe(self, texto, *replies):
        self.ctx.llm.replies = list(replies)
        self.ctx.llm.calls.clear()
        self.n = getattr(self, "n", 0) + 1
        await run_turn(self.ctx, IDENTITY, [InboundMessage(wa_message_id=f"w{self.n}", identity=IDENTITY, type="text", text=texto)])

    def resultado(self) -> dict:
        return json.loads(next(m["content"] for m in reversed(self.ctx.llm.calls[-1]["messages"]) if m["role"] == "tool"))


async def test_ahorita_ofrece_una_hora_sin_lista_ni_boton(respx_mock):
    c = Caso(respx_mock)
    await c.escribe("¿Tienes espacio ahorita para un corte?", _h("propose_slots", servicio="Corte"), _dice("Sí hay lugar ahorita."))
    r = c.resultado()
    assert r["hay_lugar_ahorita"] is True and len(r["slots"]) == 1 and "SÍ hay lugar ahorita" in r["instrucciones"]
    assert c.enviados == ["Sí hay lugar ahorita."] and not c.enlace.called
    assert any("AHORITA MISMO" in str(m["content"]) for m in c.ctx.llm.calls[0]["messages"] if m["role"] == "system")


async def test_si_esta_ocupado_da_la_siguiente_libre(respx_mock):
    c = Caso(respx_mock, ocupado=True)
    await c.escribe("¿Me atiendes ahora? es un corte", _h("propose_slots", servicio="Corte"), _dice("Ahorita no."))
    r = c.resultado()
    assert r["hay_lugar_ahorita"] is False and "Ahorita NO se puede" in r["instrucciones"] and len(r["slots"]) == 1


async def test_sin_servicio_primero_lo_escoge(respx_mock):
    c = Caso(respx_mock)
    await c.escribe("¿Estás libre ahorita?", _h("propose_slots"), _dice("¿Qué servicio quieres: Corte o Cejas?"))
    assert c.resultado()["servicios_validos"] == ["Corte", "Cejas"]
    assert not c.lista.called and not c.enlace.called and c.enviados == ["¿Qué servicio quieres: Corte o Cejas?"]


@pytest.mark.parametrize("args", [{"servicio": "Corte"}, {}])
async def test_con_cita_ofrece_moverla_desde_el_principio(respx_mock, args):
    """En vivo (31 dic): le ofreció la hora y al «sí» le dijo que ya tenía cita."""
    c = Caso(respx_mock)
    ctx = crm_context()
    ctx["agendaAhorita"], ctx["paginaReservas"] = True, {"ultima": None}
    ctx["contact"]["ficha"] = {"nombre": "Luis Díaz"}
    ctx["booking"] = {"next": {"id": "bk", "label": "lunes, 4 de enero, 14:00", "service": "Corte"}, "lastClosed": None}
    respx_mock.get(f"{CRM_URL}/api/bot/context").mock(return_value=httpx.Response(200, json=ctx))
    await c.escribe("¿Me atiendes ahorita?", _h("propose_slots", **args), _dice("¿Te la paso para hoy?"))
    r = c.resultado()
    assert r["hay_lugar_ahorita"] is True and "2:00 p. m." in r["ya_tiene_cita"]
    assert "reschedule_session" in r["instrucciones"] and "NUNCA book_session" in r["instrucciones"]


async def test_no_dice_que_quedo_ni_escribe_botones_sin_mover_nada(respx_mock):
    """Ensayo (31 dic): al «sí» contestó «Tu hora quedó: …» y «[Agendar cita]», sin mover la cita."""
    c = Caso(respx_mock)
    ctx = crm_context()
    ctx["agendaAhorita"], ctx["paginaReservas"] = True, {"ultima": None}
    ctx["booking"] = {"next": {"id": "bk", "label": "lunes, 4 de enero, 14:00", "service": "Corte"}, "lastClosed": None}
    respx_mock.get(f"{CRM_URL}/api/bot/context").mock(return_value=httpx.Response(200, json=ctx))
    await c.escribe("sí", _dice("Perfecto. Tu hora quedó: miércoles 6 de enero, 10:00 a. m."), _dice("¿Te la muevo?"))
    assert c.enviados == ["¿Te la muevo?"]
    c.enviados.clear()
    await c.escribe("dale", _dice("Solo elige aquí.\n[Agendar cita]"), _dice("¿A qué hora la quieres?"))
    assert c.enviados == ["¿A qué hora la quieres?"]


async def _ofrecida(c, hace):
    """Le había ofrecido una hora que empezó hace `hace` minutos."""
    tz = timezone(timedelta(hours=-6))
    t = (datetime.now(tz) - timedelta(minutes=hace)).replace(second=0, microsecond=0)
    hora = f"{t.hour % 12 or 12}:{t:%M} {'a. m.' if t.hour < 12 else 'p. m.'}"
    conv = await c.ctx.store.get_or_create_conversation(IDENTITY)
    await c.ctx.store.replace_offered_slots(conv.id, [OfferedSlot(conversation_id=conv.id, start_utc=t.astimezone(timezone.utc), end_utc=None, label=f"hoy, {hora}")])
    await c.ctx.store.add_message(conv.id, "user", "¿Tienes espacio ahorita para un corte?")
    await c.ctx.store.add_message(conv.id, "assistant", f"Sí hay a las {hora}. ¿Te lo aparto?")
    return t.astimezone(timezone.utc), hora


@pytest.mark.parametrize("texto", ["¿Tienes espacio ahorita para un corte?", "¿entonces qué hora era?"])
async def test_no_repite_una_hora_que_ya_paso(respx_mock, texto):
    """En vivo (31 dic): a las 2:36 le volvió a ofrecer las 2:25 sin consultar."""
    c = Caso(respx_mock)
    _, vieja = await _ofrecida(c, 11)
    await c.escribe(texto, _dice(f"Sí hay, a las {vieja} ¿Te lo aparto?"), _h("propose_slots", servicio="Corte"), _dice("¿Te aparto la nueva?"))
    assert c.enviados == ["¿Te aparto la nueva?"] and len(c.consultas) == 1


async def test_si_acepta_tarde_no_aparta_en_el_pasado(respx_mock):
    c = Caso(respx_mock)
    inicio, _ = await _ofrecida(c, 11)
    await c.escribe("sí", _h("book_session", start_utc=inicio.strftime("%Y-%m-%dT%H:%M:%SZ"), dia_confirmado="sí", nombre="Eldin Arita"), _dice("Esa ya pasó, ¿te sirve la siguiente?"))
    assert not c.cita.called and "YA PASÓ" in c.resultado()["detalle"]


async def test_no_dice_apartado_si_no_guardo_nada(respx_mock):
    """Ensayo (31 dic): dio su nombre y le dijo «Queda apartado», sin cita guardada."""
    c = Caso(respx_mock)
    _, hora = await _ofrecida(c, -5)
    await c.escribe("Eldin Arita", _dice(f"¡Listo, Eldin! Queda apartado: Corte hoy a las {hora}, son Q35."), _dice(f"¿Te aparto el Corte hoy a las {hora}?"))
    assert c.enviados == [f"¿Te aparto el Corte hoy a las {hora}?"]


async def test_al_mover_no_le_cambia_la_hora_que_acepto(respx_mock):
    """Ensayo (31 dic): «ya tienes la del 4 de enero, ¿te la paso para hoy a las 2:45?» → «Si» → le ofreció las 2:50."""
    c = Caso(respx_mock)
    ctx = crm_context()
    ctx["agendaAhorita"], ctx["paginaReservas"] = True, {"ultima": None}
    ctx["booking"] = {"next": {"id": "bk", "label": "lunes, 4 de enero, 14:00", "service": "Corte"}, "lastClosed": None}
    respx_mock.get(f"{CRM_URL}/api/bot/context").mock(return_value=httpx.Response(200, json=ctx))
    inicio, hora = await _ofrecida(c, -4)
    conv = await c.ctx.store.get_or_create_conversation(IDENTITY)
    await c.ctx.store.add_message(conv.id, "assistant", f"Ya tienes tu cita del lunes 4 de enero a las 2:00 p. m. ¿Te la paso para hoy a las {hora}?")
    await c.escribe("Si", _h("propose_slots", servicio="Corte"), _dice(f"¿Paso tu cita del lunes 4 de enero a las 2:00 p. m. para hoy a las {hora}?"))
    assert c.resultado()["slots"][0]["start_utc"][:16] == inicio.strftime("%Y-%m-%dT%H:%M") and c.consultas == []
    assert len(c.enviados) == 1


@pytest.mark.parametrize("falla", [False, True])
async def test_la_cita_por_el_chat_tambien_lleva_su_imagen(respx_mock, falla):
    c = Caso(respx_mock)
    if falla:
        c.tarjeta.mock(return_value=httpx.Response(502, json={"error": {"code": "tarjeta_fallo"}}))
    inicio, hora = await _ofrecida(c, -4)
    await c.escribe("sí", _h("book_session", start_utc=inicio.strftime("%Y-%m-%dT%H:%M:%SZ"), dia_confirmado="sí", nombre="Eldin Arita"), _dice("Listo."))
    assert c.cita.called and c.tarjeta.call_count == 1
    pie = json.loads(c.tarjeta.calls[0].request.content)["pie"]
    assert "Llega 5 minutos antes" in pie and "📍 San Pedro Número 2\nhttps://maps.test/x" in pie
    assert "Listo" not in pie and "quedó" not in pie
    # Un solo mensaje: la imagen o, si no salió, el texto completo.
    assert len(c.enviados) == (1 if falla else 0)
    conv = await c.ctx.store.get_or_create_conversation(IDENTITY)
    assert "quedó confirmada" in (await c.ctx.store.recent_messages(conv.id, 1))[-1].content


async def test_sin_cita_hecha_no_hay_imagen(respx_mock):
    c = Caso(respx_mock)
    await c.escribe("¿Tienes espacio ahorita para un corte?", _h("propose_slots", servicio="Corte"), _dice("Sí hay lugar ahorita."))
    assert not c.tarjeta.called


async def test_apagado_no_cambia_nada(respx_mock):
    c = Caso(respx_mock, activa=False)
    await c.escribe("¿Tienes espacio ahorita para un corte?", _h("propose_slots", servicio="Corte"), _dice("Dime."))
    assert c.enlace.called


async def test_al_decir_que_si_no_le_cambia_la_hora(respx_mock):
    """Contesta minutos después: consultar otra vez daría otra hora y perdería la que aceptó."""
    c = Caso(respx_mock)
    await c.escribe("¿Tienes espacio ahorita para un corte?", _h("propose_slots", servicio="Corte"), _dice("listo"))
    ofrecido = c.resultado()["slots"][0]["start_utc"]
    hora = c.resultado()["hora"]
    conv = await c.ctx.store.get_or_create_conversation(IDENTITY)
    await c.ctx.store.add_message(conv.id, "assistant", f"Sí hay lugar ahorita. ¿Te aparto el Corte hoy a las {hora}? Son Q35.")
    c.minutos, antes = 10, len(c.consultas)
    await c.escribe("sí", _h("propose_slots", servicio="Corte"), _h("book_session", start_utc=ofrecido, dia_confirmado="sí", nombre="Eldin Arita"), _dice("Listo."))
    # Solo se vuelve a consultar para reservar, y diciendo qué hora aceptó.
    assert [x["conservar"][:16] for x in c.consultas[antes:]] == [ofrecido[:16]]
    assert json.loads(c.cita.calls[0].request.content)["startUtc"][:16] == ofrecido[:16]


# --- El dueño apunta a quien entra sin cita ------------------------------------


async def _dueno(respx_mock, texto, *replies, llegadas=True):
    ctx = make_ctx(make_settings(owner_wa_ids=IDENTITY, agent_trato="tu"))
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    await ctx.store.add_message(conv.id, "user", texto)
    ctx.llm.replies = list(replies)
    enviados: list[str] = []

    async def enviar(_c, _i, _k, t):
        enviados.append(t)
        return True

    await dueno.turno_dueno(ctx, conv, CRM_CONV_ID, texto, enviar, llegadas=llegadas)
    return ctx, enviados


async def test_apunta_a_quien_entro(respx_mock):
    ruta = respx_mock.post(LLEGADAS).mock(return_value=httpx.Response(201, json={
        "llegada": {"servicio": "Corte + barba", "precio": "Q70", "nombre": None, "hora": "14:15", "termina": "15:15"},
        "choca": [{"hora": "15:00", "cliente": "Ana Paz", "servicio": "Corte"}],
    }))
    _, enviados = await _dueno(respx_mock, "entró alguien, corte más barba", _h("apuntar_llegada", servicio="corte más barba"), _dice("ok"))
    assert json.loads(ruta.calls[0].request.content) == {"servicio": "corte más barba", "hora": None, "nombre": None}
    assert enviados == [
        "Listo, lo apunté ✅\n💈 Corte + barba · Q70\nDe 2:15 p. m. a 3:15 p. m. En ese rato no le doy cita a nadie más.\n"
        "\n⚠️ Ojo: a las 3:00 p. m. tienes cita con Ana Paz · Corte. No la moví."
    ]


async def test_sin_servicio_le_pregunta(respx_mock):
    respx_mock.post(LLEGADAS).mock(return_value=httpx.Response(422, json={"error": {"code": "falta_servicio", "message": "x"}, "servicios": ["Corte", "Cejas"]}))
    ctx, enviados = await _dueno(respx_mock, "entró alguien", _h("apuntar_llegada"), _dice("¿Qué se va a hacer: Corte o Cejas?"))
    assert enviados == ["¿Qué se va a hacer: Corte o Cejas?"]
    assert "servicios_validos" in str(ctx.llm.calls[1]["messages"][-1]["content"])


async def test_no_dice_que_lo_apunto_sin_hacerlo(respx_mock):
    _, enviados = await _dueno(respx_mock, "entró alguien, corte", _dice("Listo, lo apunté."), _dice("Ya quedó anotado."))
    assert enviados[0].startswith("No pude hacer ese cambio")


async def test_lo_quita_y_avisa_si_ya_habia_alguien(respx_mock):
    respx_mock.delete(LLEGADAS).mock(return_value=httpx.Response(200, json={"quitada": {"hora": "14:15", "servicio": "Corte", "nombre": None}}))
    _, enviados = await _dueno(respx_mock, "me equivoqué", _h("quitar_llegada"), _dice("ok"))
    assert "quité a quien entró a las 2:15 p. m." in enviados[0] and "ya quedó libre" in enviados[0]
    respx_mock.post(LLEGADAS).mock(return_value=httpx.Response(409, json={"error": {"code": "ya_hay_cita", "message": "x"}, "cita": {"hora": "14:00", "cliente": "Ana Paz"}}))
    _, enviados = await _dueno(respx_mock, "entró alguien a las 2", _h("apuntar_llegada", servicio="Corte", hora="14:00"), _dice("ok"))
    assert "A las 2:00 p. m. ya tienes apuntado a Ana Paz" in enviados[0]


async def test_corregirse_manda_un_solo_aviso(respx_mock):
    def apunta(q):
        b = json.loads(q.content)
        return httpx.Response(201, json={"llegada": {"servicio": "Corte", "precio": "Q35", "nombre": b["nombre"], "hora": "14:10", "termina": "14:45"}, "choca": []})

    respx_mock.post(LLEGADAS).mock(side_effect=apunta)
    respx_mock.delete(LLEGADAS).mock(return_value=httpx.Response(200, json={"quitada": {"hora": "14:10", "servicio": "Corte + barba", "nombre": None}}))
    quita, pone = _h("quitar_llegada", hora="14:10"), _h("apuntar_llegada", servicio="corte", hora="14:10", nombre="Corte")
    _, enviados = await _dueno(respx_mock, "me equivoqué, fue solo corte", quita, pone, quita, pone, _dice("ok"))
    assert enviados == ["Listo, lo cambié ✅\n💈 Corte · Q35\nDe 2:10 p. m. a 2:45 p. m. En ese rato no le doy cita a nadie más."]


async def test_entraron_dos_se_avisan_los_dos(respx_mock):
    ll = [{"servicio": s, "precio": "Q35", "nombre": None, "hora": h, "termina": t} for s, h, t in (("Corte", "14:10", "14:45"), ("Cejas", "14:45", "15:00"))]
    respx_mock.post(LLEGADAS).mock(side_effect=[httpx.Response(201, json={"llegada": x, "choca": []}) for x in ll])
    _, enviados = await _dueno(respx_mock, "entraron dos", _h("apuntar_llegada", servicio="corte"), _h("apuntar_llegada", servicio="cejas", hora="14:45"), _dice("ok"))
    assert enviados[0].count("lo apunté ✅") == 2


async def test_apagado_el_dueno_no_ve_esas_ordenes(respx_mock):
    ctx, _ = await _dueno(respx_mock, "¿qué tengo mañana?", _dice("¿De qué día?"), llegadas=False)
    nombres = [t["function"]["name"] for t in ctx.llm.calls[0]["tools"]]
    assert "apuntar_llegada" not in nombres and "SIN cita" not in ctx.llm.calls[0]["messages"][0]["content"]
