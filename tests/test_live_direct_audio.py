"""Live streams verified speech before the utterance ends, without local ASR."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import aiohttp
import pytest

from bot import phone_live, voiceprint, wakeword
from bot.persona import Persona
from tests.test_phone_live import FakeWS, _profile


@pytest.mark.parametrize("other", [False, True])
def test_live_streams_during_speech_only_after_owner_check(monkeypatch, other):
    monkeypatch.setattr(phone_live, "INSTANT", False)
    checks = []

    async def verify(uid, wav):
        checks.append(wav)
        return {"other": other}

    async def unexpected_asr(wav):
        raise AssertionError("Live must not wait for the local command recognizer")

    monkeypatch.setattr(voiceprint, "is_other", verify)
    monkeypatch.setattr(wakeword, "check", unexpected_asr)

    class Microphone(FakeWS):
        total = 25

        def __init__(self):
            super().__init__()
            self.read = 0

        def __aiter__(self):
            return self

        async def __anext__(self):
            if self.read == self.total:
                raise StopAsyncIteration
            self.read += 1
            # Two seconds of speech, with no pause ending the utterance.
            return SimpleNamespace(type=aiohttp.WSMsgType.BINARY, data=b"\x10\x27" * 1280)

    microphone = Microphone()
    sent_at = []
    audio = []

    class Gemini(FakeWS):
        async def send_str(self, text):
            payload = json.loads(text)
            if "realtimeInput" in payload:
                sent_at.append(microphone.read)
                audio.append(payload["realtimeInput"]["audio"])

    session = phone_live.PhoneLive(_profile(), Persona(lang="ru"), system="", phone_ws=microphone, device={})
    session.owner.enabled = True
    asyncio.run(session.pump_phone(Gemini()))

    assert len(checks) == 1
    if other:
        assert not audio
        assert session.owner.dropped == 1
    else:
        assert audio and sent_at[0] < microphone.total
        assert all(item["mimeType"] == "audio/pcm;rate=16000" for item in audio)
        assert session._ibuf == []
