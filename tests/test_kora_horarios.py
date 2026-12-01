"""Kora: la hora la escoge el cliente.

Barbería (26 nov 2026): Kora ofrecía 3 horas escogidas por ella; a las 12:37 un
cliente pidió «a la 1» y oyó «ya no tengo espacio» — estaba libre, pero la
agenda pide 2 horas de anticipación. Y un «1» suelto se volvió «1 de diciembre».
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx
import pytest

from app.state import OfferedSlot
from app.tools import ToolRuntime, _horario_libre
from tests.conftest import CRM_CONV_ID, CRM_URL, IDENTITY, make_ctx

AVAILABILITY = f"{CRM_URL}/api/bot/availability"
CDMX = ZoneInfo("America/Mexico_City")


def _slot(hhmm: str, dia: str = "2026-09-10") -> OfferedSlot:
    local = datetime.fromisoformat(f"{dia}T{hhmm}:00").replace(tzinfo=CDMX)
    return OfferedSlot(conversation_id=1, start_utc=local.astimezone(timezone.utc), end_utc=None, label="x")


def _crudo(dia: str, hhmm: str) -> dict[str, str]:
    local = datetime.fromisoformat(f"{dia}T{hhmm}:00").replace(tzinfo=CDMX)
    utc = local.astimezone(timezone.utc)
    return {"startUtc": utc.strftime("%Y-%m-%dT%H:%M:00.000Z"), "label": f"{dia}, {hhmm}", "dayIso": dia}


@pytest.fixture
async def runtime():
    ctx = make_ctx()
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    rt = ToolRuntime(ctx, conv, CRM_CONV_ID)
    yield rt
    await ctx.crm.aclose()


def test_rangos_del_dia_completos():
    horas = ["08:00", "08:30", "09:00", "09:30", "14:00", "14:30", "15:00"]
    texto = _horario_libre([_slot(h) for h in horas], CDMX)
    # Sin «(cada 30 min)»: en vivo no se entendía.
    assert texto == "de 8:00 a. m. a 9:30 a. m. y de 2:00 p. m. a 3:00 p. m."


def test_horas_sueltas_y_cada_hora():
    texto = _horario_libre([_slot(h) for h in ["08:00", "09:00", "10:00", "12:00", "17:00"]], CDMX)
    assert texto == "de 8:00 a. m. a 10:00 a. m., a las 12:00 p. m. y a las 5:00 p. m."
    assert _horario_libre([_slot("13:00")], CDMX) == "a las 1:00 p. m."


async def test_sin_dia_pregunta_el_dia_y_no_da_horas(runtime, respx_mock):
    reparto = [_crudo("2026-09-10", "15:00"), _crudo("2026-09-11", "08:00")]
    route = respx_mock.get(AVAILABILITY).mock(
        return_value=httpx.Response(200, json={"slots": reparto, "query": {"date": None, "coveredUntil": "2026-09-14", "perDay": 3}})
    )
    result = await runtime.execute("propose_slots", {})
    assert route.call_count == 1
    assert result["pregunta_el_dia"] is True
    assert "slots" not in result and "horarios_del_dia" not in result
    assert result["dias_con_agenda"] == ["Jueves, 10 de septiembre", "Viernes, 11 de septiembre"]
    assert "TODAVÍA NO le digas horas" in result["instrucciones"]


async def test_con_dia_las_horas_van_en_lista(runtime, respx_mock):
    dia = [_crudo("2027-03-02", h) for h in ["09:00", "09:30", "14:00"]]
    respx_mock.get(AVAILABILITY).mock(
        return_value=httpx.Response(200, json={"slots": dia, "query": {"date": "2027-03-02", "status": "available"}})
    )
    result = await runtime.execute("propose_slots", {"fecha": "2027-03-02"})
    assert result["horarios_del_dia"] == (
        "*Martes, 2 de marzo*\n🌅 *En la mañana*\n```\n 9:00   9:30\n```\n☀️ *En la tarde*\n```\n 2:00\n```"
    )
    assert "TAL CUAL" in result["instrucciones"]


def test_titulo_hoy_y_manana():
    from app.tools import _titulo_del_dia

    ahora = datetime(2026, 11, 29, 20, 0, tzinfo=timezone.utc)  # domingo 14:00 CDMX
    assert _titulo_del_dia("2026-11-29", CDMX, ahora) == "Hoy domingo, 29 de noviembre"
    assert _titulo_del_dia("2026-11-30", CDMX, ahora) == "Mañana lunes, 30 de noviembre"
    assert _titulo_del_dia("2026-12-02", CDMX, ahora) == "Miércoles, 2 de diciembre"


async def test_hoy_explica_la_anticipacion(runtime, respx_mock):
    hoy = datetime.now(CDMX).date().isoformat()
    tarde = (datetime.now(CDMX) + timedelta(hours=3)).strftime("%H:00")
    respx_mock.get(AVAILABILITY).mock(
        return_value=httpx.Response(
            200,
            json={"slots": [_crudo(hoy, tarde)], "query": {"date": hoy, "status": "available"}, "avisoMinimoHoras": 2},
        )
    )
    result = await runtime.execute("propose_slots", {"fecha": hoy})
    assert "al menos 2 horas de anticipación" in result["instrucciones"]
    assert "NUNCA que está ocupado" in result["instrucciones"]


async def test_hoy_lleno_por_la_anticipacion_lo_dice(runtime, respx_mock):
    hoy = datetime.now(CDMX).date().isoformat()
    respx_mock.get(AVAILABILITY).mock(
        return_value=httpx.Response(200, json={"slots": [], "query": {"date": hoy, "status": "full"}, "avisoMinimoHoras": 1})
    )
    result = await runtime.execute("propose_slots", {"fecha": hoy})
    assert result["ok"] is False
    assert "Es por la anticipación" in result["detalle"]


async def test_otro_dia_no_menciona_anticipacion(runtime, respx_mock):
    respx_mock.get(AVAILABILITY).mock(
        return_value=httpx.Response(
            200,
            json={"slots": [_crudo("2026-09-10", "09:00")], "query": {"date": "2026-09-10", "status": "available"}, "avisoMinimoHoras": 2},
        )
    )
    result = await runtime.execute("propose_slots", {"fecha": "2026-09-10"})
    assert "anticipación" not in result["instrucciones"]


def test_el_prompt_no_recorta_a_tres_y_lee_el_1_como_hora():
    from app.profile import BusinessProfile
    from app.prompt import build_system_prompt
    from app.state import Conversation

    prompt = build_system_prompt(
        profile=BusinessProfile(), context=None,
        conv=Conversation(id=1, wa_identity="x", greeted=True),
        now=datetime(2026, 9, 10, 13, 6, tzinfo=timezone.utc),
    )
    assert "MÁXIMO 3" not in prompt
    assert "El DÍA lo escoge el cliente" in prompt and "la hora también la ESCOGE EL CLIENTE" in prompt
    assert "NUNCA un día del mes" in prompt


async def test_la_pregunta_del_si_trae_barbero_dia_y_precio(runtime, respx_mock):
    respx_mock.get(AVAILABILITY).mock(
        return_value=httpx.Response(
            200,
            json={
                "slots": [_crudo("2026-09-10", "10:00")],
                "query": {"date": "2026-09-10", "status": "available"},
                "service": {"name": "Corte + barba", "durationMinutes": 60, "price": "GTQ 80"},
                "resource": "Andrés",
            },
        )
    )
    result = await runtime.execute("propose_slots", {"fecha": "2026-09-10", "servicio": "Corte + barba", "recurso": "Andrés"})
    assert result["precio"] == "GTQ 80"
    assert "«¿Te aparto Corte + barba con Andrés el <día y hora>? Son GTQ 80.»" in result["al_pedir_el_si"]
    assert "Nunca preguntes solo la hora" in result["al_pedir_el_si"]


MENSAJES = f"{CRM_URL}/api/bot/messages"


def _rt_con_textos(ctx, conv, textos):
    return ToolRuntime(ctx, conv, CRM_CONV_ID, textos_cliente=textos)


async def test_sin_hora_pedida_la_lista_la_manda_el_sistema(respx_mock):
    ctx = make_ctx()
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    rt = _rt_con_textos(ctx, conv, ["Corte + barba", "Mañana"])
    dia = [_crudo("2027-03-02", h) for h in ["08:00", "08:30", "09:00", "09:30", "10:00", "14:00"]]
    respx_mock.get(AVAILABILITY).mock(
        return_value=httpx.Response(200, json={"slots": dia, "query": {"date": "2027-03-02", "status": "available"}, "resource": "Carlos"})
    )
    envio = respx_mock.post(MENSAJES).mock(return_value=httpx.Response(200, json={"messageId": "m"}))
    result = await rt.execute("propose_slots", {"fecha": "2027-03-02"})
    assert result["lista_enviada"] is True
    texto = json.loads(envio.calls[0].request.content)["text"]
    assert texto.startswith("*Martes, 2 de marzo* · con Carlos")
    assert " 8:00   8:30   9:00   9:30\n10:00" in texto
    assert "NO la repitas" in result["instrucciones"]
    assert rt.textos_enviados == [texto]
    # Si el modelo la repite, no sale.
    assert "repetiste la lista" in await rt.sin_respaldo("Tengo 8:00 a. m., 8:30 a. m. y 9:00 a. m.")
    assert await rt.sin_respaldo("¿A qué hora te va mejor? ✂️") is None
    await ctx.crm.aclose()


async def test_si_ya_dijo_la_hora_no_se_manda_lista(respx_mock):
    ctx = make_ctx()
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    rt = _rt_con_textos(ctx, conv, ["El miércoles a las 3 de la tarde"])
    respx_mock.get(AVAILABILITY).mock(
        return_value=httpx.Response(200, json={"slots": [_crudo("2027-03-02", "14:00")], "query": {"date": "2027-03-02", "status": "available"}})
    )
    envio = respx_mock.post(MENSAJES).mock(return_value=httpx.Response(200, json={"messageId": "m"}))
    result = await rt.execute("propose_slots", {"fecha": "2027-03-02"})
    assert envio.call_count == 0
    assert "lista_enviada" not in result
    await ctx.crm.aclose()
