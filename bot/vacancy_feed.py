"""Автоподбор вакансий из чужих каналов (07.10): JES находит публичные каналы, читает их, отбирает только надёжные вакансии.

Его выбор: каналы ищет JES, он одобряет список; публикация — только после его «Опубликовать» (карточка в чате с картинкой).
Отбрасываем: нет контакта работодателя, просят деньги вперёд, работа за границей, нет зарплаты или условий
(«зарплата по собеседованию» — это зарплата, такое берём), а также MLM/крипта/аренда карт.

Читаем аккаунтом JES (caller.user_client): публичные каналы читаются без вступления — бана за вступления не боимся.
Здесь — логика и хранилище без aiogram; карточки и кнопки — в handlers/vacancy_feed.py.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import re
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import vacancy as vac
from .ai import VacancyData, VacancySection, vertex_only

logger = logging.getLogger(__name__)

TZ = timezone(timedelta(hours=5))
DEFAULT_CAP = 7                  # карточек в день (его выбор 07.10: по 7 вакансий в день)
CAPS = (3, 5, 7, 10, 15, 20, 30)
MIN_MEMBERS = 1500               # совсем маленькие каналы не предлагаем
MAX_AGE_H = 24                   # вакансии старше суток не берём: нужны только свежие (его просьба 08.10)
SEEN_DAYS = 30
NEW_HOURS = 24                   # не показанная вовремя вакансия протухает
CARD_DAYS = 7
SEND_FROM, SEND_TO = 8, 21       # карточки шлём только днём (Ташкент)
MAX_OPEN_CARDS = 1               # 07.10 («бот без остановки шлёт вакансии»): по одной — следующая только после его решения по открытой
PULL_LIMIT = 40
PULL_EVERY_S = 1500             # каналы читаем раз в ~25 минут, а время карточки проверяем чаще (воркер раз в 5 минут)
SOURCE_PAUSE_S = 2.0
SEARCH_PAUSE_S = 1.0
REQUIRE_SALARY = True            # «нет зарплаты» отбрасываем; «по договорённости/собеседованию» — это зарплата

KEYWORDS = ("vakansiya", "vakansiyalar", "ish bor", "ish e'lonlari", "bo'sh ish o'rinlari", "ishga taklif", "ish toshkent",
            "ish o'rinlari", "вакансии ташкент", "работа ташкент", "работа в узбекистане", "ish izlovchilar uchun",
            "ish kerak", "xodim kerak", "ishchi kerak", "ish topish", "rasmiy ish", "ish e'lon", "вакансии узбекистан", "ish bor toshkent")

# 07.10: каналы, которые он назвал сам, — берём сразу (он их уже одобрил); каждую вакансию из них он всё равно решает карточкой.
FAVORITE_SOURCES = ("vakansyuz_vacansyuz", "ishtopuz_rasmiy", "ish_keremi")
MAX_NEW_PER_SOURCE = 4           # столько неотправленных вакансий из одного канала в запасе хватит: дальше не оформляем (и не платим за нейросеть)


# ---------------------------------------------------------------- хранилище
_state: dict[str, Any] | None = None


def _dir() -> Path:
    from .tg_user import data_dir

    folder = data_dir() / "vacancy_feed"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _file() -> Path:
    from .tg_user import data_dir

    return data_dir() / "vacancy_feed.json"


def load() -> dict[str, Any]:
    global _state
    if _state is None:
        _state = {}
        try:
            _state = json.loads(_file().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            _state = {}
        for key, default in (("enabled", True), ("cap", DEFAULT_CAP), ("sources", {}), ("seen", {}),
                             ("published", {}), ("queue", {}), ("daily", {}), ("designs", []), ("flood_until", 0.0), ("last_discovery", 0.0),
                             ("cfg", {}), ("own", []), ("hold_until", 0.0), ("hold_post", 0), ("last_feed_post", 0.0), ("last_card", 0.0), ("guard_cursor", 0),
                             ("ads_log", []), ("dm_cards", {})):
            _state.setdefault(key, default)
        if not _state.get("hold_v2"):
            # 07.10: раньше защиту включал любой чужой пост в канале (и бесплатный) — прежние «платные» отметки недействительны
            _state["hold_until"], _state["hold_post"], _state["hold_v2"] = 0.0, 0, True
    return _state


def save() -> None:
    path = _file()
    tmp = path.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps(load(), ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        logger.warning("vacancy_feed: не сохранил состояние", exc_info=True)


def reset_cache() -> None:
    """Для тестов."""
    global _state
    _state = None


def note_dm_cards(chat_id: int, ids: list[int]) -> None:
    """Запомнить message_id карточек вакансий в личке, чтобы «🧹 Очистить чат» удалил их даже после перезапуска."""
    clean = [int(i) for i in (ids or []) if i]
    if not clean:
        return
    dm = load().setdefault("dm_cards", {})
    key = str(int(chat_id))
    cur = [int(x) for x in dm.get(key) or [] if x not in clean]
    dm[key] = (cur + clean)[-50:]
    save()


def forget_dm_cards(chat_id: int, ids: list[int]) -> None:
    clean = {int(i) for i in (ids or []) if i}
    if not clean:
        return
    dm = load().setdefault("dm_cards", {})
    key = str(int(chat_id))
    if key in dm:
        dm[key] = [int(x) for x in dm[key] if int(x) not in clean]
        save()


def pop_dm_cards(chat_id: int) -> list[int]:
    """Вернуть и очистить все сохранённые message_id карточек вакансий в личке (включая открытые carded)."""
    st = load()
    dm = st.setdefault("dm_cards", {})
    key = str(int(chat_id))
    found: list[int] = [int(x) for x in dm.pop(key, []) if x]
    changed = bool(found)
    for cand in (st.get("queue") or {}).values():
        c_chat = cand.get("chat_id")
        if c_chat is not None and int(c_chat) != int(chat_id):
            continue
        c_ids = [int(x) for x in (cand.get("card_ids") or []) if x]
        if c_ids:
            for mid in c_ids:
                if mid not in found:
                    found.append(mid)
            cand["card_ids"] = []
            if cand.get("status") == "carded":
                cand["status"] = "skipped"
            changed = True
    if changed:
        save()
    return found


PEAK_SLOTS: tuple[tuple[int, int], ...] = ((9, 30), (12, 30), (16, 0), (19, 0))


def next_peak_slot(now_ts: float | None = None) -> float:
    """Ближайший свободный пиковый слот публикации в @ishdasiz (Ташкент: 09:30, 12:30, 16:00, 19:00),
    с учётом окна публикации, интервала `gap_min`, защиты платного поста и уже запланированных постов."""
    now_t = float(now_ts if now_ts is not None else time.time())
    st = load()
    earliest = max(now_t + 900.0, float(st.get("hold_until") or 0.0) + 60.0)
    min_gap_s = max(60, int(cfg("gap_min"))) * 60.0
    start_h, end_h = window()
    taken = [
        float(c.get("publish_at") or 0.0)
        for c in (st.get("queue") or {}).values()
        if c.get("status") == "scheduled" and float(c.get("publish_at") or 0.0) > now_t
    ]
    now_dt = datetime.fromtimestamp(now_t, TZ)
    for day_off in range(0, 8):
        day = now_dt.date() + timedelta(days=day_off)
        for hh, mm in PEAK_SLOTS:
            if not (start_h <= hh < end_h or (hh == end_h and mm == 0)):
                continue
            slot_dt = datetime(day.year, day.month, day.day, hh, mm, tzinfo=TZ)
            slot_ts = slot_dt.timestamp()
            if slot_ts < earliest:
                continue
            if any(abs(slot_ts - t_old) < min_gap_s for t_old in taken):
                continue
            return slot_ts
    return earliest + min_gap_s


def format_slot_label(ts: float, *, now_ts: float | None = None) -> str:
    now_dt = datetime.fromtimestamp(float(now_ts if now_ts is not None else time.time()), TZ)
    slot_dt = datetime.fromtimestamp(float(ts), TZ)
    if slot_dt.date() == now_dt.date():
        return f"сегодня в {slot_dt:%H:%M}"
    if slot_dt.date() == (now_dt.date() + timedelta(days=1)):
        return f"завтра в {slot_dt:%H:%M}"
    return f"{slot_dt:%d.%m} в {slot_dt:%H:%M}"


def schedule_candidate(cand: dict[str, Any], *, publish_at: float | None = None) -> float:
    """Поставить вакансию в умную очередь публикации на ближайший свободный пиковый слот."""
    slot = float(publish_at) if publish_at is not None else next_peak_slot()
    cand["status"] = "scheduled"
    cand["publish_at"] = slot
    cand["pinned_slot"] = True
    save()
    return slot


def queue_manual_vacancy(vdata: VacancyData, image: bytes | str, *, chat_id: int) -> tuple[dict[str, Any], float]:
    """Поставить вручную оформленную вакансию в общую очередь отложенной публикации."""
    raw_key = f"m:{time.time()}:{vdata.headline}:{vdata.phone or vdata.telegram or ''}"
    cid = "m_" + hashlib.sha1(raw_key.encode("utf-8")).hexdigest()[:10]
    cand: dict[str, Any] = {
        "id": cid,
        "source": "manual",
        "url": "",
        "chat_id": int(chat_id),
        "data": data_to_dict(vdata),
        "has_image": True,
        "ts": time.time(),
        "card_ids": [],
    }
    if isinstance(image, bytes):
        image_path(cid).write_bytes(image)
    elif isinstance(image, str):
        cand["file_id"] = image
    load().setdefault("queue", {})[cid] = cand
    slot = schedule_candidate(cand)
    return cand, slot


def image_path(cid: str) -> Path:
    return _dir() / f"{cid}.jpg"


def _today() -> str:
    return datetime.now(TZ).date().isoformat()


# ---------------------------------------------------------------- признаки обмана
def _norm(text: str) -> str:
    low = (text or "").lower().replace("ё", "е")
    for ch in "ʻʼ‘’`´‛′":
        low = low.replace(ch, "'")
    return re.sub(r"\s+", " ", low)


def _rx(*parts: str) -> re.Pattern[str]:
    return re.compile("|".join(parts))


# деньги вперёд (RU/UZ, лат. и кирилл.)
_UPFRONT = _rx(
    r"залог", r"депозит", r"предоплат", r"вступительн\w* взнос", r"стартов\w* (?:взнос|капитал|пакет)", r"\bвзнос",
    r"оплат\w* (?:за )?(?:оформлен|обучен|документ|регистрац|курс|стажировк|форм|спецодежд|анкет|страховк|медкниж|визы)",
    r"платн\w* (?:обучен|курс|стажировк|тренинг)", r"купить (?:набор|комплект|товар|форму|пакет)",
    r"внести (?:деньги|сумму|плату|оплату)", r"инвестиц", r"вложить",
    r"\bzalog", r"depozit", r"oldindan (?:to'lov|pul|to'lash)", r"to'lov qilish kerak", r"pul to'lash kerak", r"pul to'la",
    r"pulli (?:o'qish|kurs|trening|o'quv)", r"kirish (?:to'lov|badal|puli)", r"ro'yxatdan o'tish uchun (?:to'lov|pul)",
    r"(?:rasmiylashtirish|hujjat|viza|sertifikat)\w* uchun (?:to'lov|pul|badal)", r"investitsiya", r"sarmoya",
    r"тўлов қилиш", r"олдиндан тўлов", r"\bзалог", r"инвестиция",
)
# MLM, крипта, ставки, аренда карт, «лёгкие деньги»
_SCAM = _rx(
    r"сетев\w+ маркетинг", r"\bmlm\b", r"network marketing", r"tarmoq(?:li)? marketing", r"пирамид", r"piramida",
    r"пассивн\w+ доход", r"passiv daromad", r"быстр\w+ деньги", r"tez pul", r"без вложени", r"vlojenie?siz",
    r"крипт", r"kripto", r"bitcoin", r"форекс", r"\bforex\b", r"трейдинг", r"\btrading\b", r"бинарн", r"binary option",
    r"ставки на спорт", r"букмекер", r"bukmeker", r"казино", r"kazino", r"1xbet", r"mostbet",
    r"дроппер", r"dropper", r"аренд\w* (?:банковск\w* )?карт", r"сда\w+ (?:банковск\w* )?карт", r"карт\w* в аренд", r"karta(?:ngiz)? ijara", r"kartani ijaraga",
    r"заработок в интернете", r"онлайн.?заработок", r"onlayn pul ishlash", r"internetda pul ishlash",
)
# работа не в Узбекистане: страны, города, виза, вахта
_ABROAD = _rx(
    r"\bкоре[яеию]\b", r"южн\w+ коре", r"koreya\w*", r"\bseul\b", r"\bсеул",
    r"\bросси[яиюе]\b", r"\bроссией\b", r"rossiya\w*", r"moskva\w*", r"москв", r"санкт-?петербург", r"\bпитер", r"подмосков", r"\bрф\b",
    r"\bпольш", r"polsha\w*", r"\bгермани", r"germaniya\w*", r"\bтурци", r"turkiya\w*", r"istanbul", r"стамбул",
    r"\bоаэ\b", r"\bbaa\b", r"dubay\w*", r"dubai", r"\bдуба[йяеи]", r"абу-?даби", r"эмират", r"emirat",
    r"казахстан", r"qozog'?iston\w*", r"\bалмат\w", r"almat[iy]", r"\bастан\w", r"shymkent", r"шымкент",
    r"киргиз", r"qirg'?iz", r"бишкек", r"bishkek", r"япони", r"yaponiya\w*", r"\bлитв", r"litva", r"чехи", r"chexiya",
    r"сербия", r"serbiya", r"\bкатар\b", r"\bqatar\b", r"саудов", r"saudiya", r"\bизраил", r"isroil", r"\bсша\b", r"\bамерик[аеуи]\b",
    r"amerika\w*", r"канад[аеуы]", r"\bангли[яеию]\b", r"angliya", r"лондон", r"франци", r"fransiya", r"италии", r"italiya", r"испани", r"ispaniya",
    r"хорвати", r"xorvatiya", r"венгри", r"vengriya", r"румыни", r"ruminiya", r"болгари", r"bolgariya", r"словаки", r"slovakiya",
    r"латви", r"latviya", r"эстони", r"estoniya", r"финлянди", r"finlyandiya", r"швеци", r"shvetsiya", r"норвегии", r"голланди",
    r"niderlandiya", r"беларус", r"belarus", r"азербайджан", r"ozarbayjon", r"грузии", r"gruziya", r"малайзи", r"malayziya",
    r"сингапур", r"singapur", r"\bкита[йяюе]\b", r"xitoy", r"таиланд", r"tailand", r"египет", r"\bвахт(?:а|у|е|ой)\b", r"вахтов", r"\bvaxta\b",
    r"за границ", r"за рубеж", r"xorijda", r"chet el(?:da|ga|dan|lik)", r"\bviza\b", r"\bvisa\b", r"\bвиза\b", r"визов", r"work permit",
    r"relokac", r"ish vizasi",
)

_ADMINISH = re.compile(r"admin|adm_|_adm\b|reklam|\bads?\b|support|ishdasiz|kanal_?admin|menejer_?kanal", re.IGNORECASE)
_HANDLE = re.compile(r"(?:https?://)?t\.me/([A-Za-z0-9_]{4,})|(?<![\w.])@([A-Za-z0-9_]{4,})", re.IGNORECASE)
_SALARY_AMOUNT = re.compile(r"\d[\d\s.,]*\s*(?:so'?m|сум|sum|usd|\$|млн|mln|ming|тыс|k\b|%)|\$\s?\d|(?:maosh|oylik|ish haqi|зарплат|оклад)\w*\W{0,12}\d")
_SALARY_NEGOTIABLE = re.compile(r"kelishiladi|kelishuv|suhbat|по договор|по собеседован|договорн|обсуждается")


def hard_flags(text: str) -> list[str]:
    """Надёжные тревожные признаки по тексту — без нейросети. → теги: upfront | scam | abroad."""
    low = _norm(text)
    flags = []
    if _UPFRONT.search(low):
        flags.append("upfront")
    if _SCAM.search(low):
        flags.append("scam")
    if _ABROAD.search(low):
        flags.append("abroad")
    return flags


FLAG_TEXT = {"upfront": "просят деньги вперёд", "scam": "признаки обмана (MLM/крипта/карты)", "abroad": "работа за границей"}


def employer_contacts(text: str, source: str = "") -> tuple[list[str], list[str]]:
    """Телефоны и @ники, которые могут быть контактом работодателя (без админа канала-источника и рекламы)."""
    phones = vac.extract_phones(text or "")
    handles: list[str] = []
    src = (source or "").lower().lstrip("@")
    for match in _HANDLE.finditer(text or ""):
        name = (match.group(1) or match.group(2) or "").lower()
        if not name or name == src or name in handles or name.startswith("joinchat") or _ADMINISH.search(name):
            continue
        handles.append(name)
    return phones, handles


def salary_hint(text: str) -> str:
    low = _norm(text)
    if _SALARY_AMOUNT.search(low):
        return "amount"
    if _SALARY_NEGOTIABLE.search(low):
        return "negotiable"
    return "none"


@dataclass
class Verdict:
    ok: bool
    reasons: list[str] = field(default_factory=list)
    salary: str = "none"


def judge(raw_text: str, assessment: dict[str, Any] | None, source: str = "") -> Verdict:
    """Брать или нет. assessment — ответ ai.assess_vacancy (факты из текста); решение принимаем здесь."""
    a = assessment or {}
    reasons: list[str] = []
    flags = hard_flags(raw_text)
    if a.get("abroad") is True and "abroad" not in flags:
        flags.append("abroad")
    if a.get("pay_upfront") is True and "upfront" not in flags:
        flags.append("upfront")
    if (a.get("scam_signals") or a.get("salary_unrealistic") is True) and "scam" not in flags:
        flags.append("scam")
    reasons += [FLAG_TEXT[f] for f in ("abroad", "upfront", "scam") if f in flags]
    if a.get("is_vacancy") is False:
        reasons.append("не вакансия")

    phones, handles = employer_contacts(raw_text, source)
    kind = str(a.get("contact_kind") or "").lower()
    if kind == "admin_or_ad":
        reasons.append("контакт админа канала, а не работодателя")
    elif not phones and not handles:
        reasons.append("нет контакта работодателя")

    salary = str(a.get("salary") or "").lower()
    if salary not in {"amount", "negotiable"}:
        salary = salary_hint(raw_text)
    if cfg("require_salary") and salary not in {"amount", "negotiable"}:
        reasons.append("нет зарплаты")
    if not a.get("has_conditions"):
        reasons.append("нет условий (график, обязанности, требования)")
    return Verdict(ok=not reasons, reasons=reasons, salary=salary)


def quick_check(text: str, source: str = "") -> bool:
    """Дёшево, без нейросети: годится ли пост на вид (для оценки канала при поиске)."""
    if not prefilter(text)[0]:
        return False
    if hard_flags(text):
        return False
    phones, handles = employer_contacts(text, source)
    return bool(phones or handles) and salary_hint(text) != "none"


# ---------------------------------------------------------------- отпечатки и очередь
def fingerprint(text: str) -> str:
    base = re.sub(r"[\W_]+", "", _norm(text))[:500]
    return hashlib.sha1(base.encode("utf-8")).hexdigest()[:16]


def content_key(data: VacancyData) -> str:
    """Одна и та же вакансия из двух каналов: те же телефоны + та же должность."""
    digits = sorted(re.sub(r"\D", "", p)[-9:] for p in re.split(r"\s*\|\s*", data.phone or "") if p.strip())
    head = re.sub(r"[\W_]+", "", _norm(data.headline))
    return hashlib.sha1(("|".join(digits) + "#" + head).encode("utf-8")).hexdigest()[:16] if (digits or data.telegram) else ""


def prefilter(text: str) -> tuple[bool, str]:
    text = (text or "").strip()
    if len(text) < 80:
        return False, "короткий пост"
    if len(text) > 3500:
        return False, "слишком длинный"
    if not vac.looks_like_vacancy(text):
        return False, "не похоже на вакансию"
    if len(set(vac.extract_phones(text))) > 3 or len(re.findall(r"kerak|требуется|ищем", _norm(text))) > 6:
        return False, "подборка нескольких вакансий"
    return True, ""


def data_to_dict(data: VacancyData) -> dict[str, Any]:
    return asdict(data)


def data_from_dict(raw: dict[str, Any]) -> VacancyData:
    body = dict(raw)
    body["extra_sections"] = [VacancySection(title=s["title"], items=list(s.get("items") or [])) for s in body.get("extra_sections") or []]
    return VacancyData(**body)


def fix_contacts(data: VacancyData, raw_text: str, source: str) -> VacancyData:
    """После разбора: @ник не должен быть ником канала-источника или рекламы (обычный разбор берёт первый @ник в тексте)."""
    _, handles = employer_contacts(f"{data.telegram or ''} {raw_text}", source)
    given = vac.username_from_telegram(data.telegram)
    if given and given.lower() in handles:
        return data
    data.telegram = f"@{handles[0]}" if handles else None
    return data


def score(data: VacancyData, verdict: Verdict, source_ok: float = 0.5) -> int:
    pts = 40
    pts += 15 if verdict.salary == "amount" else 5
    pts += 8 if data.company else 0
    pts += 6 if data.address else 0
    pts += 6 if data.schedule else 0
    pts += min(12, 3 * (len(data.requirements) + len(data.duties) + len(data.benefits)))
    pts += 6 if data.phone and data.telegram else 0
    pts += int(10 * max(0.0, min(1.0, source_ok)))
    return min(100, pts)


# ---------------------------------------------------------------- источники
def sources(status: str | None = None) -> dict[str, dict[str, Any]]:
    items = load()["sources"]
    return {k: v for k, v in items.items() if status is None or v.get("status") == status}


def add_pending(name: str, info: dict[str, Any]) -> bool:
    items = load()["sources"]
    if name in items:
        return False
    items[name] = {**info, "status": "pending", "last_id": 0, "found": datetime.now(TZ).isoformat(timespec="seconds"),
                   "stats": {"seen": 0, "queued": 0, "rejected": 0, "reasons": {}}}
    save()
    return True


def ensure_favorites() -> bool:
    """Названные им каналы — в работе сразу. Те, что он потом убрал (rejected), не возвращаем. True — добавили новые
    (тогда заодно пора искать другие каналы: время последнего поиска сбрасываем)."""
    items = load()["sources"]
    added = False
    for name in FAVORITE_SOURCES:
        if name in items:
            continue
        items[name] = {"title": name, "members": 0, "status": "approved", "favorite": True, "last_id": 0,
                       "found": datetime.now(TZ).isoformat(timespec="seconds"),
                       "stats": {"seen": 0, "queued": 0, "rejected": 0, "reasons": {}}}
        added = True
    if added:
        load()["last_discovery"] = 0.0
        save()
    return added


def set_source_status(name: str, status: str) -> bool:
    item = load()["sources"].get(name)
    if item is None:
        return False
    item["status"] = status
    save()
    return True


def source_quality(name: str) -> float:
    """Доля принятых из всего, что мы оценили в канале (0.5 — пока мало данных)."""
    st = (load()["sources"].get(name) or {}).get("stats") or {}
    done = int(st.get("queued") or 0) + int(st.get("rejected") or 0)
    return 0.5 if done < 5 else int(st.get("queued") or 0) / done


def _bump(name: str, key: str, reasons: list[str] | None = None) -> None:
    st = load()["sources"].get(name, {}).setdefault("stats", {"seen": 0, "queued": 0, "rejected": 0, "reasons": {}})
    st[key] = int(st.get(key) or 0) + 1
    for reason in reasons or []:
        st["reasons"][reason] = int(st["reasons"].get(reason) or 0) + 1


# ---------------------------------------------------------------- очередь кандидатов
def candidates(status: str | None = None) -> list[dict[str, Any]]:
    return [c for c in load()["queue"].values() if status is None or c.get("status") == status]


def get_candidate(cid: str) -> dict[str, Any] | None:
    return load()["queue"].get(cid)


def drop_candidate(cid: str) -> None:
    load()["queue"].pop(cid, None)
    try:
        image_path(cid).unlink(missing_ok=True)
    except OSError:
        pass
    save()


def cards_today() -> int:
    return int(load()["daily"].get(_today()) or 0)


def note_card_sent() -> None:
    daily = load()["daily"]
    daily[_today()] = cards_today() + 1
    load()["last_card"] = time.time()
    for day in [d for d in daily if d < (datetime.now(TZ) - timedelta(days=10)).date().isoformat()]:
        daily.pop(day)
    save()


def card_wait_seconds(now_ts: float | None = None) -> float:
    """Сколько ещё ждать до следующей карточки по интервалу (card_gap_min)."""
    now_ts = now_ts if now_ts is not None else time.time()
    return max(0.0, float(cfg("card_gap_min")) * 60 - (now_ts - float(load()["last_card"])))


def next_card(now: datetime | None = None, *, force: bool = False, replace_open: bool = False) -> dict[str, Any] | None:
    """Лучший не показанный кандидат — если сейчас можно слать карточку. Правила «по одной и редко» (его просьба 07.10):
    включено, дневное окно, не чаще раза в card_gap_min минут, нет открытой карточки без ответа, лимит в день, не пока платный пост на топе.
    force — он сам нажал «Следующая вакансия»: все эти ограничения снимаются. replace_open — открытая карточка без ответа не мешает:
    раз пора, она будет заменена свежей (за это время она уже старше интервала)."""
    st = load()
    now = now or datetime.now(TZ)
    if not st["enabled"]:
        return None
    if not force:
        if not in_window(now) or hold_left(now.timestamp()) > 0 or card_wait_seconds(now.timestamp()) > 0:
            return None
        if cards_today() >= int(st["cap"]) or (not replace_open and len(candidates("carded")) >= MAX_OPEN_CARDS):
            return None
    now_ts = now.timestamp()
    fresh = sorted(candidates("new"), key=lambda c: (-rank(c, now_ts), str(c.get("created") or "")))
    return fresh[0] if fresh else None


def freshness_bonus(posted_ts: Any, now_ts: float | None = None) -> int:
    """Чем свежее пост источника, тем выше: до +15 (до 3 ч), +10 (до 8 ч), +5 (до 16 ч). Так в карточку попадает свежее и лучшее."""
    try:
        age_h = max(0.0, ((now_ts if now_ts is not None else time.time()) - float(posted_ts)) / 3600)
    except (TypeError, ValueError):
        return 0
    return 15 if age_h < 3 else 10 if age_h < 8 else 5 if age_h < 16 else 0


def rank(cand: dict[str, Any], now_ts: float | None = None) -> int:
    """Итоговая оценка для очереди: качество разбора + просмотры оригинала + свежесть."""
    return int(cand.get("score") or 0) + views_bonus(cand.get("views")) + freshness_bonus(cand.get("posted_ts"), now_ts)


def next_card_at(now: datetime | None = None) -> datetime | None:
    """Когда придёт следующая карточка: интервал от прошлой, не раньше окна и конца защиты платного поста; лимит дня исчерпан — завтра с начала окна."""
    st = load()
    if not st["enabled"]:
        return None
    now = now or datetime.now(TZ)
    at = max(now, datetime.fromtimestamp(float(st["last_card"]) + float(cfg("card_gap_min")) * 60, TZ))
    left = hold_left(now.timestamp())
    if left > 0:
        at = max(at, now + timedelta(seconds=left))
    start, end = window()
    if cards_today() >= int(st["cap"]) and at.date() == now.date():
        at = (now + timedelta(days=1)).replace(hour=start, minute=0, second=0, microsecond=0)
    if at.hour >= end:
        at = (at + timedelta(days=1)).replace(hour=start, minute=0, second=0, microsecond=0)
    elif at.hour < start:
        at = at.replace(hour=start, minute=0, second=0, microsecond=0)
    return at


def views_bonus(views: Any) -> int:
    """Просмотры оригинала — признак живой вакансии: до +15 к оценке (по логарифму, чтобы большие каналы не забивали остальные)."""
    try:
        count = max(0, int(views or 0))
    except (TypeError, ValueError):
        return 0
    return min(15, int(math.log10(count + 1) * 4))


def cleanup(now: datetime | None = None) -> None:
    now = now or datetime.now(TZ)
    st = load()
    for cand in list(st["queue"].values()):
        age = now - datetime.fromisoformat(cand["created"])
        limit = timedelta(hours=NEW_HOURS) if cand.get("status") == "new" else timedelta(days=CARD_DAYS)
        stale_post = (cand.get("status") == "new" and cand.get("posted_ts")
                      and now.timestamp() - float(cand["posted_ts"]) > MAX_AGE_H * 3600)     # сам пост в источнике уже старше суток
        if cand.get("status") in {"published", "skipped"} or age > limit or stale_post:
            drop_candidate(cand["id"])
    horizon = time.time() - SEEN_DAYS * 86400
    for bucket in ("seen", "published"):
        for key in [k for k, ts in st[bucket].items() if float(ts) < horizon]:
            st[bucket].pop(key)
    save()


def mark_handled(cand: dict[str, Any], status: str) -> None:
    """Опубликовано или пропущено — такую вакансию (по телефонам и должности) из другого канала больше не предлагаем."""
    st = load()
    key = cand.get("key")
    if key:
        st["published"][key] = time.time()
    cand["status"] = status
    save()


# ---------------------------------------------------------------- настройки, защита ленты
# 07.10, его просьбы: в день сколько и т.д. — настройки; платный пост, который он разместил сам, должен быть наверху ленты
# минимум 3 часа — пока он наверху, автоподбор ничего не публикует; реклама на запрещённые темы удаляется из канала.
PROTECT_MIN_HOURS = 3            # меньше нельзя — это условие, не пожелание
GAP_CHOICES = (60, 90, 120, 180)
CARD_GAP_CHOICES = (60, 120, 180, 240)   # минут между карточками
PROTECT_CHOICES = (3, 4, 5, 6)
AD_CATEGORIES = {
    "credit": "Кредиты и займы",
    "bank": "Банки и МФО",
    "bets": "Ставки, казино, крипта, форекс",
    "insure": "Страхование и инвестиции",
}


def _env_flag(name: str, default: bool = False) -> bool:
    import os

    raw = (os.getenv(name) or "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def _defaults() -> dict[str, Any]:
    # режима «сам размещает» нет: он потребовал, чтобы каждый пост спрашивали у него; картинка — всегда (фото обязательно с текстом)
    return {
        "window_from": SEND_FROM, "window_to": SEND_TO, "gap_min": 90, "card_gap_min": 120,
        "protect_hours": PROTECT_MIN_HOURS, "require_salary": REQUIRE_SALARY,
        "rich_channel": _env_flag("VACANCY_RICH_CHANNEL", False),
        "brand_banner": _env_flag("VACANCY_BRAND_BANNER", False),
        "lazy_banner": _env_flag("VACANCY_LAZY_BANNER", False),
        "off_designs": [], "ads_on": True, "ads_mode": "delete",
        "ads_cats": {"credit": True, "bank": False, "bets": True, "insure": True},
    }


def cfg(key: str) -> Any:
    """Настройка: то, что он менял, иначе значение по умолчанию (оно берётся из констант модуля в момент вызова)."""
    return load()["cfg"].get(key, _defaults()[key])


def set_cfg(key: str, value: Any) -> None:
    if key == "protect_hours":
        value = max(PROTECT_MIN_HOURS, int(value))
    load()["cfg"][key] = value
    save()


def toggle_ad_category(name: str) -> bool:
    cats = dict(cfg("ads_cats"))
    cats[name] = not cats.get(name, False)
    set_cfg("ads_cats", cats)
    return cats[name]


def toggle_design(design_id: str) -> bool:
    """True — дизайн теперь включён."""
    off = set(cfg("off_designs"))
    off.symmetric_difference_update({design_id})
    set_cfg("off_designs", sorted(off))
    return design_id not in off


def allowed_designs() -> set[str]:
    from . import vacancy as v

    off = set(cfg("off_designs"))
    ids = {d["id"] for d in v.DESIGNS} - off
    return ids or {d["id"] for d in v.DESIGNS}


def window() -> tuple[int, int]:
    return int(cfg("window_from")), int(cfg("window_to"))


def in_window(now: datetime) -> bool:
    start, end = window()
    return start <= now.hour < end


def mark_own(ids: list[int]) -> None:
    """Сообщения, которые канал получил от нас (автоподбор или оформление вакансии у бота) — их не принимаем за чужие посты."""
    own = load()["own"]
    for mid in ids:
        if mid and mid not in own:
            own.append(int(mid))
    del own[:-400]
    save()


def is_own(mid: int) -> bool:
    return int(mid) in load()["own"]


def protect_seconds() -> float:
    return max(PROTECT_MIN_HOURS, int(cfg("protect_hours"))) * 3600.0


def hold_left(now_ts: float | None = None) -> float:
    return max(0.0, float(load()["hold_until"]) - (now_ts if now_ts is not None else time.time()))


def note_manual_post(post_ts: float, mid: int = 0) -> bool:
    """Платный пост (заказ на размещение), который он разместил, — он должен постоять наверху не меньше защитного срока: пока он там,
    новые карточки не шлём. Платным пост считается ТОЛЬКО по его отметке (07.10: раньше бот принимал за платный любой чужой пост в канале,
    и бесплатные тоже): кнопка «💰 Платный пост» в боте или «💰 Платный пост размещён» в разделе защиты. True — защита продлена."""
    until = post_ts + protect_seconds()
    st = load()
    if until > float(st["hold_until"]):
        st["hold_until"], st["hold_post"] = until, int(mid)
        save()
        return True
    return False


def clear_hold() -> None:
    """Снять защиту (отметил платным по ошибке)."""
    st = load()
    st["hold_until"], st["hold_post"] = 0.0, 0
    save()


def note_feed_post(now_ts: float | None = None) -> None:
    load()["last_feed_post"] = now_ts if now_ts is not None else time.time()
    save()


def seconds_to_window(now: datetime) -> float:
    start, end = window()
    if start <= now.hour < end:
        return 0.0
    nxt = now.replace(hour=start, minute=0, second=0, microsecond=0)
    if now.hour >= end:
        nxt += timedelta(days=1)
    return max(0.0, (nxt - now).total_seconds())


def publish_gate(now: datetime | None = None, *, respect_schedule: bool = True) -> tuple[bool, str, float]:
    """Можно ли публиковать в канал прямо сейчас. → (можно, причина, сколько секунд ждать).
    hold — платный пост наверху (всегда); gap/window/cap — расписание автоподбора (respect_schedule=False — для его ручной кнопки)."""
    now = now or datetime.now(TZ)
    left = hold_left(now.timestamp())
    if left > 0:
        return False, "hold", left
    if respect_schedule:
        gap = float(cfg("gap_min")) * 60 - (now.timestamp() - float(load()["last_feed_post"]))
        if gap > 0:
            return False, "gap", gap
        if not in_window(now):
            return False, "window", seconds_to_window(now)
        if cards_today() >= int(load()["cap"]):
            tomorrow = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
            return False, "cap", (tomorrow - now).total_seconds()
    return True, "", 0.0


def human_wait(seconds: float) -> str:
    minutes = int(seconds // 60) + (1 if seconds % 60 else 0)
    hours, minutes = divmod(minutes, 60)
    return f"{hours} ч {minutes} мин" if hours else f"{minutes} мин"


CHANNEL_PHONE_DAYS = 21          # телефон из поста нашего канала столько дней считаем «уже выложено»


def _phone_keys(text: str) -> set[str]:
    return {re.sub(r"\D", "", p)[-9:] for p in vac.extract_phones(text or "")}


def note_channel_phones(text: str, ts: float | None = None) -> None:
    """Телефоны вакансии, стоящей в нашем канале (его ручной пост или наш) — такую же из чужих каналов не предлагаем."""
    keys = _phone_keys(text)
    if not keys:
        return
    seen = load().setdefault("channel_phones", {})
    stamp = float(ts if ts is not None else time.time())
    for key in keys:
        seen[key] = max(stamp, float(seen.get(key) or 0))
    horizon = time.time() - CHANNEL_PHONE_DAYS * 86400
    for key in [k for k, v in seen.items() if float(v) < horizon]:
        seen.pop(key)


def in_channel(text: str) -> bool:
    """Вакансия с таким телефоном уже стоит в нашем канале."""
    seen = load().get("channel_phones") or {}
    return any(key in seen for key in _phone_keys(text))


def log_ad(entry: dict[str, Any]) -> None:
    log = load()["ads_log"]
    log.insert(0, entry)
    del log[30:]
    save()


# ---------------------------------------------------------------- разбор одного поста
async def consider(raw_text: str, *, source: str, msg_id: int, ai: Any | None = None, now: datetime | None = None,
                   views: int = 0, posted: datetime | None = None) -> tuple[str, Any]:
    """Один пост из канала → ("skip", причина) | ("reject", [причины]) | ("queued", кандидат) | ("error", текст).
    Дорогое (оформление поста) — только если проверка прошла. Ошибка нейросети отпечаток не записывает: попробуем на следующем круге."""
    if ai is None:
        from .context import ai as ai_service

        ai = ai_service
    st = load()
    ok, why = prefilter(raw_text)
    if not ok:
        return "skip", why
    fp = fingerprint(raw_text)
    if fp in st["seen"]:
        return "skip", "уже видели"
    if in_channel(raw_text):
        return "skip", "уже есть в нашем канале"
    _bump(source, "seen")
    try:
        with vertex_only():
            assessment = await ai.assess_vacancy(raw_text)
    except Exception as exc:
        logger.warning("vacancy_feed: проверка %s/%s не вышла: %s", source, msg_id, exc)
        return "error", str(exc)[:120]
    st["seen"][fp] = time.time()
    verdict = judge(raw_text, assessment, source)
    if not verdict.ok:
        _bump(source, "rejected", verdict.reasons)
        save()
        return "reject", verdict.reasons
    try:
        with vertex_only():
            data = await ai.rewrite_vacancy(raw_text, default_region_tag=vac.VACANCY_DEFAULT_REGION_TAG)
    except Exception as exc:
        logger.warning("vacancy_feed: оформление %s/%s не вышло: %s", source, msg_id, exc)
        st["seen"].pop(fp, None)
        return "error", str(exc)[:120]
    scene = data.image_prompt
    data = vac.finalize(data, raw_text)
    data = fix_contacts(data, raw_text, source)
    if not data.phone and not data.telegram:
        _bump(source, "rejected", ["нет контакта работодателя"])
        save()
        return "reject", ["нет контакта работодателя"]
    key = content_key(data)
    if key and (key in st["published"] or any(c.get("key") == key for c in st["queue"].values())):
        save()
        return "skip", "такая вакансия уже есть"
    now = now or datetime.now(TZ)
    cid = hashlib.sha1(f"{source}/{msg_id}".encode()).hexdigest()[:10]
    cand = {"id": cid, "source": source, "msg_id": msg_id, "url": f"https://t.me/{source}/{msg_id}", "status": "new",
            "created": now.isoformat(timespec="seconds"), "key": key, "scene": scene or "", "regen": 0,
            "views": int(views or 0), "posted_ts": _ts(posted), "salary": verdict.salary, "score": score(data, verdict, source_quality(source)), "data": data_to_dict(data),
            "reason": str(assessment.get("reason") or "")[:80]}
    st["queue"][cid] = cand
    _bump(source, "queued")
    save()
    return "queued", cand


# ---------------------------------------------------------------- Telegram (JES)
class FeedUnavailable(RuntimeError):
    """JES не в сети или Telegram просит подождать."""


def _flood_seconds(exc: Exception) -> int | None:
    seconds = getattr(exc, "seconds", None)
    return int(seconds) if type(exc).__name__ == "FloodWaitError" and seconds else None


def _client() -> Any:
    from . import caller

    client = caller.user_client()
    if client is None:
        raise FeedUnavailable("аккаунт JES сейчас не в сети")
    wait = float(load().get("flood_until") or 0) - time.time()
    if wait > 0:
        raise FeedUnavailable(f"Telegram просит подождать ещё {int(wait // 60) + 1} мин")
    return client


def _flood(exc: Exception) -> None:
    seconds = _flood_seconds(exc)
    if seconds is None:
        return
    load()["flood_until"] = time.time() + seconds + 30
    save()
    logger.warning("vacancy_feed: Telegram просит подождать %s с", seconds)
    raise FeedUnavailable(f"Telegram просит подождать {seconds // 60 + 1} мин") from exc


async def fetch_posts(client: Any, name: str, *, last_id: int = 0, limit: int = PULL_LIMIT) -> list[dict[str, Any]]:
    """Последние посты публичного канала (без вступления): id, текст, дата. Новые первыми."""
    try:
        entity = await client.get_entity(name)
        posts = []
        async for message in client.iter_messages(entity, limit=limit, min_id=last_id):
            text = (getattr(message, "message", None) or getattr(message, "text", None) or "").strip()
            posts.append({"id": int(message.id), "text": text, "date": getattr(message, "date", None),
                          "views": int(getattr(message, "views", 0) or 0)})
        return posts
    except Exception as exc:
        _flood(exc)
        raise


def _ts(date: datetime | None) -> float:
    """Время поста источника (unix) или 0, если неизвестно."""
    if date is None:
        return 0.0
    if date.tzinfo is None:
        date = date.replace(tzinfo=timezone.utc)
    return date.timestamp()


def _age_hours(date: datetime | None, now: datetime) -> float:
    if date is None:
        return 0.0
    if date.tzinfo is None:
        date = date.replace(tzinfo=timezone.utc)
    return (now - date).total_seconds() / 3600


async def pull_source(client: Any, name: str, ai: Any | None = None, now: datetime | None = None) -> dict[str, int]:
    """Прочитать новые посты одного канала и разобрать — СНАЧАЛА САМЫЕ СВЕЖИЕ (его просьба 08.10: не копить список в сотню, а брать свежее и
    лучшее). Старше суток не берём, из одного канала в запасе не больше MAX_NEW_PER_SOURCE. → счётчики.
    last_id уходит вперёд на самый новый пост круга; при ошибке нейросети остаётся прежним — весь круг повторится (уже разобранное не платное)."""
    now = now or datetime.now(TZ)
    src = load()["sources"][name]
    last_id = int(src.get("last_id") or 0)
    posts = await fetch_posts(client, name, last_id=last_id)
    counts = {"posts": len(posts), "queued": 0, "rejected": 0, "skipped": 0, "errors": 0}
    failed = False
    for post in sorted(posts, key=lambda p: p["id"], reverse=True):
        if _age_hours(post["date"], now) > MAX_AGE_H:
            counts["skipped"] += 1
            continue
        if sum(1 for c in candidates("new") if c.get("source") == name) >= MAX_NEW_PER_SOURCE:
            counts["skipped"] += 1               # запаса из этого канала хватает: остальное старше и нам не нужно
            continue
        result, _ = await consider(post["text"], source=name, msg_id=post["id"], ai=ai, now=now, views=int(post.get("views") or 0),
                                   posted=post["date"])
        if result == "error":
            counts["errors"] += 1
            failed = True
            break
        counts[{"queued": "queued", "reject": "rejected"}.get(result, "skipped")] += 1
    if not failed and posts:
        src["last_id"] = max(last_id, max(p["id"] for p in posts))
    src["last_pull"] = now.isoformat(timespec="seconds")
    save()
    return counts


async def pull_all(ai: Any | None = None, now: datetime | None = None) -> dict[str, Any]:
    """Круг по одобренным каналам. FeedUnavailable — наружу (воркер подождёт)."""
    client = _client()
    total = {"sources": 0, "queued": 0, "rejected": 0, "errors": 0}
    approved = sources("approved")
    for name in sorted(approved, key=lambda n: not approved[n].get("favorite")):      # сначала каналы, которые он назвал сам
        try:
            counts = await pull_source(client, name, ai, now)
        except FeedUnavailable:
            raise
        except Exception as exc:
            src_obj = load()["sources"][name]
            msg = str(exc)
            permanent = (
                "no user has" in msg.lower()
                or "username not occupied" in msg.lower()
                or "username invalid" in msg.lower()
                or type(exc).__name__ in {"UsernameNotOccupiedError", "UsernameInvalidError", "ChannelPrivateError"}
            )
            fails = int(src_obj.get("fail_count") or 0) + 1
            src_obj["fail_count"] = fails
            src_obj["error"] = f"{type(exc).__name__}"
            if permanent and fails >= 3:
                src_obj["status"] = "rejected"
                src_obj["error"] = f"auto-disabled: {type(exc).__name__}"
                logger.warning("vacancy_feed: канал @%s отключён после %d сбоев (%s: %s)", name, fails, type(exc).__name__, exc)
            else:
                logger.warning("vacancy_feed: канал @%s не прочитался (%d): %s: %s", name, fails, type(exc).__name__, exc)
            save()
            continue
        load()["sources"][name].pop("error", None)
        load()["sources"][name].pop("fail_count", None)
        total["sources"] += 1
        for key in ("queued", "rejected", "errors"):
            total[key] += counts[key]
        await asyncio.sleep(SOURCE_PAUSE_S)
    return total


async def discover(*, own_channel: str = "", limit_new: int = 6) -> list[dict[str, Any]]:
    """Поиск публичных каналов с вакансиями по ключевым словам. Оценка без нейросети: сколько из последних постов — вакансии
    и сколько из них проходят проверку. Новые попадают в «ждут решения»; в работу идут только после его «ок»."""
    client = _client()
    try:
        from telethon.tl.functions.channels import GetFullChannelRequest  # type: ignore
        from telethon.tl.functions.contacts import SearchRequest  # type: ignore
    except ImportError as exc:  # pragma: no cover
        raise FeedUnavailable("не установлен telethon") from exc
    known = set(load()["sources"])
    own = own_channel.lower().lstrip("@")
    found: dict[str, Any] = {}
    for word in KEYWORDS:
        try:
            result = await client(SearchRequest(q=word, limit=25))
        except Exception as exc:
            _flood(exc)
            logger.warning("vacancy_feed: поиск «%s» не вышел: %s", word, exc)
            continue
        for chat in getattr(result, "chats", []) or []:
            username = (getattr(chat, "username", None) or "").lower()
            if (not username or not getattr(chat, "broadcast", False) or getattr(chat, "megagroup", False)
                    or username in known or username == own or username in found):
                continue
            found[username] = chat
        await asyncio.sleep(SEARCH_PAUSE_S)
    rated: list[dict[str, Any]] = []
    now = datetime.now(TZ)
    for username, chat in list(found.items())[:25]:
        try:
            full = await client(GetFullChannelRequest(chat))
            members = int(getattr(getattr(full, "full_chat", None), "participants_count", 0) or getattr(chat, "participants_count", 0) or 0)
            if members < MIN_MEMBERS:
                continue
            posts = await fetch_posts(client, username, limit=30)
        except FeedUnavailable:
            raise
        except Exception as exc:
            logger.info("vacancy_feed: канал @%s пропущен: %s", username, type(exc).__name__)
            continue
        texts = [p["text"] for p in posts if p["text"]]
        vacancies = [t for t in texts if vac.looks_like_vacancy(t)]
        passing = [t for t in vacancies if quick_check(t, username)]
        last_age = min((_age_hours(p["date"], now) for p in posts), default=999.0)
        if len(vacancies) < 5 or len(passing) < 3 or last_age > 72:
            continue
        rated.append({"name": username, "title": getattr(chat, "title", username), "members": members,
                      "posts": len(texts), "vacancies": len(vacancies), "passing": len(passing),
                      "ratio": round(len(passing) / max(1, len(vacancies)), 2), "sample": passing[0][:160].replace("\n", " ")})
        await asyncio.sleep(SOURCE_PAUSE_S)
    rated.sort(key=lambda r: (-r["ratio"], -r["members"]))
    added = []
    for item in rated[:limit_new]:
        if add_pending(item["name"], {k: item[k] for k in ("title", "members", "posts", "vacancies", "passing", "ratio", "sample")}):
            added.append(item)
    load()["last_discovery"] = time.time()
    save()
    return added


def recent_designs() -> list[str]:
    """Какими дизайнами рисовали последние картинки (новые первыми) — чтобы не повторять подряд."""
    return list(load()["designs"])


def note_design(design_id: str) -> None:
    if design_id:
        designs = load()["designs"]
        designs.insert(0, design_id)
        del designs[12:]
        save()


def status() -> dict[str, Any]:
    st = load()
    return {"enabled": st["enabled"], "cap": st["cap"], "approved": len(sources("approved")), "pending": len(sources("pending")),
            "new": len(candidates("new")), "carded": len(candidates("carded")), "today": cards_today(), "flood_until": st["flood_until"]}


def set_enabled(value: bool) -> None:
    load()["enabled"] = bool(value)
    save()


def set_cap(value: int) -> None:
    load()["cap"] = max(1, min(30, int(value)))
    save()


