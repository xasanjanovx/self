import asyncio
import base64
import json

import pytest

from bot import billing, phone_api, phone_live, watch


@pytest.mark.parametrize("native,mode,allowed,instant_expected", [(True,"live",True,False), (True,"cheap",True,True),
                                                               (False,"live",True,True), (True,"live",False,True)])
def test_native_live_skips_local_command_execution_but_economy_keeps_it(monkeypatch,native,mode,allowed,instant_expected):
    calls=[]

    async def body(request):
        return {"audio":base64.b64encode(b"fake owned audio").decode(),"act":True,"native_audio_v1":native}

    async def judge(*args,**kwargs):
        return {"ok":True,"fast":True,"text":"эй джесс открой Telegram","after":"открой Telegram"}

    async def instant(*args):
        calls.append(args)
        return {"done":True,"tool":"open_app"}

    monkeypatch.setattr(phone_api,"_json",body)
    monkeypatch.setattr(phone_api,"owner_id",lambda:42)
    monkeypatch.setattr(phone_api,"judge_wake",judge)
    monkeypatch.setattr(phone_api,"_instant_command",instant)
    monkeypatch.setattr(phone_live,"prewarm",lambda uid:None)
    monkeypatch.setattr(phone_live,"_modes",{42:mode})
    monkeypatch.setattr(watch,"should_answer",lambda *a,**kw:False)
    monkeypatch.setattr(billing,"live_allowed",lambda *a:allowed)
    result=json.loads(asyncio.run(phone_api.wake_check(None)).text)
    assert bool(calls)==instant_expected
    assert result["ok"] and bool(result.get("done"))==instant_expected
