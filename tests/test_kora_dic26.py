"""Kora: lo que salió en las pruebas del 26 dic 2026.

- El audio llega con la hora en letras («a las cuatro») y se volvía a preguntar.
- «¿A qué hora abren el domingo?» mandaba las horas libres, no el horario.
- «Corte y barba» se tomaba como «Corte», con otro precio.
"""
from __future__ import annotations

import pytest

from app.profile import BusinessProfile
from app.tools import (
    ToolRuntime,
    _dijo_hora,
    _horas_del_cliente,
    _servicio_dicho,
    pregunta_horario_de_atencion,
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
