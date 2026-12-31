"""Kora: «que todos empiecen de cero la primera vez que escriban» (Eldin, 31 dic)."""
from __future__ import annotations

import json
from datetime import timedelta

import httpx
import pytest

from app.llm import LlmReply
from app.state import InboundMessage, utcnow
from app.turn import run_turn
from tests.conftest import CRM_URL, IDENTITY, crm_context, make_ctx, make_settings, mock_crm_basics


class Caso:
    def __init__(self, respx_mock, *, desde, pausado=False):
        respx_mock._assert_all_called = False
        self.ctx = make_ctx(make_settings(reinicio_desde=desde))
        self.pausado, self.enviados, self.resets, self.n = pausado, [], [], 0
        rutas = mock_crm_basics(respx_mock)

        def contexto(_):
            c = crm_context()
            c["conversation"]["aiEnabled"] = not self.pausado
            return httpx.Response(200, json=c)

        def reinicia(q):
            self.resets.append(json.loads(q.content))
            self.pausado = False
            return httpx.Response(200, json={"ok": True})

        rutas["context"].mock(side_effect=contexto)
        rutas["messages"].mock(side_effect=lambda q: (self.enviados.append(json.loads(q.content)["text"]), httpx.Response(200, json={"messageId": "m"}))[1])
        self.ruta = respx_mock.post(f"{CRM_URL}/api/bot/reset").mock(side_effect=reinicia)

    async def viejo(self, **campos):
        conv = await self.ctx.store.get_or_create_conversation(IDENTITY)
        conv.created_at = utcnow() - timedelta(days=9)
        await self.ctx.store.update_conversation(conv.id, last_inbound_at=utcnow() - timedelta(days=3), **campos)
        await self.ctx.store.add_message(conv.id, "user", "lo de antes")
        await self.ctx.store.add_message(conv.id, "assistant", "respuesta de antes")
        return conv

    async def escribe(self, texto):
        self.n += 1
        self.enviados.clear()
        self.ctx.llm.replies = [LlmReply(content=f"Respuesta {self.n}", tool_calls=[])]
        await run_turn(self.ctx, IDENTITY, [InboundMessage(wa_message_id=f"w{self.n}", identity=IDENTITY, type="text", text=texto)])


def _hace(minutos):
    return (utcnow() - timedelta(minutes=minutos)).isoformat()


async def test_el_chat_en_pausa_vuelve_a_contestar_y_olvida_lo_viejo(respx_mock):
    c = Caso(respx_mock, desde=_hace(5), pausado=True)
    await c.viejo()
    await c.escribe("Hola")
    assert c.enviados == ["Respuesta 1"]
    assert [r.get("suave") for r in c.resets] == [True]
    visto = json.dumps(c.ctx.llm.calls[0]["messages"], ensure_ascii=False)
    assert "lo de antes" not in visto and "respuesta de antes" not in visto


async def test_solo_una_vez_y_despues_la_pausa_se_respeta(respx_mock):
    c = Caso(respx_mock, desde=_hace(5))
    await c.viejo()
    await c.escribe("Hola")
    await c.escribe("quiero un corte")
    assert len(c.resets) == 1 and c.enviados == ["Respuesta 2"]
    c.pausado = True  # el dueño contestó él mismo
    await c.escribe("gracias")
    assert len(c.resets) == 1 and c.enviados == []


async def test_el_que_se_habia_quedado_callado_tambien(respx_mock):
    c = Caso(respx_mock, desde=_hace(5))
    await c.viejo(stalled_at=utcnow() - timedelta(minutes=30))
    await c.escribe("ok")
    assert c.enviados == ["Respuesta 1"]


async def test_un_chat_que_nacio_despues_no_se_toca(respx_mock):
    """El dueño le escribió primero a alguien: Kora no se mete."""
    c = Caso(respx_mock, desde=_hace(5), pausado=True)
    await c.escribe("Hola")
    assert c.resets == [] and c.enviados == []


@pytest.mark.parametrize("desde", ["", "mañana", "2026-12-31T12:00:00"])
async def test_apagado_o_mal_escrito_no_hace_nada(respx_mock, desde):
    c = Caso(respx_mock, desde=desde, pausado=True)
    await c.viejo()
    await c.escribe("Hola")
    assert c.resets == [] and c.enviados == []


async def test_antes_de_la_hora_no_hace_nada(respx_mock):
    c = Caso(respx_mock, desde=_hace(-60), pausado=True)
    await c.viejo()
    await c.escribe("Hola")
    assert c.resets == []


async def test_si_el_crm_no_pudo_se_intenta_con_el_siguiente(respx_mock):
    c = Caso(respx_mock, desde=_hace(5), pausado=True)
    await c.viejo()
    c.ruta.mock(return_value=httpx.Response(500))
    await c.escribe("Hola")
    assert c.enviados == []
    c.ruta.mock(side_effect=lambda q: (setattr(c, "pausado", False), httpx.Response(200, json={"ok": True}))[1])
    await c.escribe("¿hay alguien?")
    assert c.enviados == ["Respuesta 2"]
