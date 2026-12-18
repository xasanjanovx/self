"""Умный роутер инструментов и уровня мышления (Flash ⇄ Pro) для агента JES.

Зачем: передавать все 115+ схем инструментов на каждую фразу вредно — модель медленнее,
чаще путает пересекающиеся инструменты и тратит лишние токены. Роутер отбирает только
релевантные домены (~18–40 инструментов) + сохраняет инструменты из недавнего диалога
(чтобы работали уточнения «удали вторую», «перерисуй ещё раз»).
"""
from __future__ import annotations

import re
from typing import Any

CORE_TOOLS: set[str] = {
    "ask_user",
    "remember_about_me",
    "open_screen",
    "hand_off",
    "delete_by_query",
    "web_search",
    "calculate",
    "fetch_url",
    "add_task",
    "list_tasks",
    "complete_tasks",
    "add_note",
    "list_notes",
    "find_records",
    "recall_deeds",
    "recall_memory",
    "draft_message",
}

DOMAIN_TOOLS: dict[str, set[str]] = {
    "finance": {
        "list_finance_entries", "get_finance_stats", "add_finance_entries", "update_finance_entry",
        "update_finance_entries", "delete_finance_entries", "set_account_balance", "list_budgets",
        "set_budget", "list_recurring", "add_recurring", "update_recurring", "delete_recurring",
        "deep_analysis", "currency_rates", "cashflow_radar", "calculate",
    },
    "debts": {
        "record_debt", "list_debts", "set_debt_deadline", "clear_debt_deadline", "list_debt_deadlines",
        "clear_unnamed_debt", "list_finance_entries", "update_finance_entry", "cashflow_radar", "draft_message",
    },
    "nutrition": {
        "list_calorie_logs", "get_nutrition_summary", "add_calorie_logs", "update_calorie_log",
        "delete_calorie_logs", "set_nutrition_plan", "log_weight", "delete_weight", "my_habits", "watch_health",
    },
    "tasks_plan": {
        "list_tasks", "add_task", "update_task", "update_tasks", "complete_tasks", "delete_tasks",
        "list_reminders", "add_reminder", "update_reminder", "delete_reminders",
        "add_daily", "list_daily", "daily_done", "delete_daily",
        "day_plan", "edit_plan", "plan_done", "week_plan", "chief_brief", "manage_open_loops",
        "manage_heartbeat", "manage_skills",
        "calendar_events", "calendar_add_event",
        "place_reminder", "save_place", "list_place_reminders", "delete_place_reminder",
        "update_note", "delete_notes", "delete_by_query",
    },
    "goals_habits": {
        "list_goals", "add_goal", "update_goal", "delete_goals", "goal_checkin",
        "log_weight", "delete_weight", "my_habits",
        "save_video", "video_resume_link", "list_saved_videos", "forget_video",
    },
    "wake_prayer": {
        "get_wake", "set_wake", "mark_awake", "test_wake_call", "call_me",
        "prayer_times", "prayer_times_city", "mosques_near", "quran_text",
    },
    "research_web": {
        "web_search", "research", "fetch_url", "brainstorm", "weather", "currency_rates", "deep_analysis",
    },
    "home_phone": {
        "home_control", "home_list", "home_scan", "home_rename",
        "screen_busy", "screen_time", "where_am_i", "recall_deeds", "call_me", "watch_health",
    },
    "vacancy_channel": {
        "vacancy_status", "vacancy_toggle", "vacancy_check_now",
        "vacancy_list_queue", "vacancy_regenerate_banner", "vacancy_publish_now", "vacancy_schedule",
    },
    "media_gen": {
        "generate_image", "edit_image", "expect_photo",
    },
    "system_cloud": {
        "get_settings", "update_settings", "ai_tokens", "ai_status", "set_ai_balance",
        "gcloud_billing", "set_gcloud_info", "telegram_account", "manage_heartbeat", "manage_skills",
    },
    "tg_secretary": {
        "tg_unread_triage", "tg_chat_brief", "draft_message", "telegram_account",
    },
}

OWNER_ONLY_TOOLS: set[str] = DOMAIN_TOOLS["vacancy_channel"] | {
    "telegram_account", "tg_unread_triage", "tg_chat_brief",
    "set_gcloud_info", "set_ai_balance", "gcloud_billing", "ai_tokens", "ai_status",
}
_OWNER_ONLY_DOMAINS: set[str] = {"vacancy_channel", "tg_secretary"}

_DOMAIN_HINTS: dict[str, tuple[str, ...]] = {
    "finance": (
        "хватит ли", "сколько ушло", "как сэкономить", "потерял", "заработ", "снятие", "денег",
        "такси", "деньг", "трач", "выручк", "стоило", "сэконом", "покупк", "снял", "заплат", "taksi", "pul", "mablag", "tushum", "chiqim", "kirim", "so'm", "харажат", "даромад",
        "трат", "расход", "доход", "потрат", "баланс", "карт", "налич", "лимит", "бюджет", "платёж", "платеж",
        "регуляр", "подписк", "чек", "выписк", "сум", "доллар", "курс", "зарплат", "оплат", "перевод", "счёт", "счет",
        "кассов", "анализ", "отчёт", "отчет", "статист", "прогноз", "утечк", "экономи", "кэш", "банк", "payme", "click", "uzum", "humo",
        "xarajat", "daromad", "balans", "karta", "naqd", "to'lov", "tolov", "oylik", "sarfl", "hisob", "valyuta", "budget", "expense", "income",
    ),
    "debts": (
        "взаймы", "отдать", "задолж", "қарз",
        "взял у ", "долг", "должен", "должн", "займ", "занял", "одолж", "кредит", "рассроч", "погас", "вернул", "вернёт", "вернет",
        "uzum", "tez", "nasiya", "qarz", "kredit", "muddatli", "debt", "loan", "owe",
    ),
    "nutrition": (
        "я съел", "я поел", "что ел", "овқат", "калория",
        "съесть", "кушал", "протеин", "плов", "йогурт", "yedi", "yegan",
        "я ел", "я ем", "ккал", "калор", "кбжу", "белк", "жир", "углевод", "еда", "поесть", "съел", "сьел", "завтрак", "обед", "ужин",
        "перекус", "вес", "взвесил", "похуде", "набрать", "диета", "питан", "дневник", "блюд", "меню", "рацион",
        "ovqat", "kkal", "kalor", "nonushta", "tushlik", "kechki", "vazn", "oziqlan", "food", "calorie", "weight", "eat",
    ),
    "tasks_plan": (
        "esga sol", "каждое утро", "каждый вечер", "по будням",
        "эслат", "учрашув", "uchrashuv", "шеф-бриф", "бриф", "сводк", "хвост", "обещал", "жду ответ", "договорённос", "договореннос",
        "автопроверк", "авто-проверк", "heartbeat", "монитор", "следи за", "скилл", "сценари", "правило проверк",
        "задач", "дел", "напомн", "будн", "ежеднев", "каждый день", "план", "распис", "календар", "встреч", "созвон",
        "удали", "убери", "сотри", "перенеси", "сделал", "готово", "выполн", "заметк", "запомн", "место", "гео", "когда буду",
        "vazifa", "eslat", "reja", "o'chir", "ochir", "bajar", "qildim", "taqvim", "task", "remind", "plan", "calendar", "delete",
    ),
    "goals_habits": (
        "сбросить", "вес", "вешу", "сэконом",
        "цел", "накоп", "привычк", "челлендж", "зал", "спорт", "бег", "пробеж", "книг", "урок", "видео", "youtube", "youtu.be",
        "плейлист", "прогресс", "успеваю", "maqsad", "odat", "dars", "goal", "habit", "streak",
    ),
    "wake_prayer": (
        "uyg'on", "уйғот", "намоз",
        "будильник", "разбуд", "буди", "подъём", "подъем", "проснул", "встал", "фаджр", "бомдод", "такбир", "намаз",
        "аср", "зухр", "магриб", "иша", "пешин", "шом", "хуфтон", "мечет", "коран", "аят", "сура", "позвони", "набери",
        "uyg'ot", "uygot", "namoz", "masjid", "quron", "oyat", "qo'ng'iroq", "qongiroq", "prayer", "fajr", "alarm", "call",
    ),
    "research_web": (
        "найди", "поищ", "интернет", "гугл", "подробн", "расскажи про", "кто такой", "что такое", "фильм", "сериал",
        "книга", "погод", "температур", "дождь", "мозгов", "идеи", "придумай", "посовет", "сравни", "новост", "http://", "https://",
        "стать", "сайт", "ссылк", "qidir", "ob-havo", "maslahat", "solishtir", "search", "weather", "compare", "research", "url",
    ),
    "home_phone": (
        "qayerdaman",
        "свет", "ламп", "телик", "тв", "телевиз", "кондиц", "умный дом", "устройств", "экран", "телефон", "где я",
        "пульс", "шаги", "сон", "часы", "watch", "chiroq", "konditsioner", "smart home", "tv", "light",
    ),
    "vacancy_channel": (
        "ваканс", "канал", "ishdasiz", "пост", "баннер", "автоподбор", "очеред", "опублик", "перерис", "источник",
        "реклам", "rich", "vakansiya", "kanal", "elon", "e'lon", "banner", "publish",
    ),
    "media_gen": (
        "нарисуй", "сгенерируй", "картинк", "изображ", "обложк", "логотип", "баннер", "постер", "фото", "убери фон",
        "улучш", "переведи текст на", "отредактир", "дизайн", "rasm", "chiz", "generate image", "draw", "edit photo",
    ),
    "system_cloud": (
        "телеграм", "за облако", "за ии", "остаток кредита", "google bulut",
        "cloud", "gcp", "google cloud", "биллинг", "бонус", "$300", "300$", "30$", "токен", "верси", "модел", "настройк",
        "сколько стои", "баланс ии", "gemini", "vertex", "аккаунт", "telegram", "sozlama", "billing", "quota", "status",
    ),
    "tg_secretary": (
        "кто писал", "что писали", "непрочитан", "личные чаты", "важные чаты", "переписк",
        "о чём договаривал", "о чем договаривал", "сообщения в телег", "разбери чаты", "разбери личку",
        "входящие", "ответить в телег", "секретар", "кто ждёт ответа", "кто ждет ответа", "подними чат",
        "kim yozdi", "o'qilmagan", "xabarlar", "yozishma", "inbox", "unread", "triage",
    ),
}

_PRO_HINTS: tuple[str, ...] = (
    "проанализ", "анализ", "стратег", "бизнес", "подробн", "сравни", "посовет", "мозгов", "придумай",
    "как лучше", "почему", "разбери", "отчёт", "отчет", "прогноз", "кассов", "утечк", "оптимиз",
    "напиши письмо", "напиши текст", "напиши сообщ", "составь план", "план на неделю", "договор", "резюме", "выписк",
    "tahlil", "strategiya", "solishtir", "maslahat", "batafsil", "hisobot", "reja tuz", "shartnoma",
    "составь график", "распредели время", "приоритеты", "проработай", "отладь", "спроектируй",
    "найди ошибку", "выяви", "пошаговый план", "распланируй", "план развития", "причины",
    "rejalashtir", "taqqosla", "tahlil qil", "xatoni top", "устувор", "таҳлил",
    "analyze", "strategy", "compare", "detailed", "architecture", "forecast", "business", "draft",
)

_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)


def _recent_tool_names(history: list[dict[str, Any]] | None, lookback: int = 8) -> set[str]:
    names: set[str] = set()
    for msg in (history or [])[-lookback:]:
        for part in msg.get("parts") or []:
            if not isinstance(part, dict):
                continue
            fc = part.get("functionCall") or part.get("function_call")
            if isinstance(fc, dict) and fc.get("name"):
                names.add(str(fc["name"]))
            fr = part.get("functionResponse") or part.get("function_response")
            if isinstance(fr, dict) and fr.get("name"):
                names.add(str(fr["name"]))
    return names


_APOSTROPHES = str.maketrans({c: "'" for c in "‘’ʻʼ" + chr(96)})


def normalize(text: str) -> str:
    return (text or "").casefold().translate(_APOSTROPHES)


def detect_domains(
    text: str,
    *,
    has_photo: bool = False,
    has_doc: bool = False,
    is_owner: bool = False,
    fallback: bool = True,
) -> set[str]:
    low = normalize(text)
    domains: set[str] = set()
    for dom, hints in _DOMAIN_HINTS.items():
        if dom in _OWNER_ONLY_DOMAINS and not is_owner:
            continue
        if any(h in low for h in hints):
            domains.add(dom)
    if _URL_RE.search(text or ""):
        domains.add("research_web")
        if "youtu" in low:
            domains.add("goals_habits")
    if has_photo:
        domains.update({"media_gen", "finance", "nutrition", "goals_habits"})
    if has_doc:
        domains.update({"finance", "tasks_plan", "research_web"})
    # Стартовый набор для реплик без явной темы.
    if fallback and not domains:
        domains.update({"finance", "tasks_plan", "research_web", "goals_habits"})
    return domains


def _previous_domains(history: list[dict[str, Any]], is_owner: bool) -> set[str]:
    """Предыдущая просьба, включая ответ после ask_user без вызова поиска."""
    turn = []
    words = ""
    for msg in reversed(history[-12:]):
        turn.append(msg)
        if msg.get("role") == "user":
            words = " ".join(str(p.get("text") or "") for p in msg.get("parts", []) if isinstance(p, dict))
            if words.strip():
                break
    names = _recent_tool_names(turn, len(turn)) - CORE_TOOLS
    domains = {d for d, tools in DOMAIN_TOOLS.items() if tools & names}
    for msg in turn:
        for part in msg.get("parts") or []:
            if isinstance(part, dict):
                call = part.get("functionCall") or {}
                if call.get("name") == "hand_off":
                    module = (call.get("args") or {}).get("module")
                    domains.update({"food": {"nutrition"}, "finance": {"finance"}}.get(module, set()))
    return domains or detect_domains(words[:400], is_owner=is_owner, fallback=False)


def discovery_tool(is_owner: bool) -> dict[str, Any]:
    domains = [d for d in DOMAIN_TOOLS if is_owner or d not in _OWNER_ONLY_DOMAINS]
    return {
        "name": "load_tools",
        "description": "Если нужной функции нет в списке, подключи разделы и продолжи запрос. Подключение ничего не выполняет.",
        "parameters": {"type": "OBJECT", "properties": {
            "domains": {"type": "ARRAY", "items": {"type": "STRING", "enum": domains}},
        }, "required": ["domains"]},
    }


def expand_tools(decls: list[dict[str, Any]], requested: Any, all_decls: list[dict[str, Any]],
                 *, is_owner: bool) -> dict[str, Any]:
    """Расширить текущий запрос, не меняя глобальный реестр и права пользователя."""
    if not isinstance(requested, list):
        return {"error": "Нужен список разделов"}
    valid_domains = {d for d in requested if isinstance(d, str) and d in DOMAIN_TOOLS and (is_owner or d not in _OWNER_ONLY_DOMAINS)}
    names = {name for d in valid_domains for name in DOMAIN_TOOLS.get(d, ())}
    if not is_owner:
        names -= OWNER_ONLY_TOOLS
    names -= {d["name"] for d in decls}
    added = sorted((d for d in all_decls if d["name"] in names), key=lambda d: str(d.get("name") or ""))
    decls.extend(added)
    res: dict[str, Any] = {"added": [d["name"] for d in added], "hint": "Используй доступные функции. Не повторяй уже выполненное."}
    rules = domain_rules(valid_domains)
    if rules:
        res["rules"] = rules
    return res


DOMAIN_RULES: dict[str, str] = {
    "finance": (
        "ФИНАНСЫ: Простая трата/доход сегодня («такси 25000», «обед 40к») → hand_off(finance). "
        "Снял/положил на карту → add_finance_entries (transfer card↔cash). «На карте сейчас 500к» → set_account_balance. "
        "Операции с прошлой датой или пачка операций → add_finance_entries напрямую. "
        "«Проанализируй траты / прогноз / где переплачиваю» → deep_analysis (3–5 находок с цифрами и конкретными советами, названия категорий из category_labels). "
        "Кассовый разрыв / хватит ли денег до конца недели/месяца → cashflow_radar."
    ),
    "debts": (
        "ДОЛГИ (бухгалтер): Все долги/займы/кредиты/рассрочки/возвраты/«оплатил за друга» → record_debt (суммы и остатки считает инструмент, сам не вычисляй!). "
        "Займ ≠ доход, возврат ≠ расход. Несколько операций фразы — ОДНИМ вызовом record_debt (items по порядку); «погасил TEZ» без суммы → amount не передавай; "
        "person передавай точно как сказал пользователь; account — только если назвал карту/наличные. «Купил в рассрочку» → buy_on_credit. "
        "Если record_debt вернул asked — ничего не пиши. «Без имени» в долгах → clear_unnamed_debt. Срок возврата → set_debt_deadline. "
        "После записи обязательно укажи остаток по кредитору, ближайший срок, строку «осталось на карте» и warnings. "
        "При правке старой записи («дал не 2 млн а 1 млн») правь только выбранную операцию; «это было наличными» → update_finance_entry(bucket=cash)."
    ),
    "nutrition": (
        "ПИТАНИЕ: Сообщает, что съел («съел плов») → hand_off(food) (если ккал уже известны или прошлая дата — add_calorie_logs). "
        "Совет «что поесть» → get_nutrition_summary, предложи 2–4 доступных в Узбекистане варианта с граммами и ккал под остаток дня (опирайся на привычки в еде; ночью — лёгкое белковое)."
    ),
    "tasks_plan": (
        "ЗАДАЧИ И ПЛАН: «Запомни, что …» → add_note (если событие с датой — ещё и add_task с due_date). "
        "«Напомни через 2 часа» → add_reminder (time = сейчас + 2 ч, days=once, date = дата этого времени). "
        "«Составь план / что сегодня делать / план на завтра» → day_plan. "
        "«Шеф-бриф / сводка дня / что главное сейчас» → chief_brief. "
        "Открытые обещания и ожидания («жду ответа от X», «какие у меня хвосты») → manage_open_loops. "
        "Фоновые авто-проверки («каждый день в 18:00 проверяй…», Heartbeat) → manage_heartbeat; подключаемые скиллы/сценарии → manage_skills; "
        "поиск по старым диалогам, заметкам, загруженным документам и ссылкам → recall_memory. "
        "УДАЛЕНИЕ БЕЗ ХВОСТОВ: при удалении задачи/напоминания/«то, что постоянно приходит» используй delete_by_query (проверяет задачи, напоминания, ежедневные дела и план дня одновременно)."
    ),
    "goals_habits": (
        "ЦЕЛИ И ВИДЕО: add_goal (save | spend_cap | weight | habit | custom); «вес 72.5» → log_weight; «сходил в зал» → goal_checkin; «как дела с целями?» → list_goals с цифрами и шагом на сегодня. "
        "При цели по весу и flag plan_mismatch предложи set_nutrition_plan. "
        "YouTube-ссылка → save_video (если цель не указана — purpose не передавай, инструмент сам спросит; вернул asked — ничего не пиши). «Продолжи урок» → video_resume_link."
    ),
    "wake_prayer": (
        "ФАДЖР И ЗВОНКИ: «разбуди за N мин до такбира / в 6:30 / по будням / такбир в 5:20» → set_wake; «во сколько разбудишь / когда аср» → get_wake / prayer_times / prayer_times_city; "
        "«где мечеть рядом?» → mosques_near; «проснулся» → mark_awake (пожелай: «Пусть Аллах примет ваш намаз», без нотаций). "
        "«Позвони мне / набери» → call_me (ответь одной строкой: «Звоню 📞»). «Проверь/протестируй будильник» → test_wake_call («Звоню как будильник ⏰»)."
    ),
    "research_web": (
        "ПОИСК, ССЫЛКИ И СОВЕТЫ: свежие факты/цены/новости → web_search; погода → weather; курс валют → currency_rates; любая веб-ссылка (кроме YouTube) → fetch_url; "
        "«придумай / как лучше / идеи» → brainstorm; подробно про фильм/книгу/публичную персону/тему → research (карточка уходит сама, ответь одной фразой; личные данные частных людей не ищи). "
        "В коротких продолжениях («а сколько ему лет?», «ещё») подставляй предмет из диалога выше."
    ),
    "home_phone": (
        "УМНЫЙ ДОМ И ТЕЛЕФОН: свет/ТВ/кондиционер → home_control (ТВ и кондиционер через ИК-пульт без подтверждения); «какие устройства» → home_list / home_scan; "
        "«где я» → where_am_i; «экранное время» → screen_time; «пульс/сон/шаги» → watch_health."
    ),
    "vacancy_channel": (
        "КАНАЛ @ishdasiz: команды про очередь вакансий, баннеры, автоподбор, публикацию, расписание, Rich-формат → vacancy_*. "
        "Если пользователь прислал сырой текст вакансии для оформления → hand_off(vacancy)."
    ),
    "media_gen": (
        "ФОТО И КАРТИНКИ: нарисовать с нуля → generate_image; отредактировать/убрать фон/перевести текст на фото → edit_image; "
        "обещаешь обработать будущее фото → сразу вызови expect_photo. Чек/выписка → add_finance_entries (>15 операций сначала спроси ask_user); одно фото еды без вопроса → hand_off(food)."
    ),
    "tg_secretary": (
        "TELEGRAM-СЕКРЕТАРЬ (ТОЛЬКО ЧТЕНИЕ + ЧЕРНОВИКИ): «кто писал / разбери чаты / что срочного в Telegram» → tg_unread_triage. "
        "«О чём договаривались с X / подними переписку с X / что писал X» → tg_chat_brief. "
        "НИКОГДА не отправляй сообщения в Telegram без отдельной явной команды владельца и подтверждения — давай короткую суть и готовый черновик."
    ),
}


def domain_rules(domains: set[str]) -> str:
    """Компактный набор специализированных правил только для активных доменов текущего хода."""
    ordered = [DOMAIN_RULES[d] for d in sorted(domains) if d in DOMAIN_RULES]
    return "\n".join(ordered)


def select_tools_and_domains(
    all_decls: list[dict[str, Any]],
    text: str,
    *,
    history: list[dict[str, Any]] | None = None,
    has_photo: bool = False,
    has_doc: bool = False,
    is_owner: bool = False,
) -> tuple[list[dict[str, Any]], set[str]]:
    """Отфильтровать декларации инструментов + вернуть активные домены.
    Сортировка по `name` каноническая — повышает попадание в Gemini Implicit Context Cache."""
    domains = detect_domains(text, has_photo=has_photo, has_doc=has_doc, is_owner=is_owner, fallback=False)
    # «удали вторую» после списка еды требует delete_calorie_logs, одного list_* мало.
    if history and len(text or "") <= 120 and (not domains or re.search(
        r"\b(?:а |тогда|нет\b|да\b|это|её|его|их\b|там\b|ещ[её]|друг|перв|втор|трет|последн|"
        r"удали|убери|исправ|поменяй|перенеси|повтори|сделай|давай|наоборот|o'chir|ochir|"
        r"birinchi|ikkinchi|uchinchi|oxirgi|uni\b|yana|ha\b|yo'q|o'zgartir|ertaga|kecha)", normalize(text)
    )):
        domains.update(_previous_domains(history, is_owner))
    if not domains:
        domains = detect_domains(text, is_owner=is_owner)
    allowed: set[str] = set(CORE_TOOLS)
    for dom in domains:
        allowed.update(DOMAIN_TOOLS.get(dom, ()))
    # Сохраняем инструменты недавних ходов для уточнений («нет, вторую», «ещё раз»)
    allowed.update(_recent_tool_names(history))
    if not is_owner:
        allowed -= OWNER_ONLY_TOOLS
    selected = sorted((d for d in all_decls if d.get("name") in allowed), key=lambda d: str(d.get("name") or ""))
    return selected, domains


def select_tools(
    all_decls: list[dict[str, Any]],
    text: str,
    *,
    history: list[dict[str, Any]] | None = None,
    has_photo: bool = False,
    has_doc: bool = False,
    is_owner: bool = False,
) -> list[dict[str, Any]]:
    """Отфильтровать декларации инструментов под текущий запрос + недавний контекст диалога."""
    selected, _ = select_tools_and_domains(
        all_decls, text, history=history, has_photo=has_photo, has_doc=has_doc, is_owner=is_owner,
    )
    return selected


def choose_tier(
    text: str,
    *,
    has_doc: bool = False,
    has_multi_photo: bool = False,
) -> tuple[str, int]:
    """Выбрать уровень модели и бюджет размышлений → ('pro' | 'smart', thinking_budget).
    Pro подключается на сложные аналитические/стратегические/файловые запросы (только пока есть бонус $300)."""
    clean = (text or "").strip()
    low = normalize(clean)
    if has_doc or has_multi_photo or "[файл:" in low:
        return "pro", 1536
    if len(clean) >= 150 or clean.count("?") >= 2:
        return "pro", 1536
    if any(hint in low for hint in _PRO_HINTS):
        return "pro", 1536
    if re.search(r"\b(затем|потом|после этого|а также|кейин|keyin|so'ng|then)\b", low):
        return "smart", 1024
    return "smart", 256


__all__ = [
    "select_tools", "select_tools_and_domains", "detect_domains", "choose_tier",
    "domain_rules", "DOMAIN_RULES", "CORE_TOOLS", "DOMAIN_TOOLS", "OWNER_ONLY_TOOLS",
]
