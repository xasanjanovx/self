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


def test_rich_vacancy_html_has_premium_emojis_headings_mark_lists_banner_and_footer():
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
    assert '<h1><tg-emoji emoji-id="5389061359403039918">✅</tg-emoji> Sotuv menejeri kerak</h1>' in body
    assert '<tg-emoji emoji-id="5877301185639091664">💬</tg-emoji>' in body
    assert '<tg-emoji emoji-id="5348418461838098123">💰</tg-emoji>' in body
    assert "<mark><b>6 000 000 – 12 000 000 so'm</b></mark>" in body
    assert '<h3><tg-emoji emoji-id="5881702736843511327">⚠️</tg-emoji> Talablar</h3>' in body
    assert '<h3><tg-emoji emoji-id="5879813604068298387">❗️</tg-emoji> Vazifalar</h3>' in body
    assert '<h3><tg-emoji emoji-id="5985596818912712352">✅</tg-emoji> Qulayliklar</h3>' in body
    assert '<h3><tg-emoji emoji-id="5886446115905082831">📌</tg-emoji> Bonuslar</h3>' in body
    assert "<ul><li>1+ yil tajriba</li>" in body
    assert '<tg-emoji emoji-id="5897938112654348733">📞</tg-emoji>' in body
    assert '<tg-emoji emoji-id="5875465628285931233">✈️</tg-emoji>' in body
    assert '<tg-emoji emoji-id="5260450573768990626">➡️</tg-emoji>' in body
    assert 'href="tel:+998901234567"' in body
    assert "<hr/>" in body and "<footer>" in body and "ISHDASIZ" in body

    plain = rich_post.format_vacancy_rich_html(data, has_banner=False, premium=False)
    assert "<tg-emoji" not in plain
    assert "<img " not in plain


def test_rich_dashboard_has_large_key_metrics_premium_emojis_and_no_photo():
    from types import SimpleNamespace
    from bot.handlers.menu import _render_dashboard_rich
    from bot.profile import Profile

    profile = Profile(
        telegram_id=123456789,
        lang="ru",
        tz_name="Asia/Tashkent",
        currency="UZS",
        first_name="Asad",
        username="guest",
    )
    owner_profile = Profile(
        telegram_id=8249178218,
        lang="ru",
        tz_name="Asia/Tashkent",
        currency="UZS",
        first_name="x",
        username="owner",
    )
    month = SimpleNamespace(expense=1_250_000, by_category=[("food", 550_000)], expense_change_pct=lambda: -12.0)
    snap = SimpleNamespace(
        wallet=4_800_000,
        balances={"card": 3_200_000, "cash": 1_600_000, "lent": 200_000, "debt": 0},
        today_expense=85_000,
        today_income=0,
        month=month,
    )
    data = {
        "nutrition_profile": {"daily_calories": 2200},
        "logs": [{"calories": 950, "protein_g": 45, "fat_g": 20, "carbs_g": 90, "meal_desc": "Омлет и кофе"}],
        "snap": snap,
        "recurring": [],
        "limits": [],
        "goals": [{"kind": "save", "title": "Ноутбук", "target_amount": 10_000_000, "saved_amount": 3_500_000}],
        "tasks": [{"id": 1, "text": "Позвонить клиенту", "due_at": f"{profile.today.isoformat()}T15:00:00+05:00", "status": "open"}],
    }
    html_out = _render_dashboard_rich(profile, data, notice="✅ Записано: такси 25 000")
    assert "<img " not in html_out
    assert "<h1>" in html_out and "Привет, Asad</h1>" in html_out
    assert "<h2><mark><b>4 800 000 UZS</b></mark></h2>" in html_out
    assert "<h2><b>950</b> / 2200 ккал" in html_out
    assert "<h3>" in html_out and "<tg-emoji " in html_out
    assert "<blockquote>" in html_out
    assert "<footer>" not in html_out and "очистить чат" not in html_out
    assert "Записано: такси 25 000" in html_out

    owner_html = _render_dashboard_rich(owner_profile, data)
    assert '<tg-emoji emoji-id="5994750571041525522">👋</tg-emoji> Привет, шеф</h1>' in owner_html


def test_all_owner_menu_and_rich_vacancy_card_buttons_are_premium_with_publish():
    import re
    from bot.keyboards import main_menu_keyboard
    from bot.handlers import vacancy_feed as vf_h

    emoji_re = re.compile(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]")
    kb = main_menu_keyboard("ru", owner=True, undo=True)
    btns = [b for row in kb.inline_keyboard for b in row]
    assert len(btns) >= 12
    for b in btns:
        assert getattr(b, "icon_custom_emoji_id", None), f"Button missing premium icon: {b.text}"
        assert not emoji_re.search(b.text), f"Plain emoji left in button text: {b.text}"

    cand = {"id": "c42", "url": "https://t.me/src/1", "views": 1200}
    card_kb = vf_h._card_markup(cand, "tg://resolve?domain=hr", can_publish=True, is_rich=True)
    card_btns = [b for row in card_kb.inline_keyboard for b in row]
    pub = next((b for b in card_btns if b.callback_data == "vf:pub:c42"), None)
    assert pub is not None and pub.style == "success" and getattr(pub, "icon_custom_emoji_id", None)
    for b in card_btns:
        assert getattr(b, "icon_custom_emoji_id", None), f"Card button missing premium icon: {b.text}"


def test_show_rich_screen_uses_edit_and_falls_back_cleanly(monkeypatch):
    from bot import screen as screen_mod

    screen_mod._screen.clear()
    screen_mod._loaded.clear()
    screen_mod._ephemerals.clear()

    # 1) Mock bot without real token falls back to classic show_screen
    calls = []

    class MockBot:
        async def send_message(self, chat_id, text, reply_markup=None):
            calls.append(("send_message", chat_id, text))
            return type("M", (), {"message_id": 77})()

    mid = asyncio.run(
        screen_mod.show_rich_screen(MockBot(), 101, "<h1>Rich</h1>", fallback_text="Classic")
    )
    assert mid == 77
    assert calls == [("send_message", 101, "Classic")]

    # 2) Bot with real token edits existing screen in place via edit_rich_message
    rich_calls = []

    async def fake_edit(token, chat_id, message_id, html_body, *, reply_markup=None):
        rich_calls.append(("edit", chat_id, message_id, html_body))
        return {"message_id": message_id}

    monkeypatch.setattr(rich_post, "edit_rich_message", fake_edit)

    class RealishBot:
        token = "123456:ABCDEF_fake_token"

    mid2 = asyncio.run(
        screen_mod.show_rich_screen(RealishBot(), 101, "<h1>Updated</h1>", fallback_text="Classic")
    )
    assert mid2 == 77
    assert rich_calls and rich_calls[0][0] == "edit" and rich_calls[0][2] == 77


def test_ishdasiz_brand_default_and_rich_channel_enabled(monkeypatch):
    from bot import vacancy as vac
    from bot import vacancy_feed as feed

    monkeypatch.setenv("VACANCY_RICH_CHANNEL", "1")
    monkeypatch.setenv("VACANCY_BRAND_BANNER", "1")
    feed.reset_cache()
    assert image_gen.BRAND_REF.exists()
    assert feed.cfg("rich_channel") is True
    assert feed.cfg("brand_banner") is True

    data = VacancyData(
        headline="Barista kerak",
        intro="Zamonaviy qahvaxona jamoasiga taklif qilamiz",
        company="RoastLab Coffee",
        region_tag="#TOSHKENT",
        address="Amir Temur ko'chasi",
        salary="5 000 000 – 8 000 000 so'm",
        schedule="08:00–17:00, 6/1",
        requirements=["Tajriba 6 oy+"],
        duties=["Espresso va latte tayyorlash"],
        benefits=["Tushlik bepul"],
        phone="+998 90 555 11 22",
        telegram="@roastlab_hr",
    )
    prompt = vac.build_brand_poster_prompt(data, scene="friendly Uzbek barista pouring latte art at a sleek espresso bar")
    assert "RoastLab Coffee" in prompt
    assert "+998 90 555 11 22" in prompt
    assert "NEVER copy any old text" in prompt
    assert vac.ISHDASIZ_BRAND_ID in vac.DESIGN_LABELS


def test_tool_router_reduces_tools_gates_owner_and_routes_pro():
    from bot import agent_tools, tool_router

    all_decls = agent_tools.declarations()
    assert len(all_decls) >= 110

    # Simple finance question -> compact focused toolset (no vacancy tools for non-owner)
    fin_tools = tool_router.select_tools(all_decls, "сколько я потратил на еду сегодня?", is_owner=False)
    fin_names = {d["name"] for d in fin_tools}
    assert len(fin_tools) < len(all_decls) * 0.5
    assert "list_finance_entries" in fin_names
    assert "vacancy_status" not in fin_names

    # Owner asking about channel gets vacancy_* tools
    ch_tools = tool_router.select_tools(all_decls, "покажи очередь вакансий в @ishdasiz", is_owner=True)
    ch_names = {d["name"] for d in ch_tools}
    assert {"vacancy_status", "vacancy_list_queue", "vacancy_regenerate_banner"} <= ch_names

    # Follow-up inherits recent tool names from history
    hist = [{"role": "model", "parts": [{"functionCall": {"name": "vacancy_list_queue", "args": {}}}]}]
    follow_names = {d["name"] for d in tool_router.select_tools(all_decls, "перерисуй вторую", history=hist, is_owner=True)}
    assert "vacancy_list_queue" in follow_names

    # Complexity routing: simple -> smart; analytical / doc / multi-photo -> pro
    assert tool_router.choose_tier("такси 25000")[0] == "smart"
    assert tool_router.choose_tier("проанализируй мои траты и составь стратегию экономии")[0] == "pro"
    assert tool_router.choose_tier("что тут?", has_doc=True)[0] == "pro"
    assert tool_router.choose_tier("разбери чеки", has_multi_photo=True)[0] == "pro"


def test_agent_memory_persists_to_disk(tmp_path, monkeypatch):
    from bot import agent_memory

    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    msgs = [{"role": "user", "parts": [{"text": "привет"}]}, {"role": "model", "parts": [{"text": "слушаю"}]}]
    agent_memory.save_disk_history(999, msgs)
    loaded = agent_memory.load_disk_history(999)
    assert loaded == msgs
    agent_memory.clear_disk_history(999)
    assert agent_memory.load_disk_history(999) == []


def test_doc_reader_parses_xlsx_docx_csv_pdf_and_blocks_private_urls():
    import io, zipfile
    import openpyxl
    from bot import doc_reader

    # XLSX
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Выписка"
    ws.append(["Дата", "Сумма", "Описание"])
    ws.append(["2026-12-01", "45000", "Korzinka"])
    xbuf = io.BytesIO()
    wb.save(xbuf)
    p_xlsx = doc_reader.parse_document(xbuf.getvalue(), "bank.xlsx")
    assert p_xlsx.kind == "spreadsheet" and "Korzinka" in p_xlsx.text and "45000" in p_xlsx.text

    # DOCX
    dbuf = io.BytesIO()
    with zipfile.ZipFile(dbuf, "w") as zf:
        zf.writestr(
            "word/document.xml",
            '<?xml version="1.0"?><w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            "<w:body><w:p><w:r><w:t>Договор аренды 500 USD</w:t></w:r></w:p></w:body></w:document>",
        )
    p_docx = doc_reader.parse_document(dbuf.getvalue(), "contract.docx")
    assert p_docx.kind == "docx" and "Договор аренды 500 USD" in p_docx.text

    # PDF -> native inline blob
    p_pdf = doc_reader.parse_document(b"%PDF-1.4 sample", "statement.pdf", "application/pdf")
    assert p_pdf.kind == "pdf" and p_pdf.inline_blob == (b"%PDF-1.4 sample", "application/pdf")

    # SSRF block
    res = asyncio.run(doc_reader.fetch_url_text("http://127.0.0.1:8080/secret"))
    assert "error" in res


def test_markdown_to_rich_html_and_cashflow_gap_alert():
    from datetime import date
    from bot import proactive

    assert not rich_post.should_render_rich("Готово ✅")
    long_md = (
        "## Итоги финансов\n\n"
        "Главный вывод: ==экономия 1 200 000 сум==.\n\n"
        "• Еда: **450 000**\n"
        "• Такси: **180 000**\n"
        "• Подписки: **90 000**\n"
        "• Остальное: **210 000**\n\n"
        "> Совет: переведи часть в накопления сразу после зарплаты."
    )
    assert rich_post.should_render_rich(long_md)
    rh = rich_post.markdown_to_rich_html(long_md)
    assert "<img " not in rh
    assert "<h2>" in rh and "<mark><b>экономия 1 200 000 сум</b></mark>" in rh
    assert "<ul><li>" in rh and "<blockquote>" in rh

    today = date(2026, 12, 2)
    deadlines = [{"side": "debt", "person": "Uzum", "amount": 2_000_000, "due_date": "2026-12-05"}]
    recurring = [{"active": True, "title": "Интернет", "amount": 200_000, "day_of_month": 6}]
    alert = proactive.cashflow_gap_alert(1_000_000, deadlines, recurring, today, lang="ru", hour=12)
    assert alert is not None and "1 200 000" in alert.text
    assert proactive.cashflow_gap_alert(3_000_000, deadlines, recurring, today, lang="ru", hour=12) is None


def test_clear_all_deletes_vacancy_cards_while_menu_navigation_keeps_them(tmp_path, monkeypatch):
    from bot import screen as screen_mod
    from bot import vacancy_feed as feed

    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    feed.reset_cache()
    screen_mod._cards.clear()
    screen_mod._ephemerals.clear()

    st = feed.load()
    st["queue"]["v1"] = {"id": "v1", "status": "carded", "chat_id": 777, "card_ids": [501]}
    feed.note_dm_cards(777, [501, 502])
    screen_mod.track_card(777, 501)

    deleted = []

    class DummyBot:
        async def delete_message(self, chat_id, message_id):
            deleted.append((chat_id, message_id))

    # Ordinary menu navigation does NOT delete vacancy cards
    asyncio.run(screen_mod.clear_ephemerals(DummyBot(), 777))
    assert deleted == []

    # Explicit "Очистить чат" / /clear deletes ALL vacancy cards and clears carded state
    removed = asyncio.run(screen_mod.clear_all(DummyBot(), 777))
    assert removed == 2
    assert set(deleted) == {(777, 501), (777, 502)}
    assert feed.load()["queue"]["v1"]["card_ids"] == []
    assert feed.load()["queue"]["v1"]["status"] == "skipped"


def test_ui_html_to_rich_and_cloud_rich():
    from bot import ui
    from bot.handlers.cloud import render_cloud_rich

    classic = ui.join(
        ui.title("💰", "Финансы", "декабрь 2026"),
        ui.card("<b>Баланс</b>", ["💼 <b>2 500 000 сум</b>", "💳 2 000 000 · 💵 500 000"]),
        ui.card("<b>Питание</b>", ["🔥 <b>1 450</b> / 2 200 ккал", "Б 110 · Ж 45 · У 140"]),
    )
    rh = rich_post.ui_html_to_rich(classic)
    assert "<img " not in rh
    assert "<h1>" in rh and "Финансы" in rh
    assert "<h3>Баланс</h3>" in rh
    assert "<h2><mark><b>2 500 000 сум</b></mark></h2>" in rh
    assert "<h2><mark><b>1 450</b> / 2 200 ккал</mark></h2>" in rh
    assert "<blockquote>" in rh
    assert "<tg-emoji " in rh

    from datetime import date
    from bot import billing

    full = billing.gcp_full_status(today=date(2026, 12, 3))
    cloud_rh = render_cloud_rich(full, "ru")
    assert "<img " not in cloud_rh
    assert "<h1>" in cloud_rh and "Google Cloud" in cloud_rh
    assert "<h2><mark>" in cloud_rh and "$" in cloud_rh
    assert "$30" in cloud_rh
    assert "<tg-emoji " in cloud_rh


def test_brief_and_merged_alerts_rich_html():
    morning = "🌅 <b>Доброе утро, шеф</b>\n💼 2 500 000 сум\n⏳ Алишер 500 000: возврат 05.12\n📝 Сегодня (2): Отчёт"
    rh = rich_post.brief_to_rich_html(morning)
    assert "<img " not in rh
    assert "<h1>" in rh and "Доброе утро, шеф" in rh
    assert "<h2><mark><b>" in rh and "2 500 000" in rh
    assert "<blockquote>" in rh and "Алишер" in rh and "<br>" in rh
    assert "<tg-emoji " in rh

    merged = rich_post.merged_alerts_rich_html(
        ["🎯 Цель отстаёт на 200 000 сум", "🍽 Сегодня съедено мало белка"],
        lang="ru",
    )
    assert "<h1>" in merged and "Подсказки JES" in merged
    assert merged.count("<blockquote>") == 2
    assert "<tg-emoji " in merged


def test_vacancy_peak_slots_and_pinned_publish_due(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from bot import vacancy_feed as feed
    from bot.handlers import vacancy_feed as vf_handler

    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    feed.reset_cache()

    tz = timezone(timedelta(hours=5))
    # 10:00 Tashkent -> next peak slots should be 12:30, 16:00, 19:00, then next day 09:30
    base_ts = datetime(2026, 12, 3, 10, 0, tzinfo=tz).timestamp()
    slot1 = feed.next_peak_slot(now_ts=base_ts)
    dt1 = datetime.fromtimestamp(slot1, tz=tz)
    assert (dt1.hour, dt1.minute) == (12, 30)

    st = feed.load()
    c1 = {"id": "c1", "status": "carded", "source": "src", "data": {"title": "Продавец", "salary": "5 млн", "contact": "+998901112233"}}
    c2 = {"id": "c2", "status": "carded", "source": "src", "data": {"title": "Водитель", "salary": "6 млн", "contact": "+998901112244"}}
    st["queue"]["c1"] = c1
    st["queue"]["c2"] = c2
    feed.save()

    monkeypatch.setattr(feed.time, "time", lambda: base_ts)
    t1 = feed.schedule_candidate(c1)
    t2 = feed.schedule_candidate(c2)
    assert datetime.fromtimestamp(t1, tz=tz).strftime("%H:%M") == "12:30"
    assert datetime.fromtimestamp(t2, tz=tz).strftime("%H:%M") == "16:00"
    assert feed.get_candidate("c1")["pinned_slot"] is True
    assert "сегодня в 12:30" in feed.format_slot_label(t1, now_ts=base_ts)

    # Manual vacancy queueing allocates the third free slot (19:00)
    from bot.ai import VacancyData
    vdata = VacancyData(
        headline="Бариста", intro=None, company="Coffee",
        region_tag="#TOSHKENT", address=None, salary="4 млн", schedule=None,
    )
    c3, t3 = feed.queue_manual_vacancy(vdata, b"img-bytes", chat_id=42)
    assert datetime.fromtimestamp(t3, tz=tz).strftime("%H:%M") == "19:00"
    assert c3["pinned_slot"] is True

    # publish_due MUST NOT publish pinned_slot candidates before their peak time even when hold_left() == 0
    published = []

    async def fake_publish(bot, cand):
        published.append(cand["id"])
        cand["status"] = "published"
        return [101], 101

    from dataclasses import replace as dc_replace

    monkeypatch.setattr(vf_handler, "settings", dc_replace(vf_handler.settings, vacancy_channel="@ishdasiz"))
    monkeypatch.setattr(vf_handler, "owner_id", lambda: None)
    monkeypatch.setattr(vf_handler, "publish_candidate", fake_publish)
    monkeypatch.setattr(feed, "publish_gate", lambda **kw: (True, "", 0.0))
    monkeypatch.setattr(vf_handler.time, "time", lambda: base_ts + 60)  # 10:01 — before 12:30!
    assert asyncio.run(vf_handler.publish_due(object())) == 0
    assert published == []

    # At 12:31 — ONLY c1 (12:30) publishes; c2 (16:00) and c3 (19:00) still wait!
    monkeypatch.setattr(vf_handler.time, "time", lambda: t1 + 60)
    assert asyncio.run(vf_handler.publish_due(object())) == 1
    assert published == [c1["id"]]


def test_proactive_tick_merges_alerts_and_suppresses_back_to_back_advice(monkeypatch):
    from bot import advice, proactive, screen as screen_mod, services, workers
    from bot.profile import Profile

    workers._last_hint_at.clear()
    sent_notes: list[dict] = []
    advice_calls: list[int] = []
    marked_keys: set[str] = set()

    async def fake_send_rich_note(bot, chat_id, rich_html, reply_markup=None, **kwargs):
        sent_notes.append({"chat_id": chat_id, "rich_html": rich_html, **kwargs})
        return len(sent_notes)

    async def fake_advice(bot, profile):
        advice_calls.append(profile.telegram_id)
        return True

    async def fake_collect(profile):
        return [
            proactive.Alert(key="goal_day:1", text="🎯 До цели осталось 300 000 сум"),
            proactive.Alert(key="nutri_low:1", text="🍽 Мало белка сегодня"),
        ]

    monkeypatch.setattr(workers.db, "available", lambda name: True)
    monkeypatch.setattr(workers.access, "user_ids", lambda: [42])
    monkeypatch.setattr(workers.access, "is_owner", lambda uid: uid == 42)
    monkeypatch.setattr(workers, "profile_by_id", lambda uid: asyncio.sleep(
        0, result=Profile(telegram_id=uid, lang="ru", tz_name="Asia/Tashkent", currency="сум", first_name="x", username="x")
    ))
    monkeypatch.setattr(services, "user_settings", lambda uid: asyncio.sleep(0, result={"proactive": True}))
    monkeypatch.setattr(proactive, "collect", fake_collect)
    monkeypatch.setattr(workers.db, "alert_was_sent", lambda uid, key: asyncio.sleep(0, result=key in marked_keys))
    monkeypatch.setattr(workers.db, "mark_alert_sent", lambda uid, key: asyncio.sleep(0, result=marked_keys.add(key)))
    monkeypatch.setattr(workers, "_maybe_alert_call", lambda p, f: asyncio.sleep(0, result=False))
    monkeypatch.setattr(screen_mod, "send_rich_note", fake_send_rich_note)
    monkeypatch.setattr(advice, "maybe_send", fake_advice)
    from bot import debt_tasks
    monkeypatch.setattr(debt_tasks, "sync_safe", lambda p: asyncio.sleep(0))

    # Tick 1: 2 non-critical alerts -> merged into ONE Rich card, AND advice is suppressed!
    asyncio.run(workers._proactive_tick(object()))
    assert len(sent_notes) == 1
    assert sent_notes[0]["rich_html"].count("<blockquote>") == 2
    assert advice_calls == []

    # Tick 2 right after (within cooldown): non-critical alert deferred, advice still suppressed,
    # BUT critical cashflow_gap alert goes through immediately!
    async def fake_collect_2(profile):
        return [
            proactive.Alert(key="spike:2", text="💸 Необычная трата"),
            proactive.Alert(key="cashflow_gap:2", text="⚠️ Кассовый разрыв 1 000 000 сум", persistent=True),
        ]

    monkeypatch.setattr(proactive, "collect", fake_collect_2)
    asyncio.run(workers._proactive_tick(object()))
    assert len(sent_notes) == 2
    assert "Кассовый разрыв" in sent_notes[1]["rich_html"]
    assert sent_notes[1]["sticky"] is True
    assert "spike:2" not in marked_keys   # deferred, not lost!
    assert advice_calls == []


def test_rich_channel_buttons_and_tg_user_rich_premium_upgrade(tmp_path, monkeypatch):
    from dataclasses import replace as dc_replace
    from bot import vacancy_feed as feed
    from bot.ai import VacancyData
    from bot.handlers import vacancy_feed as vf_handler

    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    feed.reset_cache()
    feed.set_cfg("rich_channel", True)

    vdata = VacancyData(
        headline="Sotuvchi kerak", intro="Jamoaga qo'shiling", company="Millennium",
        region_tag="#TOSHKENT", address="Chilonzor", salary="5 000 000 so'm", schedule="09:00-18:00",
        phone="+998901112233", telegram="@hr_demo",
    )
    html_out = rich_post.format_vacancy_rich_html(
        vdata,
        has_banner=True,
        premium=True,
        footer_url="https://t.me/ishdasiz",
        contact_url="tg://resolve?domain=hr_demo",
        ad_url="tg://resolve?domain=ishdasiz_admin",
    )
    assert '<tg-button-row align="center">' in html_out
    assert html_out.count('<tg-button type="url" style="primary"') == 2
    assert "Bog'lanish" in html_out and "E'lon joylash" in html_out
    assert 'emoji-id="5985817223749439505"' in html_out
    assert 'emoji-id="5771695636411847302"' in html_out

    # Rich card markup must NOT duplicate Bog'lanish / E'lon joylash (they are inside <tg-button-row>)
    rich_kb = vf_handler._card_markup({"id": "c1", "url": "https://t.me/src/1"}, "tg://resolve?domain=hr_demo", is_rich=True)
    btn_texts = [b.text for row in rich_kb.inline_keyboard for b in row]
    assert not any("Bog'lanish" in t or "E'lon joylash" in t for t in btn_texts)

    # Publishing a Rich candidate calls send_rich_vacancy(reply_markup=None, contact_url=..., ad_url=...)
    # AND then calls tg_user.edit_rich_post to upgrade all <tg-emoji> + button icons via Premium account!
    st = feed.load()
    cand = {"id": "c_rich", "status": "carded", "source": "src", "file_id": "fid123", "data": feed.data_to_dict(vdata)}
    st["queue"]["c_rich"] = cand
    feed.save()

    sent_rich: list[dict] = []
    edited_rich: list[tuple] = []

    async def fake_send_rich_vacancy(bot, chat_id, data, **kwargs):
        sent_rich.append({"chat_id": chat_id, **kwargs})
        return [1210], "fid123", 1210

    async def fake_edit_rich_post(channel, msg_id, rich_html):
        edited_rich.append((channel, msg_id, rich_html))
        return {"ok": True}

    monkeypatch.setattr(vf_handler, "settings", dc_replace(vf_handler.settings, vacancy_channel="@ishdasiz"))
    monkeypatch.setattr(rich_post, "send_rich_vacancy", fake_send_rich_vacancy)
    monkeypatch.setattr(vf_handler.tg_user, "edit_rich_post", fake_edit_rich_post)

    ids, post_id = asyncio.run(vf_handler.publish_candidate(object(), cand))
    assert ids == [1210] and post_id == 1210
    assert cand["premium_note"] == ""
    assert len(sent_rich) == 1
    assert sent_rich[0]["reply_markup"] is None
    assert sent_rich[0]["contact_url"] and sent_rich[0]["ad_url"]
    assert len(edited_rich) == 1
    assert edited_rich[0][0] == "@ishdasiz" and edited_rich[0][1] == 1210
    assert '<tg-button-row align="center">' in edited_rich[0][2]
    assert '<tg-emoji ' in edited_rich[0][2]


def test_three_tier_router_exponential_cooldown_and_accurate_prices(monkeypatch):
    from bot import ai, billing, image_gen
    from bot.context import settings

    assert ai.fast_lite_model() == "gemini-3.1-flash-lite"
    assert ai.FAST_CHAT == "gemini-3-flash-preview"
    assert image_gen.BRAND_IMAGE_SIZE == "1K"

    # Accurate BigQuery-calibrated Vertex prices
    assert billing.cost("gemini-3-flash-preview", {"promptTokenCount": 1_000_000, "candidatesTokenCount": 1_000_000}) == pytest.approx(3.50)
    assert billing.cost("gemini-3.1-pro-preview", {"promptTokenCount": 1_000_000, "candidatesTokenCount": 1_000_000}) == pytest.approx(14.00)
    assert billing.cost("gemini-3.1-flash-lite", {"promptTokenCount": 1_000_000, "candidatesTokenCount": 1_000_000}) == pytest.approx(1.75)

    # Exponential 429 cooldown steps: 180s -> 600s -> 1800s
    ai._model_pauses.clear()
    ai._model_strikes.clear()
    svc = ai.AIService(settings)

    async def always_429(model, payload, attempts):
        if model == ai.HYDROGEN:
            svc._last_vertex_status = 429
            return None
        svc._last_vertex_status = 200
        return {"candidates": [{"content": {"parts": [{"text": "ok"}]}}]}

    monkeypatch.setattr(svc, "_post_vertex", always_429)
    now = [1000.0]
    monkeypatch.setattr(ai._time, "monotonic", lambda: now[0])

    async def run():
        try:
            await svc._vertex_route(ai.HYDROGEN, {"contents": []})
            assert ai._model_strikes[ai.HYDROGEN] == 1
            assert ai._model_pauses[ai.HYDROGEN] == pytest.approx(1000.0 + 180.0)
            now[0] = 1200.0  # past first cooldown
            await svc._vertex_route(ai.HYDROGEN, {"contents": []})
            assert ai._model_strikes[ai.HYDROGEN] == 2
            assert ai._model_pauses[ai.HYDROGEN] == pytest.approx(1200.0 + 600.0)
            now[0] = 1900.0  # past second cooldown
            await svc._vertex_route(ai.HYDROGEN, {"contents": []})
            assert ai._model_strikes[ai.HYDROGEN] == 3
            assert ai._model_pauses[ai.HYDROGEN] == pytest.approx(1900.0 + 1800.0)
        finally:
            await svc.close()

    asyncio.run(run())


def test_lazy_banner_skips_upfront_generation_and_shows_one_tap_buttons(tmp_path, monkeypatch):
    from bot import vacancy_feed as feed
    from bot.ai import VacancyData
    from bot.handlers import vacancy_feed as vf_handler

    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    feed.reset_cache()
    feed.set_cfg("lazy_banner", True)
    feed.set_cfg("rich_channel", False)

    vdata = VacancyData(
        headline="Barista kerak", intro=None, company="CoffeeLab",
        region_tag="#TOSHKENT", address=None, salary="5 млн", schedule="2/2",
        phone="+998995554433", telegram="@coffee_hr",
    )
    cand = {"id": "lazy1", "status": "new", "source": "src", "url": "https://t.me/src/1", "data": feed.data_to_dict(vdata)}
    feed.load()["queue"]["lazy1"] = cand
    feed.save()

    made_images = []

    async def fail_if_called(*args, **kwargs):
        made_images.append(True)
        raise AssertionError("lazy_banner=True must NOT draw image upfront in send_card")

    sent_msgs = []

    class FakeBot:
        async def send_message(self, chat_id, text, reply_markup=None):
            sent_msgs.append((chat_id, text, reply_markup))
            return type("M", (), {"message_id": 901})()

    monkeypatch.setattr(vf_handler, "_make_image", fail_if_called)
    ok = asyncio.run(vf_handler.send_card(FakeBot(), 777, cand))
    assert ok is True
    assert made_images == []
    assert len(sent_msgs) == 1
    kb = sent_msgs[0][2]
    cb_datas = [b.callback_data for row in kb.inline_keyboard for b in row if b.callback_data]
    assert "vf:pubimg:lazy1" in cb_datas
    assert "vf:schedimg:lazy1" in cb_datas
    assert "vf:img:lazy1" in cb_datas
    assert "vf:skip:lazy1" in cb_datas


def test_modular_cached_prompt_canonical_tools_and_smart_memory_v2():
    from bot import agent_tools as tools, agent_tools_extra as extra, tool_router
    from bot.handlers import agent
    from bot.profile import Profile

    prof = Profile(telegram_id=1, lang="ru", tz_name="Asia/Tashkent", currency="сум", first_name="Шеф", username="x")
    core = agent.core_static_prompt(prof)
    full = agent.static_prompt(prof)
    assert len(core) < len(full) * 0.55
    assert "УМНЫЙ ДОМ" not in core and "ПОДЪЁМ НА ФАДЖР" not in core

    # Domain rules only inject relevant slices and tools are canonically sorted
    decls, domains = tool_router.select_tools_and_domains(tools.declarations(), "сколько потратил на такси?", is_owner=False)
    names = [d["name"] for d in decls]
    assert names == sorted(names)
    rules = tool_router.domain_rules(domains)
    assert "ФИНАНСЫ" in rules and "УМНЫЙ ДОМ" not in rules

    # Smart Memory v2 replaces contradicting single-value slots & subject keys + near-duplicates
    cur = ["Вес 78 кг", "Асилбек — коллега", "Живу в Андижане", "Зарплата 5 млн", "Люблю крепкий кофе по утрам"]
    merged = extra.merge_facts(
        cur,
        add=["Вес 74.5 кг", "Асилбек — брат", "Живу в Ташкенте", "Люблю по утрам крепкий кофе"],
        forget=[],
    )
    assert "Вес 78 кг" not in merged and "Вес 74.5 кг" in merged
    assert "Асилбек — коллега" not in merged and "Асилбек — брат" in merged
    assert "Живу в Андижане" not in merged and "Живу в Ташкенте" in merged
    assert "Зарплата 5 млн" in merged
    assert sum(1 for x in merged if "кофе" in x.lower()) == 1
