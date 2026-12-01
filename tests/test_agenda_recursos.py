"""Agenda por recurso (Vocero spec 200): servicio, con quién, e indicaciones.

La barbería: «Quiero un corte con Luis mañana a las 5». El agente consulta
propose_slots con servicio y recurso, el CRM contesta con los huecos de Luis
("con Luis" pegado a la hora), y al reservar se repite con quién y se dicen las
indicaciones. El spa: la cabina la asigna el sistema, así que no hay recurso
que pedir. Y los dos son EN PERSONA: jamás se le da ni se le promete un enlace
al cliente.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

import httpx
import pytest

from app.profile import BusinessProfile, profile_from_payload
from app.prompt import _chassis, build_system_prompt
from app.state import Conversation
from app.tools import ToolRuntime, tool_schemas
from tests.conftest import CRM_CONV_ID, CRM_URL, IDENTITY, make_ctx

AVAILABILITY = f"{CRM_URL}/api/bot/availability"
BOOKINGS = f"{CRM_URL}/api/bot/bookings"

CINCO = "2026-09-29T23:00:00.000Z"  # martes 29, 17:00 CDMX


def _slot(start: str, time: str, con: str | None = "con Luis") -> dict:
    return {
        "startUtc": start,
        "endUtc": None,
        "label": f"mañana martes 29 a las {time}" + (f" {con}" if con else ""),
        "dayIso": "2026-09-29",
        "dayLabel": "mañana martes, 29 de septiembre",
        "time": time,
        "resource": "Luis",
        "resourceLabel": con,
        "service": "Corte clásico",
    }


@pytest.fixture
async def runtime_y_ctx():
    ctx = make_ctx()
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    runtime = ToolRuntime(ctx, conv, CRM_CONV_ID)
    yield runtime, ctx, conv
    await ctx.crm.aclose()


def test_propose_slots_acepta_servicio_y_recurso_opcionales():
    schema = next(t for t in tool_schemas() if t["function"]["name"] == "propose_slots")
    params = schema["function"]["parameters"]
    assert {"servicio", "recurso", "fecha"} <= set(params["properties"])
    # Opcionales: un negocio sin catálogo no tiene qué preguntar.
    assert "required" not in params or not {"servicio", "recurso"} & set(params["required"])


async def test_corte_con_luis_manda_servicio_y_recurso_y_dice_con_quien(runtime_y_ctx, respx_mock):
    runtime, ctx, conv = runtime_y_ctx
    route = respx_mock.get(AVAILABILITY).mock(
        return_value=httpx.Response(
            200,
            json={
                "slots": [_slot("2026-09-29T22:30:00.000Z", "16:30"), _slot(CINCO, "17:00")],
                "query": {"date": "2026-09-29", "status": "available", "coveredUntil": "2026-09-29", "horizonEnd": "2026-10-12", "perDay": None},
                "service": {"name": "Corte clásico", "durationMinutes": 45, "instructions": None},
                "resource": "Luis",
                "seleccion": "cliente",
            },
        )
    )
    result = await runtime.execute(
        "propose_slots", {"fecha": "2026-09-29", "servicio": "Corte clásico", "recurso": "Luis"}
    )
    params = route.calls[0].request.url.params
    assert params["service"] == "Corte clásico"
    assert params["resource"] == "Luis"
    assert params["conversationId"] == CRM_CONV_ID
    assert result["ok"] is True
    assert result["servicio"] == "Corte clásico"
    assert result["con"] == "Luis"
    assert "5:00 p. m. con Luis" in result["horas_libres"]
    # El espejo guarda la etiqueta con quién: lo que se ofrece es "con Luis".
    ofrecidos = await ctx.store.get_offered_slots(conv.id)
    assert any(s.label == "mañana martes, 29 de septiembre, 5:00 p. m. con Luis" for s in ofrecidos)


async def test_sin_servicio_no_viaja_nada_nuevo(runtime_y_ctx, respx_mock):
    """Un negocio de agenda única: la consulta es exactamente la de siempre."""
    runtime, _, _ = runtime_y_ctx
    route = respx_mock.get(AVAILABILITY).mock(
        return_value=httpx.Response(200, json={"slots": [], "query": None})
    )
    await runtime.execute("propose_slots", {})
    params = route.calls[0].request.url.params
    assert "service" not in params and "resource" not in params


@pytest.mark.parametrize(
    ("code", "cuerpo", "error", "lista", "valores"),
    [
        (
            "service_required",
            {"services": ["Corte clásico", "Corte + barba", "Barba"]},
            "falta_servicio",
            "servicios_validos",
            ["Corte clásico", "Corte + barba", "Barba"],
        ),
        ("unknown_service", {"services": ["Corte clásico"]}, "servicio_desconocido", "servicios_validos", ["Corte clásico"]),
        ("unknown_resource", {"resources": ["Luis", "Diego"]}, "recurso_desconocido", "recursos_validos", ["Luis", "Diego"]),
        (
            "resource_not_offering_service",
            {"resources": ["Luis"]},
            "recurso_no_da_servicio",
            "recursos_validos",
            ["Luis"],
        ),
    ],
)
async def test_los_422_del_catalogo_le_dan_al_modelo_los_nombres_validos(
    runtime_y_ctx, respx_mock, code, cuerpo, error, lista, valores
):
    runtime, _, _ = runtime_y_ctx
    respx_mock.get(AVAILABILITY).mock(
        return_value=httpx.Response(422, json={"error": {"code": code, "message": "x"}, **cuerpo})
    )
    result = await runtime.execute("propose_slots", {"servicio": "Barba", "recurso": "Pedro"})
    assert result["ok"] is False
    assert result["error"] == error
    assert result[lista] == valores
    assert result["detalle"]
    assert runtime.proposed is False


async def test_otro_422_sigue_siendo_un_error_del_crm(runtime_y_ctx, respx_mock):
    runtime, _, _ = runtime_y_ctx
    respx_mock.get(AVAILABILITY).mock(
        return_value=httpx.Response(422, json={"error": {"code": "invalid_body", "message": "date"}})
    )
    result = await runtime.execute("propose_slots", {"servicio": "Barba"})
    assert result == {
        "ok": False,
        "error": "crm_error",
        "detalle": "no pude completar la acción; continúa la conversación o haz handoff",
    }


async def _ofrecer_las_cinco(runtime, respx_mock):
    respx_mock.get(AVAILABILITY).mock(
        return_value=httpx.Response(
            200,
            json={
                "slots": [_slot(CINCO, "17:00")],
                "query": {"date": "2026-09-29", "status": "available", "coveredUntil": "2026-09-29", "horizonEnd": "2026-10-12", "perDay": None},
                "service": {"name": "Corte clásico", "durationMinutes": 45, "instructions": "Llega 5 min antes."},
                "resource": "Luis",
                "seleccion": "cliente",
            },
        )
    )
    await runtime.execute(
        "propose_slots", {"fecha": "2026-09-29", "servicio": "Corte clásico", "recurso": "Luis"}
    )
    respx_mock.put(f"{CRM_URL}/api/bot/ficha").mock(return_value=httpx.Response(200, json={}))


async def test_reservar_presencial_confirma_con_quien_e_indicaciones_y_sin_enlace(
    runtime_y_ctx, respx_mock
):
    runtime, _, _ = runtime_y_ctx
    await _ofrecer_las_cinco(runtime, respx_mock)
    bookings = respx_mock.post(BOOKINGS).mock(
        return_value=httpx.Response(
            201,
            json={
                "bookingId": "bk_1",
                "linkPending": False,
                "label": "mañana martes 29 a las 5:00 pm con Luis",
                "presencial": True,
                "service": "Corte clásico",
                "resource": "Luis",
                "resourceLabel": "con Luis",
                "instructions": "Llega 5 min antes.",
            },
        )
    )
    result = await runtime.execute(
        "book_session", {"start_utc": CINCO, "dia_confirmado": "sí, mañana a las 5 con Luis"}
    )
    # El contrato del cuerpo no cambia: con quién y qué salen de la oferta.
    assert json.loads(bookings.calls[0].request.content) == {
        "conversationId": CRM_CONV_ID,
        "startUtc": "2026-09-29T23:00:00Z",
    }
    assert result["ok"] is True
    assert result["servicio"] == "Corte clásico"
    assert result["con"] == "Luis"
    assert result["indicaciones"] == "Llega 5 min antes."
    assert result["presencial"] is True
    assert result["meeting_url"] is None and result["enlace_pendiente"] is False
    assert "EN PERSONA" in result["instrucciones"]
    assert "meeting_url" not in result["instrucciones"]
    assert "Llega 5 min antes." in result["instrucciones"]

    reply = runtime.finalize_reply("¡Listo!")
    assert reply.startswith(
        "Listo, tu cita de Corte clásico quedó confirmada para "
        "mañana martes, 29 de septiembre, 5:00 p. m. con Luis."
    )
    assert "Antes de tu cita: Llega 5 min antes." in reply
    assert "Enlace" not in reply and "enlace" not in reply and "videollamada" not in reply


async def test_presencial_aunque_un_crm_viejo_mande_el_enlace(runtime_y_ctx, respx_mock):
    runtime, _, _ = runtime_y_ctx
    await _ofrecer_las_cinco(runtime, respx_mock)
    respx_mock.post(BOOKINGS).mock(
        return_value=httpx.Response(
            201,
            json={"bookingId": "bk_1", "meetingLink": "https://zoom.us/j/9", "linkPending": True, "presencial": True},
        )
    )
    result = await runtime.execute("book_session", {"start_utc": CINCO, "dia_confirmado": "sí"})
    assert result["meeting_url"] is None
    assert "zoom.us" not in json.dumps(result)
    assert "zoom.us" not in runtime.finalize_reply("x")
    assert "te llegará" not in runtime.finalize_reply("x")


async def test_sin_enlace_ni_pendiente_no_se_habla_de_enlace(runtime_y_ctx, respx_mock):
    """Ninguna instrucción le pide compartir un enlace que no vino."""
    runtime, _, _ = runtime_y_ctx
    await _ofrecer_las_cinco(runtime, respx_mock)
    respx_mock.post(BOOKINGS).mock(
        return_value=httpx.Response(201, json={"bookingId": "bk_1", "meetingLink": None, "linkPending": False})
    )
    result = await runtime.execute("book_session", {"start_utc": CINCO, "dia_confirmado": "sí"})
    assert "meeting_url" not in result["instrucciones"]
    assert "enlace" not in result["instrucciones"]


async def test_mover_una_cita_sin_enlace_no_menciona_videollamada(runtime_y_ctx, respx_mock):
    runtime, _, _ = runtime_y_ctx
    await _ofrecer_las_cinco(runtime, respx_mock)
    respx_mock.patch(BOOKINGS).mock(
        return_value=httpx.Response(
            200,
            json={"bookingId": "bk_1", "linkPending": False, "presencial": True, "service": "Corte clásico", "resource": "Luis", "resourceLabel": "con Luis"},
        )
    )
    result = await runtime.execute("reschedule_session", {"start_utc": CINCO, "dia_confirmado": "sí"})
    assert result["ok"] is True
    assert "videollamada" not in result["instrucciones"].replace("No hay enlace ni videollamada", "")
    assert result["con"] == "Luis"


def test_el_perfil_lee_si_la_cita_es_presencial():
    assert profile_from_payload({"profile": {"name": "Nea"}, "kb": "x", "agenda": {"presencial": True}}, "Nea").presencial is True
    assert profile_from_payload({"profile": {"name": "Nea"}, "kb": "x"}, "Nea").presencial is False


def _prompt(profile: BusinessProfile, context: dict | None = None) -> str:
    return build_system_prompt(
        profile=profile,
        context=context,
        conv=Conversation(id=1, wa_identity=IDENTITY, greeted=True),
        now=datetime(2026, 9, 28, 15, 0, tzinfo=timezone.utc),
    )


def test_presencial_el_prompt_dice_que_la_cita_es_en_el_local():
    con = _prompt(BusinessProfile(presencial=True))
    assert "EN PERSONA, en su local" in con
    assert "nunca ofrezcas, prometas ni menciones uno" in con
    assert "EN PERSONA, en su local" not in _prompt(BusinessProfile())


def test_el_chasis_pide_servicio_y_respeta_al_profesional_sin_relajar_los_nunca():
    chasis = _chassis(BusinessProfile())
    assert "SERVICIO Y CON QUIÉN" in chasis
    assert "servicio=<nombre exacto del catálogo>" in chasis
    assert "NUNCA le ofrezcas ni le apartes a otra persona" in chasis
    assert "repite el día, la hora y con quién" in chasis
    # Los NUNCA siguen ahí, completos.
    assert "NUNCA:\n- Inventes datos, precios, casos o features." in chasis
    assert "Pidas datos sensibles" in chasis


def test_la_cita_del_contexto_dice_que_y_con_quien():
    bloque = _prompt(
        BusinessProfile(presencial=True),
        {
            "contact": {"name": "Ana"},
            "booking": {
                "timezone": "America/Mexico_City",
                "presencial": True,
                "next": {
                    "id": "bk_1",
                    "startUtc": CINCO,
                    "endUtc": "2026-09-29T23:45:00.000Z",
                    "label": "mañana martes, 29 de septiembre, 17:00",
                    "status": "agendada",
                    "service": "Corte clásico",
                    "resource": "Luis",
                },
                "unresolved": None,
                "lastClosed": None,
            },
        },
    ).split("CONTEXTO ACTUAL:", 1)[1]
    assert "YA tiene cita agendada: mañana martes, 29 de septiembre, 17:00 (Corte clásico con Luis)" in bloque
    assert "Enlace de la reunión" not in bloque


async def test_spa_la_cabina_asignada_no_se_menciona_y_se_dan_las_indicaciones(runtime_y_ctx, respx_mock):
    """Selección automática: el CRM no manda resourceLabel, y la cabina que
    le tocó no es algo que el cliente eligió ni necesita oír."""
    runtime, _, _ = runtime_y_ctx
    respx_mock.get(AVAILABILITY).mock(
        return_value=httpx.Response(
            200,
            json={
                "slots": [
                    {
                        "startUtc": "2026-10-03T17:00:00.000Z",
                        "label": "sábado 3 de octubre a las 11:00 am",
                        "dayIso": "2026-10-03",
                        "dayLabel": "sábado, 3 de octubre",
                        "time": "11:00",
                        "resource": "Cabina 2",
                        "resourceLabel": None,
                        "service": "Masaje 90 min",
                    }
                ],
                "query": {"date": "2026-10-03", "status": "available", "coveredUntil": "2026-10-03", "horizonEnd": "2026-10-12", "perDay": None},
                "service": {"name": "Masaje 90 min", "durationMinutes": 90, "instructions": "Llega 10 min antes, sin cremas."},
                "resource": None,
                "seleccion": "automatica",
            },
        )
    )
    res = await runtime.execute("propose_slots", {"fecha": "2026-10-03", "servicio": "masaje 90"})
    assert res["ok"] is True
    assert res["horas_libres"] == ["11:00 a. m."]
    assert "con" not in res and "nota_recurso" not in res
    respx_mock.put(f"{CRM_URL}/api/bot/ficha").mock(return_value=httpx.Response(200, json={}))
    respx_mock.post(BOOKINGS).mock(
        return_value=httpx.Response(
            201,
            json={
                "bookingId": "bk_2",
                "linkPending": False,
                "label": "sábado 3 de octubre a las 11:00 am",
                "presencial": True,
                "service": "Masaje 90 min",
                "resource": "Cabina 2",
                "resourceLabel": None,
                "instructions": "Llega 10 min antes, sin cremas.",
            },
        )
    )
    book = await runtime.execute("book_session", {"start_utc": "2026-10-03T17:00:00Z", "dia_confirmado": "sí, el sábado a las 11"})
    assert "con" not in book
    reply = runtime.finalize_reply("x")
    assert "Cabina" not in reply
    assert "Listo, tu cita de Masaje 90 min quedó confirmada para sábado, 3 de octubre, 11:00 a. m." in reply
    assert "Antes de tu cita: Llega 10 min antes, sin cremas." in reply


async def test_la_confirmacion_habla_de_usted_si_el_negocio_trata_de_usted(runtime_y_ctx):
    """El texto de la confirmación es fijo: tiene que tratar como el negocio."""
    runtime, ctx, _ = runtime_y_ctx
    ctx.settings.agent_trato = "usted"
    runtime.booking_confirmation = {
        "label": "sábado, 3 de octubre, 12:00",
        "service": "Masaje relajante 90 min",
        "instructions": "Llegue 10 minutos antes.",
    }
    reply = runtime.finalize_reply("x")
    assert reply.startswith(
        "Listo, su cita de Masaje relajante 90 min quedó confirmada para sábado, 3 de octubre, 12:00."
    )
    assert "Antes de su cita: Llegue 10 minutos antes." in reply
    assert " tu " not in f" {reply} "
