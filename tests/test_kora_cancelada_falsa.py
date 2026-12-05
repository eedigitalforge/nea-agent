"""Kora demo (5 dic, 05:30 UTC): «Cancelar» → «Hecho, quedó cancelada tu cita»
sin llamar cancel_booking. La red lo detecta y le pide la herramienta."""
from __future__ import annotations

from app.tools import ToolRuntime
from tests.conftest import CRM_CONV_ID, IDENTITY, make_ctx

FALSA = (
    "Hecho, Eldin: quedó cancelada tu cita del miércoles 9 de diciembre a las "
    "12:00 p. m. con Carlos. ¿Querés que te agende el afeitado con José?"
)


async def _rt(textos):
    ctx = make_ctx()
    conv = await ctx.store.get_or_create_conversation(IDENTITY)
    return ctx, ToolRuntime(ctx, conv, CRM_CONV_ID, textos_cliente=textos)


async def test_dice_cancelada_sin_cancelar_no_pasa():
    ctx, rt = await _rt(["Afeitado con navaja", "Cancelar"])
    motivo = await rt.sin_respaldo(FALSA)
    assert motivo and "cancel_booking" in motivo
    await ctx.crm.aclose()


async def test_si_la_herramienta_cancelo_si_pasa():
    ctx, rt = await _rt(["Cancelar"])
    rt.cancelacion = "miércoles 9 a las 12:00 pm"
    assert await rt.sin_respaldo(FALSA) is None
    await ctx.crm.aclose()


async def test_si_no_pidio_cancelar_no_se_mete():
    ctx, rt = await _rt(["¿ya quedó cancelada la de ayer?", "ok gracias"])
    assert await rt.sin_respaldo("Sí, esa ya quedó cancelada desde ayer 👍") is None
    await ctx.crm.aclose()
