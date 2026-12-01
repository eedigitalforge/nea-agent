"""Kora: red de seguridad cuando el modelo olvida mandar el servicio."""

from app.tools import _hora_12, _servicio_dicho

CATALOGO = ["Corte clásico", "Corte + barba", "Arreglo de barba", "Corte niño", "Afeitado con navaja"]


def test_toma_el_servicio_del_ultimo_mensaje():
    textos = ["Quiero un corte con Andrés el lunes a las 10", "Corte clásico"]
    assert _servicio_dicho(textos, CATALOGO) == "Corte clásico"


def test_sin_acentos_ni_mayusculas():
    assert _servicio_dicho(["corte clasico porfa"], CATALOGO) == "Corte clásico"


def test_no_adivina_si_nombra_dos():
    assert _servicio_dicho(["corte clásico o afeitado con navaja?"], CATALOGO) is None


def test_no_adivina_con_solo_corte():
    assert _servicio_dicho(["quiero un corte"], CATALOGO) is None


def test_busca_hacia_atras_si_el_ultimo_no_dice():
    textos = ["Arreglo de barba", "el lunes a las 10"]
    assert _servicio_dicho(textos, CATALOGO) == "Arreglo de barba"


def test_hora_12():
    assert _hora_12("14:00") == "2:00 p. m."
    assert _hora_12("09:30") == "9:30 a. m."
    assert _hora_12("12:00") == "12:00 p. m."
    assert _hora_12("00:15") == "12:15 a. m."
    assert _hora_12("mañana") == "mañana"
