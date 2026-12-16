"""Barbería del tío, en vivo (15 dic): dos errores de una misma conversación.

1. Escogió «Corte + barba», dio su nombre «Luis Cortez» y se reservó «Corte»:
   «cortez» contiene «corte».
2. «Para el miércoles a las 5» → «Para el lunes qué tiempo tienen disponible»:
   le ofreció el lunes a las 5 en vez de mandarle las horas del lunes.
"""
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

GT = ZoneInfo("America/Guatemala")
SERVICIOS = ["Corte", "Corte + barba", "Corte de niño", "Cejas"]


def _slot(dia: int, hora: int):
    from app.state import OfferedSlot

    local = datetime(2027, 3, dia, hora, 0, tzinfo=GT)  # 1 = lunes, 3 = miércoles
    return OfferedSlot(conversation_id=1, start_utc=local.astimezone(timezone.utc), end_utc=None, label="x")


def test_el_apellido_cortez_no_es_el_servicio_corte():
    from app.tools import _servicio_dicho

    textos = ["Hola", "Corte + barba", "Para el lunes", "A las 6", "Luis Cortez"]
    assert _servicio_dicho(textos, SERVICIOS) == "Corte + barba"
    assert _servicio_dicho(["Luis Cortez"], SERVICIOS) is None


def test_el_servicio_se_sigue_encontrando_como_palabra():
    from app.tools import _servicio_dicho

    assert _servicio_dicho(["quiero un corte"], SERVICIOS) == "Corte"
    assert _servicio_dicho(["Corte + barba"], SERVICIOS) == "Corte + barba"
    assert _servicio_dicho(["corte de nino para mi hijo"], SERVICIOS) == "Corte de niño"
    assert _servicio_dicho(["Cejas!"], SERVICIOS) == "Cejas"


def test_la_hora_de_otro_dia_no_se_aplica():
    from app.tools import _hora_ya_pedida

    lunes_5 = _slot(1, 17)
    textos = ["Corte + barba", "Para el miércoles a las 5", "Para el lunes qué tiempo tienen disponible"]
    assert _hora_ya_pedida(textos, [lunes_5], GT) is None
    # La hora era para el miércoles: no vale para el lunes…
    assert _hora_ya_pedida(["Para el miércoles a las 5", "Corte"], [lunes_5], GT) is None
    # …pero sí para el miércoles.
    miercoles_5 = _slot(3, 17)
    assert _hora_ya_pedida(["Para el miércoles a las 5", "Corte"], [miercoles_5], GT)[1] is miercoles_5


def test_la_hora_sin_dia_sigue_valiendo():
    from app.tools import _hora_ya_pedida

    lunes_3 = _slot(1, 15)
    assert _hora_ya_pedida(["Qué horas tienes el lunes", "a las 3", "Corte"], [lunes_3], GT)[1] is lunes_3
