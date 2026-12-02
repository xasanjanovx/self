"""Вакансии: детект, нормализация данных от AI и сборка поста для канала."""
from __future__ import annotations

import copy
import html
import re
from urllib.parse import quote

from .ai import VacancyData, VacancySection

VACANCY_DEFAULT_REGION_TAG = "#TOSHKENT"
VACANCY_CONTACT_TEMPLATE = (
    "Assalomu Alaykum. @ishdasiz kanalida joylashtirilgan vakansiya bo'yicha bezovta qilyapman. "
    "Menga to'liqroq ma'lumot bera olasizmi ?"
)

# Кнопка «E'lon joylash» под постом: открывает личку админа канала с готовым сообщением (узбекский, латиница) — про размещение
# объявления в канале и цены. Админ канала по его слову — @ishdasiz_admin.
AD_ADMIN_USERNAME = "ishdasiz_admin"
AD_REQUEST_TEMPLATE = (
    "Assalomu alaykum! Men sizning kanalingizda ({channel}) e'lon joylashtirmoqchiman. "
    "Joylashtirish narxlari, shartlari va tartibi haqida ma'lumot bera olasizmi?"
)


def build_ad_url(channel_url: str = "https://t.me/ishdasiz") -> str:
    """tg://resolve?domain=ishdasiz_admin&text=… — чат с админом и в поле ввода уже написано, что хочу разместить объявление в канале,
    со ссылкой на канал и вопросом о ценах."""
    text = AD_REQUEST_TEMPLATE.format(channel=channel_url or "https://t.me/ishdasiz")
    return f"tg://resolve?domain={AD_ADMIN_USERNAME}&text={quote(text, safe='')}"


_EMOJI_META = {
    "top": ("✅", "5389061359403039918"),
    "intro": ("💬", "5877301185639091664"),
    "location": ("📍", "5886446115905082831"),
    "salary": ("💰", "5348418461838098123"),
    "schedule": ("🕔", "5258419835922030550"),
    "requirements": ("⚠️", "5881702736843511327"),
    "benefits": ("✅", "5985596818912712352"),
    "duties": ("❗️", "5879813604068298387"),
    "extra": ("📌", "5886446115905082831"),
    "phone": ("📞", "5897938112654348733"),
    "telegram": ("✈️", "5875465628285931233"),
    "footer": ("➡️", "5260450573768990626"),
}

_VACANCY_DISCLAIMER_LINES = (
    "❗️E'lonlardagi ma'lumotlar uchun kanal ma'muriyati javobgar emas. "
    "Shaxsiy ma'lumotlaringizni bermang, ish beruvchi pul so'rasa - adminni ogohlantiring.",
    "Ogoh bo'ling!",
)
_VACANCY_FOOTER_TEXT = "Tez va oson ish toping!"
_VACANCY_DIVIDER = "— — — — — — — — — — —"
_BULLET = "•"

_PHONE_RE = re.compile(r"(?:\+?\d[\d\s().-]{7,}\d)")
_TELEGRAM_RE = re.compile(r"(https?://t\.me/[A-Za-z0-9_]{3,}|@[A-Za-z0-9_]{3,})", re.IGNORECASE)
_AD_TOKENS = (
    "ishdasiz", "join our", "подпис", "subscribe", "our channel", "telegram channel", "obuna bo",
    "kanalga", "kanalimiz", "каналу", "канал ", "adminni ogohlantiring", "ma'muriyati javobgar emas",
)

_REGION_MAP = {
    "toshkent": "#TOSHKENT", "tashkent": "#TOSHKENT", "ташкент": "#TOSHKENT",
    "andijon": "#ANDIJON", "andijan": "#ANDIJON", "андижан": "#ANDIJON",
    "samarqand": "#SAMARQAND", "samarkand": "#SAMARQAND", "самарканд": "#SAMARQAND",
    "buxoro": "#BUXORO", "bukhara": "#BUXORO", "бухара": "#BUXORO",
    "farg'ona": "#FARGONA", "fargona": "#FARGONA", "fergana": "#FARGONA", "фергана": "#FARGONA",
    "namangan": "#NAMANGAN", "наманган": "#NAMANGAN",
    "jizzax": "#JIZZAX", "джизак": "#JIZZAX",
    "sirdaryo": "#SIRDARYO", "сырдар": "#SIRDARYO",
    "qashqadaryo": "#QASHQADARYO", "кашкадар": "#QASHQADARYO", "qarshi": "#QASHQADARYO",
    "surxondaryo": "#SURXONDARYO", "сурхандар": "#SURXONDARYO", "termiz": "#SURXONDARYO",
    "xorazm": "#XORAZM", "хорезм": "#XORAZM", "urganch": "#XORAZM",
    "navoiy": "#NAVOIY", "навои": "#NAVOIY",
    "nukus": "#QORAQALPOGISTON", "qoraqalpog": "#QORAQALPOGISTON", "каракалпак": "#QORAQALPOGISTON",
}


# ----------------------------------------------------------------- helpers
def _h(value: str) -> str:
    return html.escape(value, quote=False)


def _emoji(name: str, premium: bool) -> str:
    fallback, emoji_id = _EMOJI_META[name]
    if not premium:
        return fallback
    return f'<tg-emoji emoji-id="{emoji_id}">{fallback}</tg-emoji>'


def _is_ad_line(line: str) -> bool:
    low = line.lower()
    return any(token in low for token in _AD_TOKENS)


def extract_phones(text: str) -> list[str]:
    """Все валидные узбекские номера (dedupe по последним 9 цифрам)."""
    found: list[str] = []
    seen: set[str] = set()
    for match in _PHONE_RE.finditer(text or ""):
        raw = re.sub(r"\s+", " ", match.group(0)).strip()
        digits = re.sub(r"\D", "", raw)
        if len(digits) < 9 or len(digits) > 12:
            continue
        if len(digits) <= 10 and not raw.startswith("+") and not digits.startswith("998"):
            continue
        key = digits[-9:]
        if key in seen:
            continue
        seen.add(key)
        if len(digits) == 9:
            raw = f"+998{digits}"
        elif digits.startswith("998") and not raw.startswith("+"):
            raw = f"+{digits}"
        found.append(_pretty_phone(raw))
    return found


def _pretty_phone(raw: str) -> str:
    """Номер слитно: +998901234567 (так удобнее копировать и нажимать)."""
    digits = re.sub(r"\D", "", raw)
    if len(digits) == 12 and digits.startswith("998"):
        return f"+{digits}"
    return re.sub(r"[\s().-]", "", raw)


def username_from_telegram(value: str | None) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    match = re.search(r"t\.me/([A-Za-z0-9_]{3,})", text, flags=re.IGNORECASE)
    if match:
        return match.group(1)
    match = re.search(r"@([A-Za-z0-9_]{3,})", text)
    if match:
        return match.group(1)
    return None


def normalize_region_tag(value: str | None, raw_text: str, default: str = VACANCY_DEFAULT_REGION_TAG) -> str:
    text = str(value or "").strip()
    if text and text != "-":
        tag = "#" + re.sub(r"[^A-Za-z0-9_]", "", text.lstrip("#")).upper()
        if len(tag) > 2:
            return tag
    low = raw_text.lower()
    for token, tag in _REGION_MAP.items():
        if token in low:
            return tag
    return default


def build_contact_url(telegram_value: str | None) -> str | None:
    username = username_from_telegram(telegram_value)
    if not username:
        return None
    return f"tg://resolve?domain={username}&text={quote(VACANCY_CONTACT_TEMPLATE, safe='')}"


def finalize(data: VacancyData, raw_text: str) -> VacancyData:
    """Дополняем ответ AI тем, что надёжнее извлекается регулярками."""
    phones = extract_phones(" | ".join(filter(None, [data.phone or "", raw_text])))
    data.phone = " | ".join(phones) if phones else None

    tg = username_from_telegram(data.telegram)
    if not tg:
        match = _TELEGRAM_RE.search(raw_text)
        tg = username_from_telegram(match.group(0)) if match else None
    data.telegram = f"@{tg}" if tg else None

    data.region_tag = normalize_region_tag(data.region_tag, raw_text)

    def _strip(items: list[str]) -> list[str]:
        return [item for item in items if item and not _is_ad_line(item)]

    data.requirements = _strip(data.requirements)
    data.duties = _strip(data.duties)
    data.benefits = _strip(data.benefits)
    data.extra_sections = [
        VacancySection(title=s.title, items=_strip(s.items)) for s in data.extra_sections if _strip(s.items)
    ]
    if data.intro and _is_ad_line(data.intro):
        data.intro = None
    if not data.headline:
        data.headline = "Xodim kerak"
    scene = data.image_prompt  # от AI приходит только описание фона
    data.image_prompt = build_full_prompt(data, scene=scene)
    return data


def region_name(tag: str) -> str:
    """#TOSHKENT → Toshkent, #QORAQALPOGISTON → Qoraqalpog'iston."""
    names = {
        "#TOSHKENT": "Toshkent", "#ANDIJON": "Andijon", "#SAMARQAND": "Samarqand", "#BUXORO": "Buxoro",
        "#FARGONA": "Farg'ona", "#NAMANGAN": "Namangan", "#JIZZAX": "Jizzax", "#SIRDARYO": "Sirdaryo",
        "#QASHQADARYO": "Qashqadaryo", "#SURXONDARYO": "Surxondaryo", "#XORAZM": "Xorazm", "#NAVOIY": "Navoiy",
        "#QORAQALPOGISTON": "Qoraqalpog'iston",
    }
    return names.get(str(tag or "").upper(), str(tag or "").lstrip("#").capitalize())


def _short(value: str | None, limit: int = 60) -> str | None:
    text = re.sub(r"\s+", " ", str(value or "")).strip(" .;,")
    if not text:
        return None
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


PROMPT_MAX_LEN = 256  # лимит текста кнопки «копировать» в Telegram


def build_image_prompt(data: VacancyData, *, scene: str | None = None, max_len: int = PROMPT_MAX_LEN) -> str:
    """Промпт для ChatGPT: сочный баннер 16:9 с ключевыми данными вакансии на узбекском (латиница).
    Компактный (≤256 символов), чтобы уходить кнопкой «копировать». Данные добавляются по приоритету,
    пока влезают: заголовок → зарплата → место → график → плюс → фон."""
    region = region_name(data.region_tag)
    addr = _short(data.address, 28)
    place = addr if addr and region.lower() in addr.lower() else f"{addr}, {region}" if addr else region
    head = "Сочный премиальный баннер 16:9 для вакансии. Текст на узбекской латинице, ровно так: "
    tail = " Без другого текста."
    optional: list[str] = []
    if data.salary:
        optional.append(f"Maosh: {_short(data.salary, 34)}")
    optional.append(place)
    if data.schedule:
        optional.append(f"Ish vaqti: {_short(data.schedule, 30)}")
    if data.benefits:
        optional.append(f"✓ {_short(data.benefits[0], 30)}")
    scene_part = f" Фон: {_short(scene, 45)}." if scene else ""

    def _compose(parts: list[str], with_scene: bool) -> str:
        return head + " · ".join(parts + ["@ishdasiz"]) + "." + (scene_part if with_scene else "") + tail

    chosen: list[str] = [f"«{_short(data.headline, 60)}»"]
    for part in optional:
        if len(_compose(chosen + [part], False)) <= max_len:
            chosen.append(part)
    text = _compose(chosen, True)  # фон — самый низкий приоритет: добавляем, только если влезает
    if len(text) > max_len:
        text = _compose(chosen, False)
    if len(text) > max_len:  # крайний случай — режем хвост
        text = text[: max_len - 1] + "…"
    return text


def build_full_prompt(data: VacancyData, *, scene: str | None = None, for_logo: bool = False) -> str:
    """Полный промпт для картинки: ВСЯ вакансия (контекст) + внизу задача на баннер.

    for_logo (07.10, автоподбор): баннер рисует Nano Banana, логотип канала потом ставится в левый нижний угол — угол оставляем
    пустым, а «@ishdasiz» на баннер не пишем (он уже в логотипе).

    Отдаётся отдельным сообщением-блоком (копируется целиком нажатием), поэтому без
    лимита кнопки в 256 символов. На сам баннер модель выносит только главное.
    """
    region = region_name(data.region_tag)
    place = data.address if data.address and region.lower() in data.address.lower() else ", ".join(filter(None, [data.address, region]))
    lines = ["VAKANSIYA — barcha ma'lumotlar:", f"Lavozim: {data.headline}"]
    if data.company:
        lines.append(f"Kompaniya: {data.company}")
    if data.intro:
        lines.append(f"Tavsif: {data.intro}")
    if place:
        lines.append(f"Manzil: {place}")
    if data.salary:
        lines.append(f"Maosh: {data.salary}")
    if data.schedule:
        lines.append(f"Ish vaqti: {data.schedule}")
    for title, items in (("Talablar", data.requirements), ("Vazifalar", data.duties), ("Qulayliklar", data.benefits)):
        if items:
            lines.append(f"{title}: " + "; ".join(items))
    for section in data.extra_sections:
        if section.items:
            lines.append(f"{section.title}: " + "; ".join(section.items))
    contacts = ", ".join(filter(None, [data.phone, data.telegram]))
    if contacts:
        lines.append(f"Aloqa: {contacts}")

    must = ["крупно — должность", "зарплата" if data.salary else None, "место" if place else None,
            "график" if data.schedule else None, "1–2 самых сильных преимущества" if data.benefits else None,
            "телефон" if data.phone else None, None if for_logo else "@ishdasiz"]
    task = [
        "",
        "ЗАДАЧА: сделай ГОРИЗОНТАЛЬНЫЙ баннер 16:9 для этой вакансии в Telegram-канал " + ("вакансий." if for_logo else "@ishdasiz."),
        "На баннер вынеси ТОЛЬКО самое важное, текстом на узбекской латинице — ровно как в данных, без ошибок: "
        + ", ".join(m for m in must if m) + ".",
        "Остальные данные — только для понимания контекста, на баннер их не выписывай.",
        "Стиль: сочный, современный, премиальный — яркие контрастные цвета, крупная читаемая типографика, "
        "чёткая иерархия (должность → зарплата → остальное), аккуратная сетка, много воздуха, лёгкая глубина и свет.",
        f"Фон: {scene.strip()}." if scene and scene.strip() else "Фон: реалистичная сцена по теме профессии, люди в работе.",
        "Без водяных знаков, логотипов брендов и лишнего текста.",
    ]
    if for_logo:
        task.append("КОМПОЗИЦИЯ: весь текст размести в верхних 75% высоты кадра, телефон и Telegram — тоже выше этой зоны. "
                    "Нижние 25% кадра — только фон, без текста, плашек и значков; особенно Левый нижний угол (треть ширины) "
                    "должен быть пустым — туда добавят логотип. Фон в нижней зоне — естественное продолжение сцены до самого края "
                    "кадра, а не белая или однотонная полоса.")
    return "\n".join(lines + task)


# ------------------------------------------------------------------ постер для автоподбора (07.10)
# Его референсы: тёмный фон + акцентный цвет, огромный двухцветный заголовок, плашка «ISHGA TAKLIF QILAMIZ!», карточки с иконками
# (зарплата, график), ряд преимуществ, карточка контактов, бейдж возраста, фотореалистичные улыбающиеся люди. Просто «баннер с текстом»
# (build_full_prompt) выглядел как шаблон — этот промпт задаёт целый дизайн.
# И его просьба: «все вакансии не одним и тем же дизайном, каждый раз по-другому» — поэтому не один стиль, а набор DESIGNS: палитра,
# шрифт, раскладка и подача фото у каждого свои. Выбор — pick_design: по профессии (fit), но без повторов подряд.
ISHDASIZ_BRAND_ID = "ishdasiz_brand"

DESIGNS: list[dict] = [
    {
        "id": "gold_black",
        "fit": (),
        "style": ("Ultra-luxurious obsidian-black velvet backdrop with dramatic volumetric amber lighting and molten GOLD-YELLOW (#FFC400) metallic "
                  "typography with crisp specular highlights; pure white micro-copy; ultra-thin luminous gold hairlines and smoked smoked-glass accents; "
                  "high-fashion luxury billboard aesthetic — rich, deep, saturated."),
        "layout": ("Cinematic asymmetric split: monumental two-line display headline anchors the left ~54% and subtly tucks behind the subject's "
                   "shoulder for 3D depth; compact accent pill under the headline; oversized sculpted salary centerpiece; sleek frameless schedule & "
                   "location lines (no clunky boxes); clean glass contact strip bottom-right; minimal round accent badge top-right."),
        "photo": ("Candid editorial portrait of one charismatic Uzbek professional in authentic tailored work attire, shot on 85mm f/1.4 with warm "
                  "golden rim light and deep architectural bokeh behind them — natural confident expression, never stiff stock pose."),
    },
    {
        "id": "fastfood_red",
        "fit": ("oshpaz", "povar", "ofitsiant", "donarchi", "kafe", "restoran", "fast food", "barista", "pitsa", "pizza", "shashlik",
                "qandolat", "повар", "официант", "кафе", "ресторан", "пекар", "кондитер", "bufet", "oshxona"),
        "style": ("Rich culinary-campaign cinema look: deep espresso-black shadows illuminated by fiery crimson RED (#E02424) and sizzling saffron "
                  "GOLD (#FFC400); gleaming condensation, rising aromatic steam and embers; razor-sharp condensed display typography with subtle glow."),
        "layout": ("Monumental two-line white-and-gold headline top-left with dramatic red slanted accent ribbon beneath; bold floating salary "
                   "callout in fiery gold over deep dark vignette; sleek bottom-right editorial strip (starting well right of the reserved logo "
                   "corner) carrying schedule, perks and contact cleanly; location tag nestled top-right."),
        "photo": ("Dynamic commercial food-and-chef action shot: a passionate Uzbek chef or barista mid-craft with rising steam, sizzling firelight "
                  "or rich crema in warm tungsten backlight, shallow cinematic depth of field, ultra-appetizing saturated color grading."),
    },
    {
        "id": "neon_green",
        "fit": ("sotuv", "savdo", "menejer", "operator", "call", "marketing", "agent", "sales", "менеджер", "продаж", "оператор"),
        "style": ("High-energy fintech campaign aesthetic: deep obsidian-emerald gradient with electric neon LIME-GREEN (#9BE000) light beams and "
                  "crisp rim illumination; bold wide grotesque display type; translucent dark acrylic frosted glass highlights; zero clutter."),
        "layout": ("Minimal hashtag top-left; colossal white + lime headline commanding the left half; oversized high-contrast salary centerpiece "
                   "inside a razor-thin glowing glass pill; compact schedule & location line beneath; sleek lime-accent contact bar bottom-right; "
                   "cinematic subject filling the right half with overlapping depth."),
        "photo": ("Authentic candid shot of two sharp, energetic Uzbek specialists in a sleek sunlit glass modern office with subtle emerald ambient "
                  "lighting and bustling blurred city skyline behind, Leica-like natural skin tones and crisp sharpness."),
    },
    {
        "id": "clean_teal",
        "fit": ("shifokor", "klinika", "hamshira", "vrach", "stomatolog", "dorixona", "apteka", "laborant", "врач", "клиник", "медсестр",
                "аптек", "o'qituvchi", "tarbiyachi", "учител", "воспитател"),
        "style": ("Premium Swiss-editorial medical/education campaign: luminous alabaster white bathed in soft morning daylight, vibrant TEAL "
                  "(#0E9FA8) and deep midnight NAVY (#0B2A4A) typography, subtle architectural glass refractions, calm authoritative luxury."),
        "layout": ("Clean editorial split: sunlit architectural backdrop fading softly to airy white on the left ~54%, monumental navy + teal "
                   "headline, prominent teal salary accent block, crisp aligned typographic rows for schedule/location/perks with hairline dividers, "
                   "solid navy-teal contact pill anchored bottom-right."),
        "photo": ("Warm magazine-grade portrait of a trustworthy smiling Uzbek doctor or educator in crisp attire inside a bright sunlit modern "
                  "glass clinic or academy, soft natural window light, rich lens bokeh."),
    },
    {
        "id": "worker_left_dark",
        "fit": ("qurilish", "elektrik", "usta", "payvand", "zavod", "seh", "haydovchi", "kuryer", "ombor", "xavfsizlik", "quruvchi",
                "santexnik", "mexanik", "slesar", "stroit", "электр", "водител", "курьер", "склад", "охран", "сварщ"),
        "style": ("Epic industrial cinema billboard: deep steel-midnight shadows cut by blazing AMBER-GOLD (#FFC400) rim lights, dramatic volumetric "
                  "sparks and atmospheric haze; towering condensed display typography with gritty metallic polish."),
        "layout": ("Mirrored cinematic composition: heroic full-height portrait fills the LEFT ~48% (lower-left corner kept dark, calm and empty for "
                   "the logo), dramatic dark gradient carries the RIGHT column — monumental white + gold headline, oversized bold salary highlight, "
                   "clean schedule/location rows, and crisp contact bar bottom-right."),
        "photo": ("Cinematic movie-poster shot of a skilled Uzbek master craftsman or engineer in real protective gear mid-action, dramatic rim light, "
                  "subtle flying warm sparks and rich industrial texture, shot on 50mm anamorphic lens."),
    },
    {
        "id": "red_white_bold",
        "fit": ("ishchi", "ishlab chiqarish", "tikuvchi", "yig'uvchi", "sex", "paketlov", "фабрик", "рабоч", "швея", "упаков", "grunt"),
        "style": ("Iconic Swiss-modernist poster campaign: crisp warm-white gallery paper meets explosive SIGNAL RED (#E11D25) and jet-black "
                  "oversized grotesque typography; bold kinetic red ribbon sweep; punchy contemporary advertising polish."),
        "layout": ("Oversized two-tone red and black headline dominating top-left; high-impact solid red salary badge with crisp white numerals; "
                   "clean editorial schedule & location strip; dynamic candid photo anchored on the right overlapping a sweeping red graphic band; "
                   "sleek black-and-red contact bar bottom-right."),
        "photo": ("Vibrant editorial shot of cheerful Uzbek production specialists in neat modern uniforms at a bright contemporary facility, "
                  "natural authentic movement and warm daylight — crisp, lively, never stiff clip-art."),
    },
    {
        "id": "navy_cyan_tech",
        "fit": ("bank", "kredit", "moliya", "buxgalter", "dasturchi", "programmist", "kompyuter", "банк", "кредит", "бухгалтер",
                "программист", "mikromoliya", "kassir", "inkassator"),
        "style": ("Ultra-modern Apple/Stripe-inspired fintech visual: deep sapphire-obsidian space with luminous ELECTRIC CYAN (#22D3EE) and cobalt "
                  "aurora light refractions; razor-sharp geometric sans typography, translucent dark frosted glass surfaces."),
        "layout": ("Left half carries colossal white + cyan display typography over smooth midnight sapphire gradient, luminous salary centerpiece, "
                   "clean minimal typographic rows for schedule and location; right half features glowing cyan-rim portrait with subtle light-prism "
                   "bokeh; sleek glowing contact capsule bottom-right."),
        "photo": ("Polished editorial shot of a sharp smiling Uzbek finance or IT specialist in a sleek glass-walled modern tower at blue hour, "
                  "subtle monitor glow and crisp cyan rim light, ultra-clean studio depth."),
    },
    {
        "id": "sunset_orange",
        "fit": ("do'kon", "sotuvchi", "kiyim", "kosmetika", "go'zallik", "bolalar", "moda", "magazin", "мага", "продавец", "одежд", "salon",
                "konsultant", "консультант"),
        "style": ("High-fashion lifestyle retail campaign: rich sunset tangerine (#FF6B00) melting into vibrant magenta (#FF2E63) and deep plum; "
                  "glossy editorial typography in pure white; radiant golden-hour sheen and bold modern color energy."),
        "layout": ("Dynamic full-bleed lifestyle visual with lush warm sunset gradient veil on the left: huge crisp white headline, glowing pill "
                   "tagline, bold salary hero block, airy schedule/location details, and high-contrast white contact pill bottom-right."),
        "photo": ("Editorial fashion-retail portrait of a stylish, radiant Uzbek consultant inside a sunlit designer boutique with warm bokeh "
                  "lights, genuine warm smile, glossy magazine color grading."),
    },
    {
        "id": "emerald_cream",
        "fit": ("mehmonxona", "hotel", "administrator", "resepshn", "reception", "salon", "ofitsiant", "администратор", "ресепшн",
                "gostinitsa", "menejer-administrator"),
        "style": ("Five-star hospitality editorial: deep velvet EMERALD (#0C4A3E) paired with warm ivory-cream (#F7F0E2) and brushed champagne GOLD "
                  "(#D4AF37); refined high-contrast editorial serif headline paired with ultra-clean modern sans; tactile luxury."),
        "layout": ("Refined architectural split: lush cream editorial panel on the left with emerald + gold serif headline, delicate brass rule, "
                   "bold gold-accent salary highlight, crisp aligned details; tall arched framed luxury portrait on the right; rich emerald contact "
                   "bar bottom-right."),
        "photo": ("Warm five-star boutique hotel or luxury lounge portrait of a polished welcoming Uzbek host in impeccable attire, soft golden "
                  "chandelier bokeh, Architectural Digest color grade."),
    },
    {
        "id": "purple_glass",
        "fit": (),
        "style": ("Vibrant contemporary digital-brand campaign: rich royal ultraviolet (#5B2EFF) to deep obsidian-magenta (#C026D3) volumetric "
                  "glow, liquid 3D glass prism light streaks, pure white bold geometric typography, ultra-polished modern feel."),
        "layout": ("Full-bleed saturated twilight backdrop with luminous depth; colossal white headline top-left, frosted glass salary hero strip, "
                   "clean frameless schedule & location line, candid subject glowing softly on the right with subtle magenta rim light, frosted "
                   "contact pill bottom-right."),
        "photo": ("Crisp modern editorial portrait of a charismatic young Uzbek professional in a stylish contemporary studio with vibrant purple "
                  "and warm tungsten cinema lighting, rich shallow depth of field."),
    },
    {
        "id": "yellow_pop",
        "fit": ("kuryer", "yetkazib", "haydovchi", "taksi", "talaba", "kurier", "курьер", "студент", "promouter", "targ'ibotchi"),
        "style": ("Explosive urban street-campaign billboard (Nike/Yandex energy): saturated TAXI YELLOW (#FFD000) and jet-black bold kinetic "
                  "typography, crisp graphic diagonal momentum, ultra-high contrast, vibrant youthful pulse."),
        "layout": ("Monumental chunky black display headline top-left; bold inverted black-on-yellow salary block; sharp diagonal energy cut "
                   "separating clean schedule/location details from a dynamic action shot on the right; sleek jet-black contact strip bottom-right."),
        "photo": ("Energetic sunlit street-photography action shot of a joyful young Uzbek courier or specialist in motion with crisp urban depth "
                  "and warm sunlight — authentic, dynamic, zero cheap clip-art."),
    },
    {
        "id": "editorial_light",
        "fit": (),
        "style": ("Award-winning Kinfolk/Monocle editorial poster: warm tactile ivory paper (#F5F1E8), colossal jet-black grotesque typography with "
                  "tight tracking, ONE electric vermilion (#FF3B1D) accent, crisp architectural hairlines, generous breathing room."),
        "layout": ("Full-bleed sunlit editorial photography fading cleanly into warm paper on the left: huge black + vermilion headline, prominent "
                   "vermilion salary centerpiece, minimal hairline-separated schedule & location grid, crisp black-and-vermilion contact strip "
                   "bottom-right."),
        "photo": ("Natural daylight editorial portrait shot on medium-format film, authentic relaxed smile in a tasteful modern workspace, soft "
                  "organic shadows and rich natural color palette."),
    },
    {
        "id": "sky_clean",
        "fit": ("kassir", "operator", "administrator", "qabulxona", "оператор", "кассир", "секретар", "kotib"),
        "style": ("Crisp modern daylight tech-brand campaign: radiant azure SKY BLUE (#0088FF) and pure crisp white with soft atmospheric sunlight "
                  "and deep sapphire (#0A2458) headline typography — clean, airy, unmistakably premium."),
        "layout": ("Bright architectural studio backdrop fading smoothly into airy white on the left: commanding sapphire + azure headline, vibrant "
                   "blue salary highlight pill, uncluttered schedule & location lines, crisp blue contact bar bottom-right."),
        "photo": ("Bright, natural editorial portrait of an approachable smiling Uzbek specialist in a sun-drenched contemporary office with clean "
                  "blue-sky glass reflections and soft depth of field."),
    },
    {
        "id": "orange_black_bold",
        "fit": ("haydovchi", "kuryer", "yuk", "dispetcher", "logist", "водител", "курьер", "логист", "ekspeditor"),
        "style": ("High-octane motorsport-grade campaign: deep carbon black with blazing TANGERINE ORANGE (#FF5E00) kinetic light trails, subtle "
                  "speed-blur motion and sculpted bold italic display typography."),
        "layout": ("Colossal white + orange slanted display headline top-left; glowing orange-accent salary centerpiece; streamlined horizontal meta "
                   "line for schedule & location; dramatic dynamic subject bursting across the right frame; crisp contact bar bottom-right."),
        "photo": ("Cinematic action shot of a confident Uzbek driver or logistics pro beside a sleek modern vehicle or hub at golden dusk, dramatic "
                  "headlight/rim illumination and vivid motion energy."),
    },
    {
        "id": "teal_dark_gradient",
        "fit": ("marketing", "smm", "dizayner", "дизайн", "reklama xodimi", "kontent"),
        "style": ("Boutique creative-agency poster: deep midnight-teal (#042429) bathed in luminous aurora MINT (#2EF2BE) glow; sculptural bold "
                  "modern typography; sleek minimal glassmorphism and subtle grain texture."),
        "layout": ("Atmospheric dark teal gradient carrying giant white + mint headline on the left, luminous mint salary accent, refined minimal "
                   "schedule/location details; editorial creative subject lit with soft mint + warm rim light on the right; sleek contact bar "
                   "bottom-right."),
        "photo": ("Stylish candid portrait of a creative Uzbek designer or marketer in a modern studio with moody teal and warm lamp lighting, "
                  "cinematic shallow focus."),
    },
    {
        "id": "rose_beauty",
        "fit": ("go'zallik", "salon", "sartarosh", "ustoz", "manikyur", "kosmetolog", "парикмах", "маникюр", "косметолог", "stilist", "massaj"),
        "style": ("Luxury Vogue-beauty editorial campaign: luminous silk blush (#FFE0E8), warm champagne-rose gold (#C87D75) and deep velvet plum "
                  "(#3B1234) typography; soft sunlit shimmer, pristine glossy magazine polish."),
        "layout": ("Dreamy pastel editorial spread: graceful plum + rose-gold headline top-left, luminous rose-gold salary centerpiece, delicate "
                   "typographic schedule/location lines, glowing beauty portrait framed softly on the right, silk-pill contact bar bottom-right."),
        "photo": ("High-fashion beauty editorial portrait of a radiant Uzbek stylist or cosmetologist in an upscale sunlit luxury salon, soft "
                  "flattering studio glow, flawless editorial lighting."),
    },
    {
        "id": "forest_natural",
        "fit": ("fermer", "dehqon", "bog'bon", "issiqxona", "qishloq", "agro", "ферм", "агроном", "chorvachilik", "paxta", "sut"),
        "style": ("Rich organic National-Geographic campaign: deep botanical FOREST GREEN (#0F4625), sunlit leaf-lime (#7AD64E) and warm cream "
                  "(#FAF3E3); rich sunlit foliage depth and sturdy modern display typography."),
        "layout": ("Lush sunlit outdoor photography anchored right, fading into deep rich botanical green on the left: huge cream + leaf-green "
                   "headline, vivid sunlit salary highlight, crisp schedule/location lines, organic green contact bar bottom-right."),
        "photo": ("Golden-hour editorial portrait of a proud smiling Uzbek agronomist or greenhouse specialist surrounded by lush vibrant greenery "
                  "and sunlit produce, rich natural cinema tones."),
    },
    {
        "id": "royal_blue_gold",
        "fit": ("xavfsizlik", "qo'riqchi", "guard", "охран", "inspektor", "nazoratchi", "yurist", "advokat", "юрист", "kuzatuvchi"),
        "style": ("Prestigious executive campaign: deep ROYAL SAPPHIRE (#071A4D) with brushed imperial GOLD (#E0B84C) typography and subtle "
                  "architectural light shafts — authoritative, dignified, ultra-sharp."),
        "layout": ("Executive editorial layout: commanding white + gold headline top-left, prestigious gold-outlined salary centerpiece, crisp "
                   "aligned schedule/location lines, sharp architectural portrait on the right, clean gold-trimmed contact bar bottom-right."),
        "photo": ("Authoritative editorial portrait of a composed, trustworthy Uzbek security or legal specialist in crisp uniform or tailored suit "
                  "inside a grand modern marble-and-glass lobby, dramatic studio rim light."),
    },
    {
        "id": "mono_red_accent",
        "fit": (),
        "style": ("Bold high-fashion monochrome campaign: crisp obsidian black and gallery off-white punctuated by ONE razor-sharp CRIMSON RED "
                  "(#FF2222) focal accent; monumental Swiss grotesque typography; Leica monochrome drama."),
        "layout": ("Striking half-and-half editorial spread: off-white left canvas with massive black + crimson headline and crisp typographic "
                   "salary/details; dramatic fine-grain black-and-white portrait on the right with a bold crimson light accent; sleek black contact "
                   "bar bottom-right."),
        "photo": ("Editorial Leica black-and-white portrait of a confident Uzbek professional with crisp natural lighting, subtle film grain, "
                  "striking contrast and authentic presence."),
    },
    {
        "id": "lime_sport_dark",
        "fit": ("sport", "murabbiy", "fitnes", "trener", "тренер", "фитнес", "zal", "basseyn", "uchuvchi"),
        "style": ("Nike/Adidas stadium campaign: deep carbon graphite slashed with electric VOLT LIME (#C6FF00) stadium spotlights, dramatic "
                  "atmospheric mist and bold extended italic sports typography."),
        "layout": ("Monumental white + volt-lime italic headline top-left, electric lime salary centerpiece, sleek crisp schedule/location strip, "
                   "kinetic sports portrait bursting across the right with dramatic backlight, sharp contact strip bottom-right."),
        "photo": ("Dynamic commercial athletic portrait of an energetic Uzbek trainer or coach in a moody modern gym or arena with dramatic volt "
                  "rim light and crisp lens sharpness."),
    },
    {
        "id": "sand_craft",
        "fit": ("duradgor", "mebel", "stolyar", "bichuvchi", "tikuvchi", "usta", "plotnik", "мебель", "столяр", "швея", "pazanda", "non"),
        "style": ("Warm artisan editorial campaign: rich sunlit terracotta (#C45128), warm desert sand (#EFE2CB) and deep espresso (#2C1C14) "
                  "typography; golden workshop dust motes, authentic handcrafted warmth."),
        "layout": ("Warm sunlit craft photography fading into textured sand-cream on the left: bold espresso + terracotta headline, rich terracotta "
                   "salary highlight, minimal aligned schedule/location lines, espresso contact pill bottom-right."),
        "photo": ("Cinematic warm-light portrait of a proud Uzbek artisan, carpenter, baker or tailor mid-craft in a sunlit workshop with rich wood, "
                  "fabric or dough textures and golden rim light."),
    },
    {
        "id": "mint_pharma",
        "fit": ("farmatsevt", "dorixona", "provizor", "laborant", "фармацевт", "аптек", "hamshira", "tibbiy"),
        "style": ("Ultra-clean modern wellness campaign: crystalline glacier MINT (#C8F6E5), luminous pure white and vibrant emerald-jade (#0E9F6E) "
                  "accents with deep slate (#0F292E) typography — fresh, crisp, trustworthy."),
        "layout": ("Airy bright editorial layout: crisp slate + emerald headline top-left, luminous emerald salary badge, uncluttered schedule & "
                   "location details, sunlit clean portrait on the right, sleek jade contact bar bottom-right."),
        "photo": ("Fresh daylight editorial portrait of a warm, attentive Uzbek pharmacist or medical specialist in a sleek sunlit modern pharmacy "
                  "or lab, crisp shallow depth of field."),
    },
    {
        "id": "crimson_guard",
        "fit": ("qorovul", "navbatchi", "guard", "ombor", "omborchi", "sklad", "склад", "kassa nazorat"),
        "style": ("Strong disciplined cinematic campaign: dark titanium-graphite with dramatic deep CRIMSON (#C8102E) lighting and crisp brushed "
                  "silver typography — sharp, serious, unmistakable presence."),
        "layout": ("Bold crimson accent line on the left margin; towering white + crimson headline, high-contrast salary centerpiece, clean minimal "
                   "schedule/location rows, moody sunlit warehouse/lobby portrait on the right, sleek contact bar bottom-right."),
        "photo": ("Crisp cinematic portrait of a dependable Uzbek warehouse or security specialist in neat uniform inside a vast modern logistics "
                  "center, cool architectural light with crimson rim glow."),
    },
    {
        "id": "swiss_yellow_blue",
        "fit": ("sotuvchi", "kassir", "savdo zali", "supermarket", "market", "магазин", "продавец", "merchandayzer", "tovar"),
        "style": ("Bold contemporary retail-brand campaign (IKEA/modern-supermarket energy): vibrant COBALT BLUE (#0052CC) and radiant SUNSHINE "
                  "YELLOW (#FFD400) with ultra-clean white geometric typography — joyful, vivid, ultra-readable."),
        "layout": ("Rich cobalt-blue left stage carrying huge white + yellow headline, bright yellow salary centerpiece, crisp schedule/location "
                   "lines; vibrant sunlit retail portrait on the right; crisp white-and-blue contact pill bottom-right."),
        "photo": ("Bright candid editorial shot of a welcoming smiling Uzbek retail specialist in a crisp colorful modern store aisle filled with "
                  "warm natural light and vibrant bokeh."),
    },
    {
        "id": "holo_fresh",
        "fit": ("smm", "tiktok", "blogger", "kontent", "kreator", "контент", "stajyor", "praktikant", "talaba"),
        "style": ("Gen-Z creative studio campaign: iridescent pastel prism gradient (lavender #C4B5FD, apricot #FDBA74, aqua #6EE7B7) with crisp "
                  "deep-indigo (#1E1348) display typography and subtle glass refraction — fresh, glossy, magnetic."),
        "layout": ("Luminous holographic studio atmosphere: colossal indigo + vibrant gradient headline top-left, glossy translucent salary hero "
                   "pill, minimal clean schedule/location lines, expressive editorial portrait on the right, crisp dark-indigo contact pill "
                   "bottom-right."),
        "photo": ("Vibrant editorial portrait of a charismatic young Uzbek creator holding a camera or smartphone in a stylish sunlit creative "
                  "studio with soft colorful reflections."),
    },
    {
        "id": "blueprint_engineer",
        "fit": ("muhandis", "texnolog", "injener", "инженер", "texnik", "konstruktor", "electronik", "dasturchi", "mexanik", "tokar"),
        "style": ("High-precision engineering campaign: rich architectural COBALT BLUE (#082F5E) with crisp glowing CYAN (#38BDF8) technical light "
                  "lines, subtle CAD depth, razor-sharp bold condensed display typography."),
        "layout": ("Precision-aligned architectural grid: commanding white + cyan headline top-left, sharp glowing salary highlight, clean minimal "
                   "schedule/location specs, atmospheric engineering portrait on the right, crisp bordered contact bar bottom-right."),
        "photo": ("Sharp editorial portrait of a focused confident Uzbek engineer or technologist in a high-tech facility holding a tablet or "
                  "precision instrument, dramatic cool-blue rim light."),
    },
    {
        "id": "neon_night",
        "fit": ("kechki", "tungi", "ночн", "kurer kechki", "barmen", "bar", "klub", "dj", "ofitsiant kechki"),
        "style": ("Blade-Runner / nocturnal city-lights campaign: deep glossy night-black with saturated NEON MAGENTA (#FF2BD6) and ELECTRIC CYAN "
                  "(#18E2FF) volumetric reflections, wet-bokeh city lights, bold futuristic display typography."),
        "layout": ("Cinematic night-scene full bleed with deep dark vignette on the left: huge white + neon-cyan headline, luminous salary "
                   "centerpiece, clean frameless schedule/location lines, neon-lit subject on the right, glowing contact pill bottom-right."),
        "photo": ("Atmospheric cinema portrait of a stylish Uzbek evening/nightlife specialist in a glowing modern city venue at night, vivid "
                  "magenta and cyan rim lights, rich shallow bokeh."),
    },
    {
        "id": "golden_hour_photo",
        "fit": (),
        "style": ("Pure cinema-poster elegance: full-bleed warm golden-hour editorial photograph with a seamless cinematic dark-amber gradient on "
                  "the left, monumental white + warm-gold display typography, ultra-refined minimalism."),
        "layout": ("Full-bleed uninterrupted photography across the entire poster; left gradient carries huge two-line headline, glowing golden "
                   "salary centerpiece, airy schedule/location line; crisp frosted contact pill bottom-right; zero clunky boxes."),
        "photo": ("Breathtaking golden-hour portrait of an authentic smiling Uzbek specialist at their real craft bathed in warm sunset flare, "
                  "rim-lit hair, cinematic 85mm anamorphic bokeh."),
    },
    {
        "id": "diagonal_duo",
        "fit": (),
        "style": ("High-impact modern campaign split: razor-sharp diagonal contrast between crisp gallery white and ONE saturated flagship color "
                  "(electric cobalt or vivid vermilion); giant architectural typography with dramatic depth."),
        "layout": ("Bold diagonal composition: crisp left field holds colossal two-tone headline, vivid salary centerpiece and streamlined "
                   "schedule/location line; saturated color field on the right showcases an editorial portrait overlapping the diagonal; sleek "
                   "dark contact bar anchored bottom-right."),
        "photo": ("Fresh editorial studio portrait of a vibrant smiling Uzbek professional in authentic smart attire, dynamic natural posture, "
                  "crisp studio lighting and rich saturated color."),
    },
    {
        "id": "paper_collage",
        "fit": ("stajyor", "praktikant", "boshlovchi", "yoshlar", "talaba", "promouter", "targ'ibotchi", "animator", "stajer"),
        "style": ("Contemporary zine / art-director mixed-media poster: rich saturated primary pops (coral red, sunshine yellow, deep cobalt, mint) "
                  "on warm cream with tasteful editorial photography, crisp torn-paper accents and chunky bold display type."),
        "layout": ("Art-directed collage spread: massive bold display headline top-left on vibrant accent strips, punchy high-contrast salary "
                   "callout, minimal tidy schedule/location note, candid joyful portrait framed editorially on the right, vibrant contact strip "
                   "bottom-right."),
        "photo": ("Joyful candid editorial portrait of an expressive young Uzbek talent laughing naturally in bright sunlit colors, stylish modern "
                  "mixed-media campaign quality."),
    },
    {
        "id": ISHDASIZ_BRAND_ID,
        "fit": (),
        "style": ("Flagship ISHDASIZ brand visual identity: deep luxurious midnight navy (#07193A) with subtle studio radial glow, "
                  "vibrant electric yellow (#FFD400) accents, crisp pure white editorial typography, top-left ISHDASIZ wordmark with sleek "
                  "yellow bar, and curved bright yellow bottom-left Telegram corner badge 'ISHDASIZ — ISH TOPING VA ISHCHI OLING!'."),
        "layout": ("Clean 3:2 Telegram landscape brand layout matching the ISHDASIZ reference: left ~50% carries crisp italic 'ISHGA TAKLIF', "
                   "vertical yellow bar + bold job title, aligned circular yellow line-icons for company/location/phone/salary; right ~48% "
                   "features a sleek large rounded-corner organic photo window with subtle glowing hairline edge showcasing a 100% job-matched photograph."),
        "photo": ("Authentic photorealistic 85mm editorial photograph of a real Uzbek specialist actively working in the exact real workplace "
                  "and industry described by the vacancy."),
    },
]
_DESIGN_BY_ID = {d["id"]: d for d in DESIGNS}

DESIGN_LABELS = {
    ISHDASIZ_BRAND_ID: "Фирменный ISHDASIZ (премиум)",
    "gold_black": "Чёрный + золото", "fastfood_red": "Фастфуд красный/жёлтый", "neon_green": "Неон-зелёный", "clean_teal": "Бирюзово-белый (клиника)",
    "worker_left_dark": "Тёмный industrial", "red_white_bold": "Бело-красный", "navy_cyan_tech": "Синий tech", "sunset_orange": "Закат оранжево-розовый",
    "emerald_cream": "Изумруд + крем", "purple_glass": "Фиолетовое стекло", "yellow_pop": "Жёлтый pop", "editorial_light": "Светлый editorial",
    "sky_clean": "Голубой светлый", "orange_black_bold": "Чёрный + оранжевый", "teal_dark_gradient": "Тёмная бирюза + мята", "rose_beauty": "Розовый beauty",
    "forest_natural": "Лесной зелёный", "royal_blue_gold": "Королевский синий + золото", "mono_red_accent": "Монохром + красный", "lime_sport_dark": "Спорт лайм",
    "sand_craft": "Песочный крафт", "mint_pharma": "Мятный фарма", "crimson_guard": "Тёмно-красный охрана", "swiss_yellow_blue": "Жёлто-синий ритейл",
    "holo_fresh": "Голографический", "blueprint_engineer": "Синий чертёж", "neon_night": "Ночной неон", "golden_hour_photo": "Фото золотой час",
    "diagonal_duo": "Диагональ два цвета", "paper_collage": "Бумажный коллаж",
}
RECENT_AVOID = 6                  # столько последних дизайнов не повторяем


def _plain(text: str) -> str:
    return text.lower().replace("ʻ", "'").replace("‘", "'").replace("’", "'").replace("ё", "е")


def pick_design(data: VacancyData, scene: str | None = None, *, recent: tuple[str, ...] | list[str] = (), seed: str = "",
                allowed: set[str] | list[str] | None = None) -> dict:
    """Дизайн постера: сначала по профессии (fit), но не из последних RECENT_AVOID; нет подходящих — любой из «давно не было».
    Для фирменного стиля ISHDASIZ используется `vacancy_brand_image` (режим `brand_banner=True`)."""
    import hashlib

    text = _plain(" ".join(filter(None, [data.headline, data.company, scene])))
    recent = list(recent)
    non_brand = [d for d in DESIGNS if d["id"] != ISHDASIZ_BRAND_ID]
    pool_all = [d for d in non_brand if allowed is None or d["id"] in allowed] or non_brand
    fresh = [d for d in pool_all if d["id"] not in recent[:RECENT_AVOID]]
    fitting = [d for d in fresh if any(word in text for word in d["fit"])]
    pool = fitting or fresh or [d for d in pool_all if d["id"] != (recent[0] if recent else "")] or pool_all
    return pool[int(hashlib.sha1(seed.encode("utf-8")).hexdigest(), 16) % len(pool)]


def split_headline(headline: str) -> tuple[str, str]:
    """«Kredit menejeri kerak» → («KREDIT», «MENEJERI KERAK»): две строки заголовка (первая белая, вторая акцентная)."""
    words = re.sub(r"\s+", " ", headline or "").strip(" !.").upper().split()
    if len(words) <= 1:
        return " ".join(words), ""
    cut = max(1, len(words) // 2)
    return " ".join(words[:cut]), " ".join(words[cut:])


def age_badge(data: VacancyData) -> str | None:
    for item in data.requirements:
        low = item.lower()
        found = re.search(r"(\d{2})\s*[-–—]\s*(\d{2})\s*(?:yosh|лет|yoshgacha|yoshdan)", low)
        if found:
            return f"{found.group(1)}–{found.group(2)} yosh"
        found = re.search(r"(\d{2})\s*(?:yoshdan|yosh va|dan katta|\+)", low)
        if found:
            return f"{found.group(1)}+ yosh"
    return None


def pretty_phone(phone: str | None) -> str | None:
    first = (phone or "").split("|")[0].strip()
    digits = re.sub(r"\D", "", first)
    if len(digits) == 12 and digits.startswith("998"):
        return f"+998 {digits[3:5]} {digits[5:8]} {digits[8:10]} {digits[10:12]}"
    return first or None


def cut_words(text: str | None, limit: int) -> str | None:
    """Обрезка по границе слова БЕЗ многоточия (модель рисует «…» буквально) — запасной путь, если нейросеть не дала короткий текст."""
    text = re.sub(r"\s+", " ", str(text or "")).strip(" .;,:-–—")
    if not text:
        return None
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0] if " " in text[:limit] else text[:limit]
    if cut.count("(") > cut.count(")"):          # не оставляем висящую скобку
        cut = cut[: cut.rfind("(")]
    return cut.strip(" .;,:-–—(") or None


def poster_title(data: VacancyData) -> str:
    """Крупный заголовок плаката: короткий от нейросети (2–4 слова) или обрезанный полный."""
    return data.short_title or cut_words(data.headline, 38) or "Xodim kerak"


_BRAND_CAMERA_VARIATIONS = (
    "medium three-quarter editorial portrait with warm natural studio key light and rich creamy depth of field",
    "dynamic slightly-angled candid action shot mid-work with crisp architectural rim lighting and authentic expression",
    "bright inviting eye-level commercial photograph showing authentic tools and real workplace depth behind the specialist",
)


def build_brand_poster_prompt(
    data: VacancyData,
    *,
    scene: str | None = None,
    variation: int = 0,
    extra_note: str | None = None,
) -> str:
    """Фирменный 3:2 Telegram-постер ISHDASIZ (по одобренному референсу Пример 1/3):
    глубокий синий #07193A + фирменный жёлтый #FFD400 + логотип ISHDASIZ + органическая рамка справа
    с фотосценой, на 100% совпадающей с профессией, компанией и описанием вакансии."""
    title = poster_title(data)
    region = region_name(data.region_tag).upper()
    place = data.short_place or (cut_words(data.address, 34) if data.address else None)
    loc_text = f"{region}" + (f" · {place}" if place and region.lower() not in place.lower() else "")
    phone = pretty_phone(data.phone)
    handle = vac_handle(data.telegram)
    salary = data.short_salary or cut_words(data.salary, 32)
    schedule = data.short_schedule or cut_words(data.schedule, 28)
    company = cut_words(data.company, 36) if data.company else None

    rows: list[str] = []
    if company:
        rows.append(f'Building/company icon: "{company}" (clean bold white)')
    rows.append(f'Location pin icon: "{loc_text}" (clean bold white)')
    if schedule:
        rows.append(f'Clock icon: "{schedule}" (clean white)')
    if phone:
        rows.append(f'Phone icon: "{phone}" (clean bold white)')
    elif handle:
        rows.append(f'Telegram icon: "{handle}" (clean bold white)')
    if salary:
        rows.append(f'Dollar/wallet icon: "{salary}" (LARGER bold luminous yellow #FFD400 — primary eye-catcher)')

    rows_block = "\n".join(f"    {i}. {r}" for i, r in enumerate(rows, 1))
    cam_var = _BRAND_CAMERA_VARIATIONS[variation % len(_BRAND_CAMERA_VARIATIONS)]
    job_context = " | ".join(filter(None, [
        f"Job title: {data.headline}",
        f"Company: {data.company}" if data.company else None,
        f"Duties: {'; '.join(data.duties[:3])}" if data.duties else None,
        f"Requirements: {'; '.join(data.requirements[:3])}" if data.requirements else None,
    ]))
    scene_desc = (scene or data.image_prompt or "").strip().rstrip(".")
    extra_block = f"\nADDITIONAL ART DIRECTION FROM OWNER: {extra_note.strip()}" if extra_note and extra_note.strip() else ""

    return (
        "Reimagine and upgrade the attached ISHDASIZ job poster into an ultra-crisp, 2026 flagship ad-agency "
        "LANDSCAPE 3:2 banner tailored specifically for Telegram feeds. Preserve the unmistakable signature ISHDASIZ brand DNA "
        "(deep luxurious midnight navy #07193A background, vibrant electric yellow #FFD400 accents, crisp pure white typography, "
        "the exact ISHDASIZ wordmark top-left with a sleek yellow accent bar beneath it, and the curved bright yellow bottom-left "
        "Telegram corner badge reading 'ISHDASIZ' with 'ISH TOPING VA ISHCHI OLING!'), while elevating EVERY visual detail:\n"
        "- Background: rich deep midnight navy (#07193A) with subtle luxury studio radial glow and fine architectural depth "
        "(ZERO flat cheap template look).\n"
        "- Left ~50% typography block (razor-sharp Swiss alignment, generous breathing room, ZERO clutter):\n"
        "  • Giant bold italic display title: 'ISHGA' (pure white) and 'TAKLIF' (luminous yellow #FFD400)\n"
        f"  • Crisp vertical yellow bar + bold white headline EXACTLY: \"{title}\"\n"
        "  • Sleek minimalist circular yellow line-icons aligned cleanly with crisp modern text — render ONLY these exact items:\n"
        f"{rows_block}\n"
        "- Right ~48% of the canvas: sleek large rounded-corner organic photo window (matching the curved frame in the reference) "
        "with a crisp glowing white/subtle edge, containing a breathtaking photorealistic 85mm photograph that 100% MATCHES THIS EXACT JOB:\n"
        f"  • Vacancy context: {job_context}\n"
        + (f"  • Specific visual scene to photograph: {scene_desc}.\n" if scene_desc else "")
        + f"  • Photography direction: {cam_var}; authentic Uzbek / Central Asian specialist wearing genuine attire for this exact role, "
        "natural skin texture, real tools/products/environment of this specific business (NEVER reuse the auto-shop photo from the reference "
        "unless this vacancy is actually an auto shop — the reference is ONLY for the navy/yellow ISHDASIZ frame, logo, and layout!)."
        f"{extra_block}\n"
        "- TEXT ACCURACY: render EVERY quoted Uzbek Latin string character for character (exact digits, apostrophes, spacing). "
        "NEVER copy any old text ('Premio Avtotuning', '+998 99 008 44 44', 'SOTUVCHI') from the reference image! "
        "Add ZERO watermarks, extra slogans, duplicate words, or gibberish.\n"
        "- QUALITY: razor-sharp 2K vector-grade typography, cinema color grading, pristine Telegram readability."
    )


def build_poster_prompt(data: VacancyData, *, scene: str | None = None, design: dict | str | None = None) -> str:
    """Промпт постера для Nano Banana: дизайн-бриф выбранного стиля (палитра, раскладка, фото) + ТОЧНЫЕ тексты + зона под логотип слева внизу."""
    if isinstance(design, str):
        design = _DESIGN_BY_ID.get(design)
    design = design or _DESIGN_BY_ID["gold_black"]
    if design["id"] == ISHDASIZ_BRAND_ID:
        return build_brand_poster_prompt(data, scene=scene)
    line1, line2 = split_headline(poster_title(data))
    region = region_name(data.region_tag)
    full_place = data.address if data.address and region.lower() in data.address.lower() else ", ".join(filter(None, [data.address, region]))
    place = data.short_place or cut_words(full_place, 40)
    pill = "YANGI VAKANSIYA!" if "taklif" in (data.headline or "").lower() else "ISHGA TAKLIF QILAMIZ!"
    phone = pretty_phone(data.phone)
    handle = vac_handle(data.telegram)
    texts = [f'Small tag (letter-spaced, accent colour): "{data.region_tag}"',
             f'HEADLINE — huge, ALL CAPS, two lines: line 1 "{line1}"'
             + (f', line 2 in the accent colour "{line2}"' if line2 else ""),
             f'Pill label (accent-coloured rounded label, bold): "{pill}"']
    if data.company:
        texts.append(f'Company name (small, near the pill): "{cut_words(data.company, 40)}"')
    salary = data.short_salary or cut_words(data.salary, 32)
    if salary:
        texts.append(f'Info card with a wallet icon in a circle — label "Oylik maosh:" and below it the value, large, bold, accent colour: "{salary}"')
    schedule = data.short_schedule or cut_words(data.schedule, 30)
    if schedule:
        texts.append(f'Info card with a clock icon in a circle — label "Ish vaqti:" and below it, bold: "{schedule}"')
    if place:
        texts.append(f'Location row with a map-pin icon: "{place}"')
    perks = [p for p in (data.short_perks or [cut_words(b, 22) for b in data.benefits]) if p and len(p) >= 4][:3]
    if perks:
        texts.append("Minimalist perks line — " + str(len(perks)) + " crisp sleek micro-tags separated by subtle dots or tiny line-icons, exactly: "
                     + ", ".join(f'"{p}"' for p in perks))
    badge = age_badge(data)
    if badge:
        texts.append(f'Round accent-coloured badge: "{badge}"')
    contacts = []
    if phone:
        contacts.append(f'a sleek phone icon followed by the text "{phone}"')
    if handle:
        contacts.append(f'a sleek Telegram icon followed by the text "{handle}"')
    if contacts:
        texts.append("Contact strip styled seamlessly into the design: " + " ; ".join(contacts))
    numbered = "\n".join(f"{i}. {t}" for i, t in enumerate(texts, 1))
    subject = (scene or "").strip().rstrip(".")
    return "\n".join([
        "Design a breathtaking, ultra-saturated, ad-agency-grade JOB VACANCY POSTER for a premier Telegram jobs channel in Uzbekistan. "
        "Landscape 3:2, razor-sharp 2K editorial billboard quality (Apple / Nike / Vogue / top creative agency standard — NEVER a cheap Canva "
        "template or clunky generic flyer).",
        "",
        f"STYLE: {design['style']}",
        "",
        f"COMPOSITION & ART DIRECTION: {design['layout']} Bold sculptural hierarchy: HUGE headline → dramatic glowing salary focal point → "
        "streamlined details → sleek contact anchor. Integrate typography organically with lighting, atmospheric gradients and foreground depth "
        "(avoid clunky boxy borders, heavy clip-art cards, plastic stock-photo cutouts or overcrowded micro-widgets). Generous margins, razor "
        "alignment, rich color depth and cinema contrast.",
        "",
        "PHOTO (photorealistic editorial cinema photography): " + (f"scene — {subject}; " if subject else "") + f"profession — {poster_title(data)}"
        + (f" at {data.company}" if data.company else "") + ". "
        + ("" if subject else f"{design['photo']} ")
        + "Authentic Uzbek / Central Asian people with real natural skin texture, genuine warm expression and hands, dressed "
        "appropriately for the real job; captured on 85mm prime lens with rich natural filmic lighting and shallow depth of field.",
        "",
        "TEXT — render every string EXACTLY as given inside quotes, in Uzbek Latin, character for character (exact apostrophes, digits, spacing). "
        "Add ZERO extra words, slogans, watermarks or gibberish:",
        numbered,
        "",
        "RESERVED ZONE: the bottom-left corner (left third of the width, bottom 18% of the height) must remain clean unobstructed background — "
        "the same gradient, texture or photo flows naturally through it. NO panel, box, card, strip, outline, text or icon there; bottom strips "
        "start strictly to the right of it. A channel logo will be overlaid there later — do not draw any logo, placeholder or channel name.",
        "ONLY THE LISTED ELEMENTS: draw strictly what is listed under TEXT. If the layout mentions any element absent from TEXT (a badge, perks, "
        "company name, second card), omit it completely. Never draw seals, stamps or stickers carrying words, never repeat a word of the headline, "
        "and never write meta labels such as \"badge\", \"logo\" or \"approved\".",
        "QUALITY: flawless Uzbek Latin spelling, ultra-crisp vector-sharp typography, rich saturated color grading, zero distorted letters or artifacts.",
    ])


def vac_handle(value: str | None) -> str | None:
    name = username_from_telegram(value)
    return f"@{name}" if name else None


def default_image_prompt(headline: str) -> str:
    return build_image_prompt(VacancyData(headline=headline, intro=None, company=None, region_tag=VACANCY_DEFAULT_REGION_TAG,
                                          address=None, salary=None, schedule=None))


# ------------------------------------------------------------------ render
def _append_blank(lines: list[str]) -> None:
    if lines and lines[-1] != "":
        lines.append("")


def _section(lines: list[str], title: str, items: list[str]) -> None:
    if not items:
        return
    lines.append(title)
    lines.extend(f"{_BULLET} {_h(item)}" for item in items)
    _append_blank(lines)


def format_vacancy_post(data: VacancyData, *, premium: bool = True, footer_url: str = "https://t.me/ishdasiz") -> str:
    lines: list[str] = [f"{_emoji('top', premium)} <b><i>{_h(data.headline)}</i></b>", _VACANCY_DIVIDER, ""]

    if data.intro:
        lines.append(f"{_emoji('intro', premium)} {_h(data.intro)}")
        _append_blank(lines)

    if data.company:
        lines.append(f"<b>Kompaniya:</b> <b>{_h(data.company)}</b>")
    lines.append(f"<b>Hudud:</b> <b>{_h(data.region_tag.upper())}</b>")
    if data.address:
        lines.append(f"{_emoji('location', premium)} <b>Manzil:</b> {_h(data.address)}")
    _append_blank(lines)

    if data.salary:
        lines.append(f"{_emoji('salary', premium)} <b>Oylik maosh:</b>")
        lines.append(_h(data.salary))
        _append_blank(lines)

    if data.schedule:
        lines.append(f"{_emoji('schedule', premium)} <b>Ish vaqti:</b>")
        lines.append(_h(data.schedule))
        _append_blank(lines)

    _section(lines, f"{_emoji('requirements', premium)} <b>Talablar:</b>", data.requirements)
    _section(lines, f"{_emoji('duties', premium)} <b>Vazifalar:</b>", data.duties)
    _section(lines, f"{_emoji('benefits', premium)} <b>Qulayliklar:</b>", data.benefits)
    for section in data.extra_sections:
        _section(lines, f"{_emoji('extra', premium)} <b>{_h(section.title.rstrip(':'))}:</b>", section.items)

    if data.phone:
        lines.append(f"{_emoji('phone', premium)} <b>Aloqa:</b> {_h(data.phone)}")
    if data.telegram:
        lines.append(f"{_emoji('telegram', premium)} <b>Telegram:</b> {_h(data.telegram)}")
    if data.phone or data.telegram:
        _append_blank(lines)

    quote_text = _h(_VACANCY_DISCLAIMER_LINES[0]) + "\n" + _h(_VACANCY_DISCLAIMER_LINES[1])
    lines.append(f"<blockquote>{quote_text}</blockquote>")
    _append_blank(lines)
    lines.append(f'{_emoji("footer", premium)} <a href="{footer_url}"><b>ISHDASIZ</b></a> - <b>{_h(_VACANCY_FOOTER_TEXT)}</b>')

    while lines and not lines[-1].strip():
        lines.pop()
    return "\n".join(lines)


# 07.10, его требование: фото ВСЕГДА в одном сообщении с текстом вакансии. У бота подпись к фото — не больше 1024 знаков
# (длиннее — только отдельным сообщением), поэтому длинную вакансию сокращаем до лимита: сначала второстепенное, а зарплата,
# график, условия, контакты и юридический блок остаются.
CAPTION_LIMIT = 1024


def visible_len(post_html: str) -> int:
    """Длина поста для лимита Telegram: без тегов, эмодзи считаем по UTF-16 (как считает сам Telegram)."""
    plain = html.unescape(re.sub(r"<[^>]+>", "", post_html or ""))
    return len(plain.encode("utf-16-le")) // 2


def _cap_lists(count: int):
    def step(data: VacancyData) -> None:
        data.requirements = data.requirements[:count]
        data.duties = data.duties[:count]
        data.benefits = data.benefits[:count]
    return step


def _drop_extra(data: VacancyData) -> None:
    data.extra_sections = []


def _drop_intro(data: VacancyData) -> None:
    data.intro = None


def _drop_duties(data: VacancyData) -> None:
    data.duties = []


def _shorten_texts(data: VacancyData) -> None:
    data.salary = _short(data.salary, 110)
    data.schedule = _short(data.schedule, 90)
    data.address = _short(data.address, 80)
    data.requirements = [_short(item, 80) or item for item in data.requirements]
    data.benefits = [_short(item, 80) or item for item in data.benefits]


_TRIM_STEPS = (_drop_extra, _cap_lists(5), _cap_lists(4), _drop_intro, _cap_lists(3), _drop_duties, _shorten_texts,
               _cap_lists(2), _cap_lists(1))


def fit_post(data: VacancyData, *, premium: bool = True, footer_url: str = "https://t.me/ishdasiz",
             limit: int = CAPTION_LIMIT) -> tuple[str, bool]:
    """Пост для канала, который влезает в подпись к фото. → (html, сокращён ли). Если и после всех сокращений длиннее лимита
    (почти невозможно), отдаём как есть — отправка тогда пойдёт двумя сообщениями."""
    post = format_vacancy_post(data, premium=premium, footer_url=footer_url)
    if visible_len(post) <= limit:
        return post, False
    work = copy.deepcopy(data)
    for step in _TRIM_STEPS:
        step(work)
        post = format_vacancy_post(work, premium=premium, footer_url=footer_url)
        if visible_len(post) <= limit:
            break
    return post, True


# ------------------------------------------------------------------ detect
_VACANCY_KEYWORDS = (
    "вакан", "требует", "требуется", "должность", "зарплат", "оклад", "график", "обязанност", "требован",
    "ish kerak", "ishga kerak", "ishga olamiz", "ishga taklif", "vakans", "bo'sh ish", "bo‘sh ish", "lavozim",
    "xodim kerak", "maosh", "ish vaqti", "talablar", "vazifalar", "qulayliklar", "ish haqi",
    "vacancy", "hiring", "salary", "requirements", "responsibilities",
)
_JOB_WORDS = (
    "kerak", "ishga", "vakans", "вакан", "требуется", "bo'sh ish", "bo‘sh ish", "lavozim", "xodim", "ish o'rni",
    "taklif qilamiz", "ищем", "приглаша", "hiring",
)


def looks_like_vacancy(text: str) -> bool:
    normalized = re.sub(r"\s+", " ", text or "").strip().lower()
    if len(normalized) < 16:
        return False
    hits = sum(1 for token in _VACANCY_KEYWORDS if token in normalized)
    has_phone = bool(extract_phones(normalized))
    has_tg = "t.me/" in normalized or "telegram" in normalized or "телеграм" in normalized or "@" in normalized
    has_job_word = any(token in normalized for token in _JOB_WORDS)
    if has_job_word and (has_phone or has_tg or hits >= 1):
        return True
    return hits >= 2 or (hits >= 1 and has_phone) or (has_phone and has_tg)
