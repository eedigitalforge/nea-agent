"""Kora: la nota de voz que confundía la hora con la fecha (demo, 1 ene 2027).

«Para el lunes 4 de la tarde» se tomaba por el lunes 4 de enero, y un audio en
silencio podía salir con una cita inventada.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.media import _audio, con_a_las
from app.state import InboundMessage


@pytest.mark.parametrize(
    "oido,queda",
    [
        ("un corte para el lunes 4 de la tarde.", "un corte para el lunes a las 4 de la tarde."),
        ("el lunes cuatro de la tarde", "el lunes a las cuatro de la tarde"),
        ("el martes diez y media de la mañana", "el martes a las diez y media de la mañana"),
        ("el sábado 1 de la tarde", "el sábado a la 1 de la tarde"),
        ("el sábado 12 de la tarde", "el sábado a las 12 de la tarde"),
        ("el lunes a las 4 de la tarde", "el lunes a las 4 de la tarde"),
        ("el lunes 4 a la tarde", "el lunes a las 4 a la tarde"),
        ("el lunes 4 de enero", "el lunes 4 de enero"),
        ("el lunes 11 en la tarde", "el lunes 11 en la tarde"),
        ("el lunes 11 a las 4 de la tarde", "el lunes 11 a las 4 de la tarde"),
    ],
)
def test_lunes_cuatro_de_la_tarde_es_la_hora(oido, queda):
    assert con_a_las(oido) == queda


async def test_audio_en_silencio_no_inventa_nada():
    async def media(_id):
        return b"x", "audio/ogg"

    async def oye(*_a, **_k):
        return "[sin voz]"

    ctx = SimpleNamespace(crm=SimpleNamespace(get_media=media), llm=SimpleNamespace(transcribe=oye))
    msg = InboundMessage(wa_message_id="a", identity="x", type="audio", media_id="m", media_voice=True)
    parte = await _audio(ctx, msg)
    assert "NO pudiste abrir" in parte.text and "sin voz" not in parte.text
