"""Тесты комплексного апгрейда бота: единое удаление, защита от пустых напоминаний,
carry-антиспам, починка JSON и MAX_TOKENS, локальный fallback weekly, нормализация JPEG,
авто-отключение мёртвых каналов и Telegram Rich Messages (Bot API 10.2)."""
from __future__ import annotations

import asyncio
from datetime import date, datetime, timezone
from io import BytesIO
from types import SimpleNamespace

import pytest
from PIL import Image

from bot import ai as ai_mod
from bot import carry, daily_tasks, image_gen, plan, rich_post, vacancy_feed, weekly
from bot.ai import VacancyData, VacancySection
from bot.profile import Profile


def _profile(uid: int = 101) -> Profile:
    return Profile(telegram_id=uid, lang="ru", tz_name="Asia/Tashkent", currency="UZS", first_name="Тест", username="t")


def test_empty_and_placeholder_daily_tasks_are_rejected_and_never_sent(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    for bad in ("", "   ", "Напоминание", "напоминание", "Eslatma", "Reminder"):
        with pytest.raises(ValueError):
            daily_tasks.add(101, bad, at="21:30")
    # Даже если в файле уже лежало старое пустое «Напоминание» — due() его не отправит
    daily_tasks._save(101, [
        {"id": "bad1", "title": "Напоминание", "time": "21:30", "days": [1, 2, 3, 4, 5, 6, 7]},
        {"id": "good1", "title": "Выпить витамины", "time": "21:30", "days": [1, 2, 3, 4, 5, 6, 7]},
    ])
    now = datetime(2026, 12, 2, 21, 35, tzinfo=timezone.utc)
    due = daily_tasks.due(101, now)
    assert [x["id"] for x in due] == ["good1"]


def test_carry_asks_only_on_milestones_and_prunes_deleted_tasks(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    uid = 101
    carry._save(uid, {"counts": {
        "999": {"n": 20, "day": "2026-11-30", "text": "Удалённая давно"},
        "51": {"n": 3, "day": "2026-12-01", "text": "Открытая задача"},
    }})
    carry._prune(uid, {"51"})
    counts = carry._load(uid)["counts"]
    assert "999" not in counts and "51" in counts

    # На 4-й перенос (не milestone из {3, 6, 10, 15}) _move не должен спамить новым вопросом
    sent = []

    class FakeBot:
        async def send_message(self, *args, **kwargs):
            sent.append((args, kwargs))
            return SimpleNamespace(message_id=77)

        async def delete_message(self, *args, **kwargs):
            pass

    monkeypatch.setattr(carry.db, "update_task", lambda *a, **kw: asyncio.sleep(0))
    monkeypatch.setattr(carry.services, "invalidate", lambda *a, **kw: None)
    moved, asked = asyncio.run(carry._move(FakeBot(), _profile(uid), [{"id": 51, "text": "Открытая задача"}], date(2026, 12, 2)))
    assert moved == 0 and asked == 0 and sent == []


def test_plan_remove_dropped_deletes_linked_tasks_when_user_asks_to_delete(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    uid = 101
    carry._save(uid, {"counts": {"51": {"n": 10, "day": "2026-12-01", "text": "Доставка"}}})
    deleted_calls = []

    async def fake_del(u, ids):
        deleted_calls.append((u, list(ids)))

    monkeypatch.setattr(plan.db, "available", lambda name: True)
    monkeypatch.setattr(plan.db, "delete_tasks", fake_del)
    monkeypatch.setattr(plan.services, "invalidate", lambda *a, **kw: None)

    before = [{"id": "i1", "text": "Принять доставку", "ref": {"type": "task", "id": "51"}, "auto": False, "done": False}]
    asyncio.run(plan._remove_dropped_auto_tasks(_profile(uid), before, [], delete_linked=True))
    assert deleted_calls == [(uid, ["51"])]
    assert carry.count(uid, "51") == 0


def test_ai_extract_json_repairs_llm_quirks_and_output_cap_adds_thinking_headroom():
    broken = '{"headline": "Barista kerak", "items": ["a", "b",], "note": "path \\uXYZ ok"}'
    parsed = ai_mod.extract_json(broken)
    assert parsed["headline"] == "Barista kerak"
    assert parsed["items"] == ["a", "b"]

    tc_low = ai_mod.thinking_config("gemini-3.8-flash", 512)
    assert tc_low == {"thinkingLevel": "low"}
    assert ai_mod._output_cap("gemini-3.8-flash", 2048, tc_low) >= 4096

    tc_med = ai_mod.thinking_config("gemini-3.8-flash", 1024)
    assert tc_med == {"thinkingLevel": "medium"}
    assert ai_mod._output_cap("gemini-3.8-flash", 4096, tc_med) >= 8192


def test_weekly_maybe_send_handles_missing_column_without_crashing(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    uid = 101
    sent_count = []

    async def fake_us(u):
        return {}

    async def fake_save(u, fields):
        raise RuntimeError("PGRST204: Could not find the 'weekly_voice_key' column of 'user_settings'")

    async def fake_persona(u):
        return SimpleNamespace(lang="ru", voice="Sulafat")

    async def fake_send(bot, profile, p, *, voice=False):
        sent_count.append(True)
        return True

    monkeypatch.setattr(weekly.services, "user_settings", fake_us)
    monkeypatch.setattr(weekly.services, "save_user_settings", fake_save)
    monkeypatch.setattr(weekly.services, "persona", fake_persona)
    monkeypatch.setattr(weekly, "send", fake_send)

    assert asyncio.run(weekly.maybe_send(object(), _profile(uid), "2026-W49")) is True
    # Второй вызов за ту же неделю — молчит благодаря локальной отметке (нет спама каждые 30 мин!)
    assert asyncio.run(weekly.maybe_send(object(), _profile(uid), "2026-W49")) is False
    assert len(sent_count) == 1


def test_dead_vacancy_channel_is_auto_disabled_after_3_permanent_failures(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    vacancy_feed.reset_cache()
    st = vacancy_feed.load()
    st["sources"]["dead_chan"] = {"title": "Dead", "status": "approved", "last_id": 0, "stats": {"seen": 0, "queued": 0, "rejected": 0, "reasons": {}}}
    vacancy_feed.save()

    monkeypatch.setattr(vacancy_feed, "_client", lambda: object())

    async def boom(client, name, ai=None, now=None):
        raise ValueError('No user has "dead_chan" as username')

    monkeypatch.setattr(vacancy_feed, "pull_source", boom)
    for _ in range(3):
        asyncio.run(vacancy_feed.pull_all())
    assert vacancy_feed.load()["sources"]["dead_chan"]["status"] == "rejected"


def test_normalize_for_telegram_downscales_huge_rgba_png():
    big = Image.new("RGBA", (3200, 2100), (20, 40, 80, 255))
    buf = BytesIO()
    big.save(buf, "PNG")
    out = image_gen.normalize_for_telegram(buf.getvalue())
    im = Image.open(BytesIO(out))
    assert im.format == "JPEG"
    assert im.mode == "RGB"
    assert max(im.size) <= 2048


def test_rich_vacancy_html_has_headings_mark_lists_banner_and_footer():
    data = VacancyData(
        headline="Sotuv menejeri kerak",
        intro="Dinamik rivojlanayotgan jamoaga qo'shiling.",
        company="TechCorp",
        region_tag="#TOSHKENT",
        address="Chilonzor tumani",
        salary="6 000 000 – 12 000 000 so'm",
        schedule="09:00–18:00, 5/2",
        requirements=["1+ yil tajriba", "O'zbek va rus tillari"],
        duties=["Mijozlar bilan ishlash", "Shartnomalar tuzish"],
        benefits=["Tushlik bepul", "Rasmiy ish"],
        extra_sections=[VacancySection(title="Bonuslar", items=["KPI 10%"])],
        phone="+998901234567",
        telegram="@hr_tech",
    )
    body = rich_post.format_vacancy_rich_html(data, has_banner=True, footer_url="https://t.me/ishdasiz")
    assert '<img src="tg://photo?id=banner"/>' in body
    assert "<h1>Sotuv menejeri kerak</h1>" in body
    assert "<mark><b>6 000 000 – 12 000 000 so'm</b></mark>" in body
    assert "<h3>⚠️ Talablar</h3>" in body and "<ul><li>1+ yil tajriba</li>" in body
    assert "<h3>🔹 Bonuslar</h3>" in body
    assert 'href="tel:+998901234567"' in body
    assert "<hr/>" in body and "<footer>" in body and "ISHDASIZ" in body
