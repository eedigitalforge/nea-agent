"""Kora demo — cierre tras la cita de prueba (pedido del mentor, 4 dic)."""
from __future__ import annotations

from types import SimpleNamespace

from app import dueno
from tests.conftest import make_ctx, make_settings

CIERRE = dueno.texto_de_ventas(make_settings(ventas_wa="50242428744"), SimpleNamespace(booked=True))


def _m(role, content):
    return SimpleNamespace(role=role, content=content)


def test_tras_agendar_sale_el_cierre_del_mentor():
    texto = dueno.texto_de_ventas(make_settings(ventas_wa="+502 4242-8744"), SimpleNamespace(booked=True))
    assert texto == (
        "Así de fácil le agendaría Kora a los clientes de tu negocio 💈\n"
        "¿Querés algo así para el tuyo? Escribile al equipo de E&E Digital Forge: https://wa.me/50242428744\n"
        "Y contanos, ¿nos escuchaste en la radio, nos viste en la tele o en redes?"
    )


def test_sin_cita_no_sale():
    assert dueno.texto_de_ventas(make_settings(ventas_wa="50242428744"), SimpleNamespace(booked=False)) is None


def test_sin_numero_de_ventas_no_sale():
    assert dueno.texto_de_ventas(make_settings(), SimpleNamespace(booked=True)) is None


def test_si_ya_lo_recibio_no_se_repite():
    assert dueno.texto_de_ventas(make_settings(ventas_wa="50242428744"), SimpleNamespace(booked=True), ya_enviado=True) is None


async def test_cierre_ya_enviado_lee_el_historial():
    ctx = make_ctx(make_settings(ventas_wa="50242428744"))
    conv = await ctx.store.get_or_create_conversation("50211112222")
    assert await dueno.cierre_ya_enviado(ctx, conv.id) is False
    await ctx.store.add_message(conv.id, "assistant", CIERRE)
    await ctx.store.add_message(conv.id, "user", "gracias")
    assert await dueno.cierre_ya_enviado(ctx, conv.id) is True
    await ctx.crm.aclose()


def test_origen_tras_el_cierre():
    for texto, origen in [
        ("En la radio", "radio"),
        ("los vi en la tele", "tele"),
        ("En televisión", "tele"),
        ("por Facebook", "redes"),
        ("en redes", "redes"),
        ("tiktok", "redes"),
    ]:
        assert dueno.origen_contestado([_m("assistant", CIERRE), _m("user", texto)]) == origen, texto


def test_origen_solo_si_lo_ultimo_fue_el_cierre():
    assert dueno.origen_contestado([_m("assistant", "¿A qué hora te va mejor?"), _m("user", "en la radio")]) is None
    assert dueno.origen_contestado([_m("assistant", CIERRE), _m("user", "me lo dijo un amigo")]) is None
