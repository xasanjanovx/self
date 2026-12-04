"""Telegram Rich Messages (Bot API 10.1/10.2) — оформление вакансий и статей с крупными заголовками,
списками, встроенным фото и мелким дисклеймером (<footer>), без жёсткого лимита подписи в 1024 знака."""
from __future__ import annotations

import html
import json
import logging
import re
from typing import Any

import httpx
from aiogram import Bot
from aiogram.types import InlineKeyboardMarkup

from . import emoji as pe
from . import image_gen
from . import vacancy as vac
from .ai import VacancyData

logger = logging.getLogger(__name__)

_client: httpx.AsyncClient | None = None


def _http() -> httpx.AsyncClient:
    global _client
    if _client is None or _client.is_closed:
        _client = httpx.AsyncClient(timeout=httpx.Timeout(45.0, connect=15.0))
    return _client


def _h(value: str) -> str:
    return html.escape(str(value or ""), quote=False)


def _tel_href(phone: str) -> str:
    digits = re.sub(r"[^\d+]", "", phone)
    return digits if digits.startswith("+") else f"+{digits}" if digits else phone


def rich_channel_buttons_html(
    contact_url: str | None = None,
    ad_url: str | None = None,
    *,
    premium: bool = True,
    lang: str = "uz",
) -> str:
    """Синие кнопки `<tg-button-row>` внутри Rich-поста (Bot API 10.2 / MTProto PageBlockButtonRow).

    В отличие от обычных `reply_markup` кнопок (где Telegram в каналах вырезает `icon_custom_emoji_id`),
    внутренние `<tg-button>` поддерживают `<tg-emoji>` прямо в тексте кнопки — после правки через Premium-аккаунт
    владельца (`tg_user.edit_rich_post`) в канале отображаются синие кнопки с настоящими анимированными премиум-иконками.
    """
    from .keyboards import AD_BUTTON_TEXT, t

    items: list[tuple[str, str]] = []
    if contact_url:
        items.append((t(lang, "vacancy_contact"), contact_url))
    if ad_url:
        items.append((AD_BUTTON_TEXT, ad_url))
    if not items:
        return ""

    buttons: list[str] = []
    for raw_label, url in items:
        safe_url = html.escape(url, quote=True)
        if premium:
            clean_text, emoji_id = pe.split_icon(raw_label)
            if emoji_id and clean_text:
                lead = raw_label[: len(raw_label) - len(clean_text)].strip() or "✨"
                label_html = f'<tg-emoji emoji-id="{emoji_id}">{_h(lead)}</tg-emoji> {_h(clean_text)}'
            else:
                label_html = pe.premiumize(_h(raw_label)) or _h(raw_label)
        else:
            label_html = _h(raw_label)
        buttons.append(f'<tg-button type="url" style="primary" url="{safe_url}">{label_html}</tg-button>')
    return '<tg-button-row align="center">' + "".join(buttons) + "</tg-button-row>"


def format_vacancy_rich_html(
    data: VacancyData,
    *,
    has_banner: bool = True,
    premium: bool = True,
    footer_url: str = "https://t.me/ishdasiz",
    header_note: str | None = None,
    contact_url: str | None = None,
    ad_url: str | None = None,
) -> str:
    """Rich HTML (Bot API 10.2) для поста вакансии:
      • встроенное фото сверху (tg://photo?id=banner)
      • крупный заголовок <h1> с премиум-эмодзи из vacancy._EMOJI_META
      • подсвеченная зарплата <mark> + ключевые поля
      • структурированные секции <h3> + <ul><li> (без обрезки на 1024 знака!)
      • кликабельные телефоны <a href="tel:..."> и @telegram
      • разделитель <hr/> и мелкий дисклеймер/подпись в <footer>
    """
    def _em(name: str) -> str:
        return vac._emoji(name, premium)

    comp_icon = pe.e("💼", pe.ID_VACANCY) if premium else "💼"

    blocks: list[str] = []
    if header_note:
        blocks.append(f"<p><i>{_h(header_note)}</i></p>")
    if has_banner:
        blocks.append('<img src="tg://photo?id=banner"/>')

    blocks.append(f"<h1>{_em('top')} {_h(data.headline or 'Xodim kerak')}</h1>")

    if data.intro:
        blocks.append(f"<p>{_em('intro')} <i>{_h(data.intro)}</i></p>")

    # Ключевые факты: зарплата подсвечена <mark>, регион/компания/адрес/график — компактным блоком
    meta_lines: list[str] = []
    if data.salary:
        meta_lines.append(f"{_em('salary')} <b>Oylik maosh:</b> <mark><b>{_h(data.salary)}</b></mark>")
    if data.company:
        meta_lines.append(f"{comp_icon} <b>Kompaniya:</b> <b>{_h(data.company)}</b>")
    region_tag = (data.region_tag or vac.VACANCY_DEFAULT_REGION_TAG).upper()
    loc_line = f"{_em('location')} <b>Hudud:</b> <b>{_h(region_tag)}</b>"
    if data.address:
        loc_line += f" — {_h(data.address)}"
    meta_lines.append(loc_line)
    if data.schedule:
        meta_lines.append(f"{_em('schedule')} <b>Ish vaqti:</b> {_h(data.schedule)}")
    if meta_lines:
        blocks.append("<blockquote>" + "<br>".join(meta_lines) + "</blockquote>")

    def _add_list(icon_html: str, title: str, items: list[str]) -> None:
        clean = [str(it).strip() for it in items if str(it or "").strip()]
        if not clean:
            return
        li = "".join(f"<li>{_h(it)}</li>" for it in clean)
        blocks.append(f"<h3>{icon_html} {_h(title)}</h3>\n<ul>{li}</ul>")

    _add_list(_em("requirements"), "Talablar", data.requirements)
    _add_list(_em("duties"), "Vazifalar", data.duties)
    _add_list(_em("benefits"), "Qulayliklar", data.benefits)
    for sec in data.extra_sections:
        _add_list(_em("extra"), sec.title.rstrip(":"), sec.items)

    # Контакты
    contact_lines: list[str] = []
    if data.phone:
        phone_links = []
        for raw_p in [p.strip() for p in data.phone.split("|") if p.strip()]:
            href = _tel_href(raw_p)
            phone_links.append(f'<a href="tel:{_h(href)}"><b>{_h(raw_p)}</b></a>')
        if phone_links:
            contact_lines.append(f"{_em('phone')} <b>Telefon:</b> " + "  ·  ".join(phone_links))
    if data.telegram:
        tg_handle = data.telegram if data.telegram.startswith("@") else f"@{data.telegram}"
        contact_lines.append(f"{_em('telegram')} <b>Telegram:</b> {_h(tg_handle)}")
    if contact_lines:
        blocks.append("<h3>Aloqa</h3>\n<p>" + "<br>".join(contact_lines) + "</p>")

    blocks.append("<hr/>")
    disclaimer = (
        "E'lonlardagi ma'lumotlar uchun kanal ma'muriyati javobgar emas. "
        "Shaxsiy ma'lumotlaringizni bermang, ish beruvchi pul so'rasa — adminni ogohlantiring. Ogoh bo'ling!"
    )
    safe_url = html.escape(footer_url or "https://t.me/ishdasiz", quote=True)
    blocks.append(
        f'<footer>{_em("duties")} {_h(disclaimer)}<br><br>'
        f'{_em("footer")} <a href="{safe_url}"><b>ISHDASIZ</b></a> — <b>Tez va oson ish toping!</b></footer>'
    )
    btn_row = rich_channel_buttons_html(contact_url, ad_url, premium=premium)
    if btn_row:
        blocks.append(btn_row)
    out = "\n".join(blocks)
    return (pe.premiumize(out) or out) if premium else out


def _dump_markup(markup: InlineKeyboardMarkup | dict[str, Any] | None) -> dict[str, Any] | None:
    if markup is None:
        return None
    if isinstance(markup, dict):
        return markup
    return markup.model_dump(exclude_none=True)


def _extract_photo_file_id(msg_obj: dict[str, Any]) -> str | None:
    # В обычном Message — photo[-1].file_id; в RichMessage медиа может лежать внутри rich_message.blocks
    photos = msg_obj.get("photo")
    if isinstance(photos, list) and photos:
        fid = photos[-1].get("file_id")
        if fid:
            return str(fid)
    rm = msg_obj.get("rich_message") or {}
    for blk in rm.get("blocks") or []:
        if not isinstance(blk, dict):
            continue
        p = blk.get("photo")
        if isinstance(p, list) and p and p[-1].get("file_id"):
            return str(p[-1]["file_id"])
    return None


async def send_rich_message(
    bot_token: str,
    chat_id: int | str,
    html_body: str,
    *,
    image: bytes | str | None = None,
    reply_markup: InlineKeyboardMarkup | dict[str, Any] | None = None,
    disable_notification: bool = False,
) -> dict[str, Any]:
    """Отправка через Bot API 10.1/10.2 `sendRichMessage` (поддерживает и bytes, и file_id)."""
    url = f"https://api.telegram.org/bot{bot_token}/sendRichMessage"
    rich_obj: dict[str, Any] = {"html": html_body}
    files: dict[str, Any] | None = None

    if isinstance(image, bytes):
        try:
            image = image_gen.normalize_for_telegram(image)
        except Exception:
            pass
        rich_obj["media"] = [{"id": "banner", "media": {"type": "photo", "media": "attach://banner_img"}}]
        files = {"banner_img": ("vacancy.jpg", image, "image/jpeg")}
    elif isinstance(image, str) and image.strip():
        rich_obj["media"] = [{"id": "banner", "media": {"type": "photo", "media": image.strip()}}]

    form: dict[str, str] = {
        "chat_id": str(chat_id),
        "rich_message": json.dumps(rich_obj, ensure_ascii=False),
    }
    if disable_notification:
        form["disable_notification"] = "true"
    dumped_kb = _dump_markup(reply_markup)
    if dumped_kb:
        form["reply_markup"] = json.dumps(dumped_kb, ensure_ascii=False)

    http = _http()
    if files:
        resp = await http.post(url, data=form, files=files)
    else:
        payload: dict[str, Any] = {"chat_id": chat_id, "rich_message": rich_obj}
        if disable_notification:
            payload["disable_notification"] = True
        if dumped_kb:
            payload["reply_markup"] = dumped_kb
        resp = await http.post(url, json=payload)

    data = resp.json()
    if not data.get("ok"):
        raise RuntimeError(f"sendRichMessage failed ({data.get('error_code', resp.status_code)}): {data.get('description', resp.text[:200])}")
    return dict(data.get("result") or {})


async def edit_rich_message(
    bot_token: str,
    chat_id: int | str,
    message_id: int,
    html_body: str,
    *,
    reply_markup: InlineKeyboardMarkup | dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Редактировать существующее сообщение (обычное или Rich) на месте в Rich Message (Bot API 10.2)."""
    url = f"https://api.telegram.org/bot{bot_token}/editMessageText"
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "message_id": int(message_id),
        "rich_message": {"html": html_body},
    }
    dumped_kb = _dump_markup(reply_markup)
    if dumped_kb:
        payload["reply_markup"] = dumped_kb
    resp = await _http().post(url, json=payload)
    data = resp.json()
    if not data.get("ok"):
        raise RuntimeError(
            f"editMessageText(rich) failed ({data.get('error_code', resp.status_code)}): "
            f"{data.get('description', resp.text[:200])}"
        )
    return dict(data.get("result") or {})


async def send_rich_vacancy(
    bot: Bot,
    chat_id: int | str,
    data: VacancyData,
    *,
    image: bytes | str | None = None,
    reply_markup: InlineKeyboardMarkup | None = None,
    premium: bool = True,
    footer_url: str = "https://t.me/ishdasiz",
    header_note: str | None = None,
    contact_url: str | None = None,
    ad_url: str | None = None,
) -> tuple[list[int], str | None, int]:
    """Опубликовать вакансию как Rich-статью (Bot API 10.2) → (ids, file_id, post_id)."""
    html_body = format_vacancy_rich_html(
        data,
        has_banner=image is not None,
        premium=premium,
        footer_url=footer_url,
        header_note=header_note,
        contact_url=contact_url,
        ad_url=ad_url,
    )
    msg = await send_rich_message(bot.token, chat_id, html_body, image=image, reply_markup=reply_markup)
    mid = int(msg.get("message_id") or 0)
    fid = _extract_photo_file_id(msg) or (image if isinstance(image, str) else None)
    return ([mid] if mid else []), fid, mid


def should_render_rich(text: str) -> bool:
    """Определить, стоит ли показывать ответ JES в красивом Rich-стиле статьи (без фото):
    короткие ответы и подтверждения остаются обычными и мгновенными; длинные структурированные
    разборы, аналитика, планы и справки — оформляются как аккуратная статья с крупными заголовками."""
    clean = (text or "").strip()
    if len(clean) < 140:
        return False
    if len(clean) >= 420:
        return True
    lines = [ln.strip() for ln in clean.splitlines() if ln.strip()]
    has_heading = any(ln.startswith(("# ", "## ", "### ")) for ln in lines)
    bullet_count = sum(1 for ln in lines if ln.startswith(("• ", "- ", "* ")) or re.match(r"^\d+\.\s+", ln))
    return has_heading or bullet_count >= 4 or (len(clean) >= 280 and "\n\n" in clean)


def _inline_rich(text: str) -> str:
    """Безопасное инлайн-форматирование текста в Rich HTML: **жирный**, *курсив*, `код`, ==подсветка==."""
    s = html.escape(text, quote=False)
    s = re.sub(r"`([^`\n]+)`", r"<code>\1</code>", s)
    s = re.sub(r"==([^=\n]+)==", r"<mark><b>\1</b></mark>", s)
    s = re.sub(r"\*\*([^\n*](?:.*?[^\n*])?)\*\*", r"<b>\1</b>", s)
    s = re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)", r"<i>\1</i>", s)
    return s


def markdown_to_rich_html(text: str, *, title: str | None = None, footer_html: str = "") -> str:
    """Преобразовать структурированный ответ агента/справки в чистый Telegram Rich Article HTML (без фото)."""
    blocks: list[str] = []
    if title:
        blocks.append(f"<h1>{_inline_rich(title.strip())}</h1>")

    raw_lines = (text or "").replace("\r\n", "\n").split("\n")
    ul_buf: list[str] = []
    ol_buf: list[str] = []
    quote_buf: list[str] = []
    para_buf: list[str] = []
    used_h1 = bool(title)

    def _flush() -> None:
        if ul_buf:
            blocks.append("<ul>" + "".join(f"<li>{_inline_rich(x)}</li>" for x in ul_buf) + "</ul>")
            ul_buf.clear()
        if ol_buf:
            blocks.append("<ol>" + "".join(f"<li>{_inline_rich(x)}</li>" for x in ol_buf) + "</ol>")
            ol_buf.clear()
        if quote_buf:
            blocks.append("<blockquote>" + "<br>".join(_inline_rich(x) for x in quote_buf) + "</blockquote>")
            quote_buf.clear()
        if para_buf:
            blocks.append("<p>" + "<br>".join(_inline_rich(x) for x in para_buf) + "</p>")
            para_buf.clear()

    for line in raw_lines:
        s = line.strip()
        if not s:
            _flush()
            continue
        if s in {"---", "***", "___"}:
            _flush()
            blocks.append("<hr/>")
            continue
        m_h = re.match(r"^(#{1,3})\s+(.+)$", s)
        if m_h:
            _flush()
            lvl = len(m_h.group(1))
            tag = "h1" if (lvl == 1 and not used_h1) else ("h2" if lvl <= 2 else "h3")
            if tag == "h1":
                used_h1 = True
            blocks.append(f"<{tag}>{_inline_rich(m_h.group(2).strip())}</{tag}>")
            continue
        # Строка вида «**Заголовок раздела**» или «📊 **Итог недели**» — делаем красивым подзаголовком
        m_bold_head = re.match(r"^([^\w\s]{1,3}\s*)?\*\*([^*\n]{3,75})\*\*:?$", s)
        if m_bold_head and not ul_buf and not ol_buf and not para_buf:
            _flush()
            prefix = (m_bold_head.group(1) or "").strip()
            head_txt = (f"{prefix} " if prefix else "") + m_bold_head.group(2).strip()
            tag = "h1" if not used_h1 and not blocks else "h3"
            if tag == "h1":
                used_h1 = True
            blocks.append(f"<{tag}>{_inline_rich(head_txt)}</{tag}>")
            continue
        if s.startswith("> "):
            if not quote_buf:
                _flush()
            quote_buf.append(s[2:].strip())
            continue
        m_ul = re.match(r"^(?:•|-|\*)\s+(.+)$", s)
        if m_ul:
            if not ul_buf:
                _flush()
            ul_buf.append(m_ul.group(1).strip())
            continue
        m_ol = re.match(r"^\d+[.)]\s+(.+)$", s)
        if m_ol:
            if not ol_buf:
                _flush()
            ol_buf.append(m_ol.group(1).strip())
            continue
        if ul_buf or ol_buf or quote_buf:
            _flush()
        para_buf.append(s)

    _flush()
    if footer_html:
        blocks.append("<hr/>")
        blocks.append(f"<footer>{footer_html}</footer>")
    out = "\n".join(blocks) or f"<p>{_inline_rich(text)}</p>"
    return pe.premiumize(out) or out


_CARD_RE = re.compile(r"^(.*?)\n(<blockquote(?:\s+expandable)?>)(.*?)</blockquote>$", re.S)
_HERO_MONEY_RE = re.compile(r"^(?:💼|<tg-emoji[^>]*>💼</tg-emoji>)\s*<b>(.+?)</b>$")
_HERO_KCAL_RE = re.compile(
    r"^(?:(?:🔥|🍽|<tg-emoji[^>]*>[^<]+</tg-emoji>)\s*)?<b>([\d\s]+)</b>\s*/\s*([\d\s]+)\s*(ккал|kkal|kcal)$",
    re.I,
)


def _strip_outer_b(s: str) -> str:
    return re.sub(r"</?b>", "", s).strip()


def ui_html_to_rich(classic_html: str, *, hero_lines: tuple[str, ...] = ()) -> str:
    """Преобразует любой экран на `ui.title` + `ui.card` + `ui.join` в единый Telegram Rich Article (без фото):
      • заголовок `ui.title` → крупный `<h1>` + курсивный подзаголовок `<p><i>...</i></p>`
      • карточки `ui.card` → подзаголовок `<h3>` + аккуратный `<blockquote>` (с `<br>`)
      • ключевые цифры (баланс, калории, или переданные `hero_lines`) → крупный `<h2><mark><b>...</b></mark></h2>`
      • все эмодзи автоматически переводятся в премиум `<tg-emoji>`
    """
    raw = (classic_html or "").strip()
    if not raw:
        return "<p>—</p>"
    chunks = [c.strip() for c in raw.split("\n\n") if c.strip()]
    out: list[str] = []
    hero_set = {x.strip() for x in hero_lines if x and x.strip()}

    for idx, chunk in enumerate(chunks):
        m_card = _CARD_RE.match(chunk)
        if m_card:
            head, q_open, q_body = m_card.group(1).strip(), m_card.group(2), m_card.group(3).strip()
            if head:
                out.append(f"<h3>{_strip_outer_b(head)}</h3>")
            lines = q_body.splitlines()
            # Выделяем первую строку-KPI крупным <h2><mark> (например баланс в Финансах или калории в Питании)
            promoted: list[str] = []
            rest: list[str] = []
            for ln in lines:
                s = ln.strip()
                m_money = _HERO_MONEY_RE.match(s)
                m_kcal = _HERO_KCAL_RE.match(s)
                if m_money and not promoted:
                    promoted.append(f"<h2><mark><b>{m_money.group(1)}</b></mark></h2>")
                elif m_kcal and not promoted:
                    promoted.append(f"<h2><mark><b>{m_kcal.group(1).strip()}</b> / {m_kcal.group(2).strip()} {m_kcal.group(3)}</mark></h2>")
                elif s in hero_set and not promoted:
                    promoted.append(f"<h2><mark><b>{_strip_outer_b(s)}</b></mark></h2>")
                else:
                    rest.append(ln)
            out.extend(promoted)
            while rest and not rest[0].strip():
                rest.pop(0)
            if rest:
                out.append(q_open + "<br>".join(rest) + "</blockquote>")
            continue

        if idx == 0:
            lines = chunk.splitlines()
            first = lines[0].strip()
            if "<b>" in first:
                out.append(f"<h1>{_strip_outer_b(first)}</h1>")
                if len(lines) > 1:
                    sub = "<br>".join(ln.strip() for ln in lines[1:] if ln.strip())
                    if sub:
                        out.append(f"<p>{sub}</p>")
                continue

        if chunk.startswith("<blockquote"):
            out.append(chunk.replace("\n", "<br>"))
        else:
            out.append("<p>" + chunk.replace("\n", "<br>") + "</p>")

    res = "\n".join(out) or f"<p>{raw}</p>"
    return pe.premiumize(res) or res


def brief_to_rich_html(text: str) -> str:
    """Преобразовать утреннюю или вечернюю сводку (bot/digest.py) в Telegram Rich Article (без фото).

    Первая строка — крупный заголовок <h1>, строка с суммой/калориями — <h2><mark>,
    пункты внимания — аккуратный <blockquote> с премиум-эмодзи.
    """
    raw = (text or "").strip()
    if not raw:
        return "<p>—</p>"
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    out: list[str] = []
    idx = 0
    if lines:
        out.append(f"<h1>{_strip_outer_b(lines[0])}</h1>")
        idx = 1
    if idx < len(lines) and any(lines[idx].startswith(p) for p in ("💼", "💸", "🍽")):
        out.append(f"<h2><mark><b>{_strip_outer_b(lines[idx])}</b></mark></h2>")
        idx += 1
    rest = lines[idx:]
    if rest:
        out.append("<blockquote>" + "<br>".join(rest) + "</blockquote>")
    res = "\n".join(out)
    return pe.premiumize(res) or res


def alert_to_rich_html(text: str, *, lang: str = "ru", critical: bool = False) -> str:
    """Оформить одиночную проактивную подсказку в Rich-стиле (без фото)."""
    raw = (text or "").strip()
    if not raw:
        return "<p>—</p>"
    uz = lang == "uz"
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    if len(lines) >= 2 and "<b>" in lines[0]:
        head = _strip_outer_b(lines[0])
        body = "<br>".join(lines[1:])
        res = f"<h1>{head}</h1>\n<blockquote>{body}</blockquote>"
    else:
        title = ("⚠️ Muhim" if uz else "⚠️ Важно") if critical else ("💡 JES eslatmasi" if uz else "💡 Подсказка JES")
        body = "<br>".join(lines)
        res = f"<h1>{title}</h1>\n<blockquote>{body}</blockquote>"
    return pe.premiumize(res) or res


def merged_alerts_rich_html(texts: list[str], *, lang: str = "ru") -> str:
    """Склеить несколько проактивных подсказок за один проход в ОДНУ чистую Rich-карточку."""
    cleaned = [t.strip() for t in texts if t and t.strip()]
    if not cleaned:
        return "<p>—</p>"
    if len(cleaned) == 1:
        return alert_to_rich_html(cleaned[0], lang=lang)
    uz = lang == "uz"
    head = "💡 JES eslatmalari" if uz else "💡 Подсказки JES"
    blocks = ["<blockquote>" + "<br>".join(ln.strip() for ln in t.splitlines() if ln.strip()) + "</blockquote>" for t in cleaned]
    res = f"<h1>{head}</h1>\n" + "\n".join(blocks)
    return pe.premiumize(res) or res


__all__ = [
    "rich_channel_buttons_html", "format_vacancy_rich_html", "send_rich_message", "edit_rich_message", "send_rich_vacancy",
    "should_render_rich", "markdown_to_rich_html", "ui_html_to_rich",
    "brief_to_rich_html", "alert_to_rich_html", "merged_alerts_rich_html",
]
