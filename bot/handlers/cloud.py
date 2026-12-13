"""Экран /cloud — мониторинг Google Cloud ($300 бонус на 3 мес + $30 депозит + защита $30).

Доступен только владельцу бота (`access.is_owner`).
Совмещает точные данные из BigQuery Billing Export (если подключён) и живой счёт Vertex AI,
показывает остаток обоих балансов, срок сгорания, момент/прогноз старта траты $30 и даёт
тумблер «Защита $30» (пауза Vertex AI при трате депозита).
"""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import date, datetime, timedelta
from typing import Any

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message

from .. import access, billing, emoji as pe, gcloud, gcp_billing, rich_post, ui
from ..keyboards import _btn, cloud_details_keyboard, cloud_panel_keyboard
from ..profile import Profile, h
from ..states import BotStates
from .common import answer_now, get_profile, safe_delete, safe_edit, safe_edit_rich

router = Router(name="cloud")
logger = logging.getLogger(__name__)


def _bar(pct: float, width: int = 10) -> str:
    ratio = max(0.0, min(1.0, float(pct) / 100.0))
    filled = int(round(ratio * width))
    return "▰" * filled + "▱" * (width - filled)


def _fmt_usd(val: float, decimals: int = 2) -> str:
    val = float(val or 0.0)
    if decimals == 2 and 0 < val < 0.01:
        return f"${val:.4f}"
    return f"${val:,.{decimals}f}"


def _fmt_iso_date(raw: str | None) -> str:
    if not raw:
        return "—"
    try:
        return date.fromisoformat(str(raw)[:10]).strftime("%d.%m.%Y")
    except ValueError:
        return str(raw)


def parse_promo_date_input(raw: str, *, today: date | None = None) -> tuple[date | None, date]:
    """Разбор гибкого ввода даты срока бонуса:
      - 28.12.2026 / 2026-12-28 -> дата окончания
      - старт 29.09.2026 / boshlash 29.09.2026 -> старт + 90 дней
      - 29.09.2026;28.12.2026 -> старт и конец
      - 65 / +65 -> N дней от сегодня
    """
    ref = today or gcloud._today()
    text = (raw or "").strip()
    if not text:
        raise ValueError("Пустой ввод даты")

    m_days = re.fullmatch(r"\+?(\d{1,3})\s*(?:д|дн|дней|дня|d|days?|kun)?\.?", text, re.IGNORECASE)
    if m_days:
        days = int(m_days.group(1))
        if not (0 <= days <= 365):
            raise ValueError("Количество дней должно быть от 0 до 365")
        return None, ref + timedelta(days=days)

    def _one(tok: str) -> date | None:
        cleaned = tok.strip()
        for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%d/%m/%Y"):
            try:
                return datetime.strptime(cleaned, fmt).date()
            except ValueError:
                continue
        return None

    m_start = re.match(r"^(?:start|старт|начало|boshlash)\s+(.+)$", text, re.IGNORECASE)
    if m_start:
        start_d = _one(m_start.group(1))
        if start_d is None:
            raise ValueError("Не удалось распознать дату старта")
        return start_d, start_d + timedelta(days=gcloud.TRIAL_DAYS)

    parts = [p.strip() for p in re.split(r"[;,\s]+", text) if p.strip() and p.strip() != "-"]
    if len(parts) == 2:
        d1, d2 = _one(parts[0]), _one(parts[1])
        if d1 and d2:
            if d2 < d1:
                raise ValueError("Дата окончания не может быть раньше даты старта")
            return d1, d2

    single = _one(text)
    if single is not None:
        return None, single

    raise ValueError("Неверный формат даты. Пример: 28.12.2026 или старт 29.09.2026 или 65")


def parse_calibration_input(raw: str) -> tuple[float, float | None]:
    """Разбор ручной сверки остатков из GCP Console: `остаток_бонуса[;остаток_депозита]`."""
    text = (raw or "").strip().replace("$", "").replace("USD", "").replace("usd", "")
    parts = [p.strip() for p in re.split(r"[;\s]+", text) if p.strip()]
    if not parts or len(parts) > 2:
        raise ValueError("Введи остаток бонуса и (опционально) остаток $30. Пример: 284.50;30")

    def _usd(tok: str) -> float:
        val = float(tok.replace(",", "."))
        if val < 0 or val > 100_000:
            raise ValueError("Сумма должна быть от 0 до 100000")
        return round(val, 2)

    return _usd(parts[0]), (_usd(parts[1]) if len(parts) == 2 else None)


def render_cloud_text(full: dict[str, Any], lang: str = "ru", *, notice: str | None = None) -> str:
    """Карточный экран /cloud в стиле JES (RU / UZ)."""
    uz = lang == "uz"
    bonus = full["bonus"]
    dep = full["deposit"]
    spend = full["spend"]

    if full["guard_triggered"]:
        badge = "🛡️ AI pauzada ($30 himoyasi)" if uz else "🛡️ AI на паузе (защита $30)"
    elif dep["started"]:
        badge = "🔴 $30 depozitdan yechilmoqda!" if uz else "🔴 Идёт списание с $30!"
    elif bonus["expired"]:
        badge = "🔴 3 oylik bonus muddati tugagan" if uz else "🔴 Срок 3-месячного бонуса истёк"
    elif bonus["used_pct"] >= 85 or bonus["days_left"] <= 7:
        badge = "🟡 Bonus tugash arafasida" if uz else "🟡 Бонус на исходе"
    else:
        badge = "🟢 Bonus kreditlarda ishlamoqda" if uz else "🟢 Работает на бонусных кредитах"

    # Срок бонуса
    exp_str = _fmt_iso_date(bonus["expires_at"])
    dleft = int(bonus["days_left"])
    if bonus["expired"]:
        exp_line = (
            f"Muddat: <b>{exp_str}</b> (tugaganiga {abs(dleft)} kun)"
            if uz
            else f"Срок: <b>{exp_str}</b> (истёк {abs(dleft)} дн. назад)"
        )
    else:
        exp_line = (
            f"Muddat: <b>{exp_str}</b> gacha (<b>{dleft} kun</b> qoldi)"
            if uz
            else f"Срок: до <b>{exp_str}</b> (осталось <b>{dleft} дн.</b>)"
        )

    # Статус $30 депозита
    if dep["started"]:
        reason_ru = {
            "bigquery_net_charge": "подтверждено биллингом GCP (BigQuery)",
            "bonus_expired": "срок бонуса истёк",
            "bonus_exhausted": "бонус $300 исчерпан",
            "manual_snapshot": "по сверке с GCP Console",
        }.get(dep.get("reason") or "", "")
        reason_uz = {
            "bigquery_net_charge": "GCP BigQuery tasdiqladi",
            "bonus_expired": "bonus muddati tugagan",
            "bonus_exhausted": "$300 bonus tugagan",
            "manual_snapshot": "GCP Console tekshiruvi",
        }.get(dep.get("reason") or "", "")
        why = reason_uz if uz else reason_ru
        extra = ""
        fc = dep.get("first_charge") or {}
        if fc.get("service"):
            when = f" ({str(fc.get('at') or fc.get('day') or '')[:10]})"
            extra = f"\n   ↳ {h(str(fc['service']))}{when}"
        paid_line = (
            "🚨 <b>HA, yechilish boshlangan!</b>" + (f" ({why})" if why else "") + extra
            if uz
            else "🚨 <b>ДА, списание началось!</b>" + (f" ({why})" if why else "") + extra
        )
    else:
        est = _fmt_iso_date(dep.get("estimated_start_date"))
        lf = dep.get("limiting_factor")
        why = (
            ("3 oylik muddat bo'yicha" if lf == "expiry_date" else "sarflanish tezligi bo'yicha")
            if uz
            else ("по сроку 3 мес" if lf == "expiry_date" else "по темпу расхода")
        )
        paid_line = (
            f"✅ Hali ishlatilmayapti · prognoz: <b>~{est}</b> ({why})"
            if uz
            else f"✅ Ещё не тратятся · прогноз старта: <b>~{est}</b> ({why})"
        )

    if full["source"] == "bigquery_hybrid":
        sync_ts = str(full.get("last_export_at") or "")[:16].replace("T", " ")
        src_line = (
            "🔌 BigQuery (to'liq GCP) + Live" + (f" · {sync_ts} UTC" if sync_ts else "")
            if uz
            else "🔌 BigQuery (весь GCP) + Live" + (f" · {sync_ts} UTC" if sync_ts else "")
        )
    elif full["source"] == "snapshot_live":
        src_line = "🎚️ " + (h(full["basis"]))
    else:
        src_line = "⚡ " + (h(full["basis"]))

    if full["guard_enabled"] and not uz:
        src_line += f"\nПауза с {gcloud.guard_cutoff():%d.%m.%Y} или при остатке ≤ $5. Остаток расчётный."
        if full.get("guard_reason"):
            src_line += "\n🛡️ " + h(full["guard_reason"])
    bonus_card = ui.card(
        f"<b>🎁 {'Bonus kreditlar' if uz else 'Бонусные кредиты'} ({_fmt_usd(bonus['total_usd'], 0)})</b>",
        [
            f"{_bar(bonus['used_pct'])} {bonus['used_pct']:.1f}%",
            (
                f"Qoldi: <b>{_fmt_usd(bonus['left_usd'])}</b> · Sarflandi: {_fmt_usd(bonus['used_usd'])}"
                if uz
                else f"Остаток: <b>{_fmt_usd(bonus['left_usd'])}</b> · Потрачено: {_fmt_usd(bonus['used_usd'])}"
            ),
            exp_line,
        ],
    )
    deposit_card = ui.card(
        f"<b>💵 {'To`ldirilgan depozit' if uz else 'Пополнение / депозит'} ({_fmt_usd(dep['total_usd'], 0)})</b>",
        [
            f"{_bar(dep['used_pct'])} {dep['used_pct']:.1f}%",
            (
                f"Qoldi: <b>{_fmt_usd(dep['left_usd'])}</b> · Sarflandi: {_fmt_usd(dep['used_usd'])}"
                if uz
                else f"Остаток: <b>{_fmt_usd(dep['left_usd'])}</b> · Потрачено: {_fmt_usd(dep['used_usd'])}"
            ),
            f"{'$30 holati' if uz else 'Статус $30'}: {paid_line}",
        ],
    )
    spend_lines = [
        (
            f"Bugun: <b>{_fmt_usd(spend['today_usd'])}</b> · 7 kun: <b>{_fmt_usd(spend['week_usd'])}</b> · 30 kun: <b>{_fmt_usd(spend['month_usd'])}</b>"
            if uz
            else f"Сегодня: <b>{_fmt_usd(spend['today_usd'])}</b> · 7 дн: <b>{_fmt_usd(spend['week_usd'])}</b> · 30 дн: <b>{_fmt_usd(spend['month_usd'])}</b>"
        ),
        (
            f"Tezlik: ~{_fmt_usd(spend['daily_burn_usd'])}/kun · Bot Vertex jami: {_fmt_usd(spend['bot_vertex_total_usd'])}"
            if uz
            else f"Темп: ~{_fmt_usd(spend['daily_burn_usd'])}/день · Vertex бота всего: {_fmt_usd(spend['bot_vertex_total_usd'])}"
        ),
        (
            f"🛡️ $30 himoyasi: <b>{'YOQILGAN' if full['guard_enabled'] else 'O`CHIQ'}</b> · 🔔 Alertlar: <b>{'YOQILGAN' if full['alerts_enabled'] else 'O`CHIQ'}</b>"
            if uz
            else f"🛡️ Защита $30: <b>{'ВКЛ' if full['guard_enabled'] else 'ВЫКЛ'}</b> · 🔔 Алерты: <b>{'ВКЛ' if full['alerts_enabled'] else 'ВЫКЛ'}</b>"
        ),
        src_line,
    ]
    if full.get("bq_error"):
        spend_lines.append(f"⚠️ <i>BigQuery: {h(str(full['bq_error'])[:140])}</i>")

    text = ui.join(
        ui.title("☁️", "Google Cloud Balans" if uz else "Google Cloud Баланс", badge),
        bonus_card,
        deposit_card,
        ui.card(f"<b>📈 {'Sarf va himoya' if uz else 'Расход и защита'}</b>", spend_lines),
    )
    if notice:
        text += f"\n\n{notice}"
    return text


def render_cloud_rich(full: dict[str, Any], lang: str = "ru", *, notice: str | None = None) -> str:
    """Экран /cloud в стиле Telegram Rich Article (без фото, крупные акценты для $300 и $30)."""
    uz = lang == "uz"
    bonus = full["bonus"]
    dep = full["deposit"]
    spend = full["spend"]

    if full["guard_triggered"]:
        badge = "🛡️ AI pauzada ($30 himoyasi)" if uz else "🛡️ AI на паузе (защита $30)"
    elif dep["started"]:
        badge = "🔴 $30 depozitdan yechilmoqda!" if uz else "🔴 Идёт списание с $30!"
    elif bonus["expired"]:
        badge = "🔴 3 oylik bonus muddati tugagan" if uz else "🔴 Срок 3-месячного бонуса истёк"
    elif bonus["used_pct"] >= 85 or bonus["days_left"] <= 7:
        badge = "🟡 Bonus tugash arafasida" if uz else "🟡 Бонус на исходе"
    else:
        badge = "🟢 Bonus kreditlarda ishlamoqda" if uz else "🟢 Работает на бонусных кредитах"

    exp_str = _fmt_iso_date(bonus["expires_at"])
    dleft = int(bonus["days_left"])
    if bonus["expired"]:
        exp_line = f"Muddat: <b>{exp_str}</b> (tugaganiga {abs(dleft)} kun)" if uz else f"Срок: <b>{exp_str}</b> (истёк {abs(dleft)} дн. назад)"
    else:
        exp_line = f"Muddat: <b>{exp_str}</b> gacha (<b>{dleft} kun</b> qoldi)" if uz else f"Срок: до <b>{exp_str}</b> (осталось <b>{dleft} дн.</b>)"

    if dep["started"]:
        paid_line = "🚨 <b>HA, yechilish boshlangan!</b>" if uz else "🚨 <b>ДА, списание началось!</b>"
    else:
        est = _fmt_iso_date(dep.get("estimated_start_date"))
        paid_line = f"✅ Hali ishlatilmayapti · prognoz: <b>~{est}</b>" if uz else f"✅ Ещё не тратятся · прогноз старта: <b>~{est}</b>"

    if full["source"] == "bigquery_hybrid":
        sync_ts = str(full.get("last_export_at") or "")[:16].replace("T", " ")
        src_line = ("📊 BigQuery (to'liq GCP) + Live" if uz else "📊 BigQuery (весь GCP) + Live") + (f" · {sync_ts} UTC" if sync_ts else "")
    else:
        src_line = "⚡ " + h(full["basis"])

    if full["guard_enabled"] and not uz:
        src_line += f"<br>Пауза с {gcloud.guard_cutoff():%d.%m.%Y} или при остатке ≤ $5. Остаток расчётный."
        if full.get("guard_reason"):
            src_line += "<br>🛡️ " + h(full["guard_reason"])
    blocks = [
        f"<h1>☁️ {'Google Cloud Balans' if uz else 'Google Cloud Баланс'}</h1>",
        f"<p><i>{badge}</i></p>",
        f"<h3>🎁 {'Bonus kreditlar' if uz else 'Бонусные кредиты'}</h3>",
        f"<h2><mark><b>{_fmt_usd(bonus['left_usd'])}</b> / {_fmt_usd(bonus['total_usd'], 0)}</mark></h2>",
        "<blockquote>" + "<br>".join([
            f"{_bar(bonus['used_pct'])} <b>{bonus['used_pct']:.1f}%</b> · {'Sarflandi' if uz else 'Потрачено'}: <b>{_fmt_usd(bonus['used_usd'])}</b>",
            exp_line,
        ]) + "</blockquote>",
        f"<h3>💵 {'To`ldirilgan depozit' if uz else 'Пополнение / депозит'}</h3>",
        f"<h2><b>{_fmt_usd(dep['left_usd'])}</b> / {_fmt_usd(dep['total_usd'], 0)}</h2>",
        "<blockquote>" + "<br>".join([
            f"{_bar(dep['used_pct'])} <b>{dep['used_pct']:.1f}%</b> · {'Sarflandi' if uz else 'Потрачено'}: <b>{_fmt_usd(dep['used_usd'])}</b>",
            paid_line,
        ]) + "</blockquote>",
        f"<h3>📈 {'Sarf va himoya' if uz else 'Расход и защита'}</h3>",
        "<blockquote>" + "<br>".join([
            (f"Bugun: <b>{_fmt_usd(spend['today_usd'])}</b> · 7 kun: <b>{_fmt_usd(spend['week_usd'])}</b> · 30 kun: <b>{_fmt_usd(spend['month_usd'])}</b>"
             if uz else
             f"Сегодня: <b>{_fmt_usd(spend['today_usd'])}</b> · 7 дн: <b>{_fmt_usd(spend['week_usd'])}</b> · 30 дн: <b>{_fmt_usd(spend['month_usd'])}</b>"),
            (f"Tezlik: ~<b>{_fmt_usd(spend['daily_burn_usd'])}/kun</b> · Vertex: {_fmt_usd(spend['bot_vertex_total_usd'])}"
             if uz else
             f"Темп: ~<b>{_fmt_usd(spend['daily_burn_usd'])}/день</b> · Vertex бота: {_fmt_usd(spend['bot_vertex_total_usd'])}"),
            (f"🛡️ $30 himoyasi: <b>{'YOQILGAN' if full['guard_enabled'] else 'O`CHIQ'}</b> · 🔔 Alertlar: <b>{'YOQILGAN' if full['alerts_enabled'] else 'O`CHIQ'}</b>"
             if uz else
             f"🛡️ Защита $30: <b>{'ВКЛ' if full['guard_enabled'] else 'ВЫКЛ'}</b> · 🔔 Алерты: <b>{'ВКЛ' if full['alerts_enabled'] else 'ВЫКЛ'}</b>"),
            src_line,
        ]) + "</blockquote>",
    ]
    if notice:
        blocks.append("<hr/>")
        blocks.append(f"<blockquote>{str(notice).replace(chr(10), '<br>')}</blockquote>")
    res = "\n".join(blocks)
    return pe.premiumize(res) or res


def render_cloud_details_text(full: dict[str, Any], lang: str = "ru") -> str:
    uz = lang == "uz"
    blocks: list[str] = [ui.title("📊", "Google Cloud — Tafsilotlar" if uz else "Google Cloud — Детали и BigQuery")]

    # Сервисы GCP из BigQuery
    svcs = full.get("services") or []
    if svcs:
        svc_lines = [f"• {h(str(s.get('service') or '—'))}: <b>{_fmt_usd(float(s.get('usd') or 0))}</b>" for s in svcs[:8]]
        blocks.append(ui.card(f"<b>☁️ {'GCP xizmatlari (BigQuery)' if uz else 'Сервисы GCP (BigQuery)'}</b>", svc_lines))

    # Расход бота по видам работы (из billing.period_report)
    rep = billing.period_report("30d")
    kinds = rep.get("by_kind") or {}
    if kinds:
        k_lines = [f"• <code>{h(str(k))}</code>: <b>{_fmt_usd(float(v))}</b>" for k, v in list(kinds.items())[:8]]
        blocks.append(ui.card(f"<b>🤖 {'Bot xarajatlari (30 kun)' if uz else 'Расход бота за 30 дней'}</b>", k_lines))

    # Статус BigQuery
    if full.get("bq_configured") and not full.get("bq_error"):
        bq_lines = [
            f"✅ <b>{'BigQuery Billing Export ulangan' if uz else 'BigQuery Billing Export подключён'}</b>",
            f"Таблица: <code>{h(gcp_billing.table())}</code>",
            f"{'Eksport boshlanishi' if uz else 'Экспорт с'}: <b>{_fmt_iso_date(full.get('export_since'))}</b>",
        ]
    else:
        bq_lines = (
            [
                "🔌 <b>BigQuery Billing Export ulanmagan</b>",
                "1) GCP Console → Billing → Billing export → Standard usage cost → BigQuery datasetni yoqing.",
                "2) IAM → Service Account → <code>BigQuery Data Viewer</code> + <code>BigQuery Job User</code> → JSON kalit.",
                "3) Server <code>.env</code> ga <code>GCP_BILLING_TABLE</code> va <code>GCP_SA_FILE=/app/data/gcp_sa.json</code> qo'shing.",
            ]
            if uz
            else [
                "🔌 <b>BigQuery Billing Export пока не подключён</b>",
                "1) GCP Console → Billing → Billing export → Standard usage cost → включи экспорт в BigQuery.",
                "2) IAM → Service Account с ролями <code>BigQuery Data Viewer</code> + <code>BigQuery Job User</code> → скачай JSON.",
                "3) Добавь в серверный <code>.env</code>: <code>GCP_BILLING_TABLE</code> и <code>GCP_SA_FILE=/app/data/gcp_sa.json</code> (или <code>GCP_SA_JSON</code>).",
            ]
        )
    blocks.append(ui.card(f"<b>🔌 {'BigQuery ulanishi' if uz else 'Подключение BigQuery'}</b>", bq_lines))
    return ui.join(*blocks)


async def _load_full_status(*, force_bq: bool = False) -> dict[str, Any]:
    bq_data: dict[str, Any] | None = None
    bq_err: str | None = None
    if gcp_billing.configured():
        try:
            bq_data = await asyncio.wait_for(gcp_billing.fetch(force=force_bq), timeout=15)
        except Exception as exc:
            bq_err = f"{type(exc).__name__}: {str(exc)[:120]}"
    if isinstance(bq_data, dict) and bq_data.get("error"):
        bq_err = str(bq_data["error"])
    return billing.gcp_full_status(bq_data=bq_data, bq_error=bq_err)


async def _show(target: Message | CallbackQuery, rich_html: str, kb: InlineKeyboardMarkup, *, fallback_text: str = "") -> None:
    if isinstance(target, CallbackQuery):
        await safe_edit_rich(target, rich_html, kb, fallback_text=fallback_text or rich_html)
        return
    from .. import screen as screen_mod

    await screen_mod.show_rich_screen(target.bot, target.chat.id, rich_html, kb, fallback_text=fallback_text or rich_html)


async def render_cloud_panel(
    target: Message | CallbackQuery,
    profile: Profile,
    *,
    force_bq: bool = False,
    notice: str | None = None,
) -> None:
    full = await _load_full_status(force_bq=force_bq)
    classic = render_cloud_text(full, profile.lang, notice=notice)
    rich_html = render_cloud_rich(full, profile.lang, notice=notice)
    kb = cloud_panel_keyboard(
        profile.lang,
        guard_enabled=bool(full["guard_enabled"]),
        alerts_enabled=bool(full["alerts_enabled"]),
    )
    await _show(target, rich_html, kb, fallback_text=classic)


@router.message(Command("cloud"))
async def cmd_cloud(message: Message, state: FSMContext) -> None:
    if message.from_user is None or not access.is_owner(message.from_user.id):
        return
    await state.clear()
    await safe_delete(message)
    profile = await get_profile(message.from_user)
    await render_cloud_panel(message, profile, force_bq=False)


@router.callback_query(F.data == "cloud:open")
async def cb_cloud_open(callback: CallbackQuery, state: FSMContext) -> None:
    if not access.is_owner(callback.from_user.id):
        await answer_now(callback, "⛔ Только для владельца", show_alert=True)
        return
    await answer_now(callback)
    await state.clear()
    await render_cloud_panel(callback, await get_profile(callback.from_user), force_bq=False)


@router.callback_query(F.data == "cloud:refresh")
async def cb_cloud_refresh(callback: CallbackQuery, state: FSMContext) -> None:
    if not access.is_owner(callback.from_user.id):
        await answer_now(callback, "⛔ Только для владельца", show_alert=True)
        return
    profile = await get_profile(callback.from_user)
    await answer_now(callback, profile.tr("Проверяю Google Cloud…", "Google Cloud tekshirilmoqda…"))
    await state.clear()
    await render_cloud_panel(callback, profile, force_bq=True)


@router.callback_query(F.data == "cloud:details")
async def cb_cloud_details(callback: CallbackQuery, state: FSMContext) -> None:
    if not access.is_owner(callback.from_user.id):
        await answer_now(callback, "⛔ Только для владельца", show_alert=True)
        return
    await answer_now(callback)
    await state.clear()
    profile = await get_profile(callback.from_user)
    full = await _load_full_status(force_bq=False)
    classic = render_cloud_details_text(full, profile.lang)
    await safe_edit_rich(callback, rich_post.ui_html_to_rich(classic), cloud_details_keyboard(profile.lang), fallback_text=classic)


@router.callback_query(F.data == "cloud:guard")
async def cb_cloud_guard(callback: CallbackQuery, state: FSMContext) -> None:
    if not access.is_owner(callback.from_user.id):
        await answer_now(callback, "⛔ Только для владельца", show_alert=True)
        return
    profile = await get_profile(callback.from_user)
    new_val = gcloud.set_deposit_guard(not gcloud.deposit_guard_enabled())
    await answer_now(
        callback,
        profile.tr("🛡️ Защита $30 ВКЛЮЧЕНА", "🛡️ $30 himoyasi YOQILDI")
        if new_val
        else profile.tr("Защита $30 выключена", "$30 himoyasi o'chirildi"),
    )
    await state.clear()
    await render_cloud_panel(callback, profile, force_bq=False)


@router.callback_query(F.data == "cloud:alerts")
async def cb_cloud_alerts(callback: CallbackQuery, state: FSMContext) -> None:
    if not access.is_owner(callback.from_user.id):
        await answer_now(callback, "⛔ Только для владельца", show_alert=True)
        return
    profile = await get_profile(callback.from_user)
    new_val = gcloud.set_billing_alerts(not gcloud.billing_alerts_enabled())
    await answer_now(
        callback,
        profile.tr("🔔 Алерты включены", "🔔 Alertlar yoqildi")
        if new_val
        else profile.tr("🔕 Алерты выключены", "🔕 Alertlar o'chirildi"),
    )
    await state.clear()
    await render_cloud_panel(callback, profile, force_bq=False)


@router.callback_query(F.data == "cloud:set_expiry")
async def cb_cloud_set_expiry(callback: CallbackQuery, state: FSMContext) -> None:
    if not access.is_owner(callback.from_user.id):
        await answer_now(callback, "⛔ Только для владельца", show_alert=True)
        return
    profile = await get_profile(callback.from_user)
    await answer_now(callback)
    await state.set_state(BotStates.waiting_cloud_expiry)
    prompt = profile.tr(
        "📅 <b>Срок 3-месячного бонуса Google Cloud ($300)</b>\n\n"
        "Отправь одним сообщением в любом формате:\n"
        "• Дата окончания: <code>28.12.2026</code>\n"
        "• Дата старта (+90 дней): <code>старт 29.09.2026</code>\n"
        "• Период: <code>29.09.2026;28.12.2026</code>\n"
        "• Осталось дней: <code>65</code>",
        "📅 <b>Google Cloud 3 oylik bonus muddati ($300)</b>\n\n"
        "Quyidagi formatlardan birida yuboring:\n"
        "• Tugash sanasi: <code>28.12.2026</code>\n"
        "• Boshlanish sanasi (+90 kun): <code>boshlash 29.09.2026</code>\n"
        "• Davr: <code>29.09.2026;28.12.2026</code>\n"
        "• Qolgan kunlar: <code>65</code>",
    )
    await safe_edit(callback, prompt, InlineKeyboardMarkup(inline_keyboard=[[_btn(profile.tr("⬅️ Назад", "⬅️ Ortga"), "cloud:open")]]))


@router.message(BotStates.waiting_cloud_expiry, F.text)
async def msg_cloud_expiry(message: Message, state: FSMContext) -> None:
    if message.from_user is None or not access.is_owner(message.from_user.id):
        await state.clear()
        return
    await safe_delete(message)
    profile = await get_profile(message.from_user)
    try:
        start_d, expires_d = parse_promo_date_input(message.text or "")
    except ValueError as exc:
        from .. import screen as screen_mod

        await screen_mod.send_ephemeral(message.bot, message.chat.id, f"⚠️ {h(str(exc))}")
        return
    gcloud.set_trial_dates(expires_at=expires_d, start_date=start_d)
    await state.clear()
    await render_cloud_panel(
        message,
        profile,
        notice=profile.tr(f"✅ Срок бонуса обновлён: до <b>{expires_d:%d.%m.%Y}</b>", f"✅ Bonus muddati yangilandi: <b>{expires_d:%d.%m.%Y}</b> gacha"),
    )


@router.callback_query(F.data == "cloud:calibrate")
async def cb_cloud_calibrate(callback: CallbackQuery, state: FSMContext) -> None:
    if not access.is_owner(callback.from_user.id):
        await answer_now(callback, "⛔ Только для владельца", show_alert=True)
        return
    profile = await get_profile(callback.from_user)
    await answer_now(callback)
    await state.set_state(BotStates.waiting_cloud_calibration)
    prompt = profile.tr(
        "🎚️ <b>Сверка балансов с Google Cloud Console</b>\n\n"
        "Открой GCP Console → Billing → Overview / Credits и отправь остатки в USD:\n"
        "• Оба баланса (бонус;депозит): <code>284.50;30</code>\n"
        "• Только остаток бонуса: <code>284.50</code>",
        "🎚️ <b>Google Cloud Console bilan balansni tekshirish</b>\n\n"
        "GCP Console → Billing → Overview / Credits dan qoldiqlarni USD da yuboring:\n"
        "• Ikkala balans (bonus;depozit): <code>284.50;30</code>\n"
        "• Faqat bonus qoldig'i: <code>284.50</code>",
    )
    await safe_edit(callback, prompt, InlineKeyboardMarkup(inline_keyboard=[[_btn(profile.tr("⬅️ Назад", "⬅️ Ortga"), "cloud:open")]]))


@router.message(BotStates.waiting_cloud_calibration, F.text)
async def msg_cloud_calibration(message: Message, state: FSMContext) -> None:
    if message.from_user is None or not access.is_owner(message.from_user.id):
        await state.clear()
        return
    await safe_delete(message)
    profile = await get_profile(message.from_user)
    try:
        bonus_left, deposit_left = parse_calibration_input(message.text or "")
    except ValueError as exc:
        from .. import screen as screen_mod

        await screen_mod.send_ephemeral(message.bot, message.chat.id, f"⚠️ {h(str(exc))}")
        return
    billing.set_gcp(credit_left_usd=bonus_left, deposit_left_usd=deposit_left)
    await state.clear()
    await render_cloud_panel(
        message,
        profile,
        notice=profile.tr("✅ Остатки Google Cloud обновлены.", "✅ Google Cloud qoldiqlari yangilandi."),
    )


__all__ = [
    "router",
    "parse_promo_date_input",
    "parse_calibration_input",
    "render_cloud_text",
    "render_cloud_details_text",
    "render_cloud_panel",
]
