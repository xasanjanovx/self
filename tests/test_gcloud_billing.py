"""Мониторинг Google Cloud: оба баланса ($300 бонус на 3 мес + $30 депозит), срок,
точное определение старта списания $30 (BigQuery Billing Export + live Vertex),
дедуплицированные алерты, тумблер «Защита $30» и экран /cloud."""
from __future__ import annotations

import asyncio
import base64
import json
from datetime import date
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa as crypto_rsa

from bot import agent_tools as tools
from bot import billing, gcloud, gcp_billing
from bot.ai import AIService
from bot.handlers.cloud import (
    parse_calibration_input,
    parse_promo_date_input,
    render_cloud_details_text,
    render_cloud_text,
)
from bot.profile import Profile


def _run(coro):
    return asyncio.run(coro)


def _profile() -> Profile:
    return Profile(telegram_id=1, lang="ru", tz_name="Asia/Tashkent", currency="UZS", first_name="Тест", username="t")


@pytest.fixture()
def fresh(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setattr(billing, "_state", None)
    monkeypatch.setattr(billing, "_last_check", 0.0)
    gcloud.reset_cache()
    for name in (
        "GCP_BILLING_TABLE",
        "GCP_BILLING_BQ_TABLE",
        "GCP_SA_FILE",
        "GCP_SA_JSON",
        "GCP_BILLING_SA_JSON",
        "GCP_OTHER_USD",
        "GCP_BONUS_START_DATE",
        "GCP_BONUS_EXPIRES_AT",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(gcp_billing, "_cache", {"at": 0.0, "data": None})
    monkeypatch.setattr(billing, "_notify", lambda text: None)


def _spend(day: str, vertex: float) -> None:
    st = billing._load()
    st["days"][day] = {"usd": vertex, "vertex_usd": vertex, "calls": 1, "kinds": {}}


# ------------------------------------------------------------------ два баланса: $300 бонус + $30 депозит
def test_dual_balance_keeps_30_deposit_separate_from_300_bonus(fresh):
    _spend("2026-09-29", 0.88)
    _spend("2026-09-30", 0.30)
    c = billing.gcp_credit()
    assert c["credit_total_usd"] == 300.0
    assert c["credit_left_usd"] == round(300.0 - 1.18, 2)
    assert c["deposit_total_usd"] == 30.0
    assert c["deposit_left_usd"] == 30.0
    assert c["deposit_started"] is False
    assert c["api_spent_usd"] == 1.18


def test_he_names_balances_and_same_day_api_is_subtracted(fresh):
    _spend("2026-12-02", 1.00)
    out = billing.set_gcp(credit_left_usd=268.0, deposit_left_usd=30.0)
    assert out["credit_left_usd"] == 268.0
    assert out["deposit_left_usd"] == 30.0
    # Новая трата в тот же день после сверки вычитается точно!
    _spend("2026-12-02", 3.00)
    after = billing.gcp_credit()
    assert after["credit_left_usd"] == 266.0
    assert after["deposit_left_usd"] == 30.0
    assert billing.set_gcp(other_usd=15)["other_cloud_usd"] == 15.0


def test_snapshot_overflow_triggers_paid_deposit_and_guard(fresh):
    gcloud.set_trial_dates(expires_at=date(2027, 2, 1))
    gcloud.set_deposit_guard(True)
    _spend("2026-12-02", 1.0)
    billing.set_gcp(credit_left_usd=0.50, deposit_left_usd=30.0)
    # ещё $1.20 через Vertex: $0.50 закрывают бонус, $0.70 уходят в депозит $30
    _spend("2026-12-02", 2.20)
    full = billing.gcp_full_status(today=date(2026, 12, 2))
    assert full["bonus"]["left_usd"] == 0.0
    assert full["deposit"]["started"] is True
    assert full["deposit"]["used_usd"] == pytest.approx(0.70)
    assert full["deposit"]["left_usd"] == pytest.approx(29.30)
    assert full["guard_triggered"] is True
    assert gcloud.guard_block_reason() is not None


def test_named_balance_subtracts_only_new_spending_on_the_same_day(fresh, monkeypatch):
    monkeypatch.setattr(billing, "_today", lambda: "2026-10-20")
    _spend("2026-10-20", 2)
    billing.set_gcp(credit_left_usd=250)
    assert billing.gcp_credit()["credit_left_usd"] == 250
    _spend("2026-10-20", 3.25)
    assert billing.gcp_credit()["credit_left_usd"] == 248.75
    _spend("2026-10-21", 1)
    assert billing.gcp_credit()["credit_left_usd"] == 247.75


def test_expired_bonus_triggers_guard_and_blocks_vertex_ai(fresh, monkeypatch):
    monkeypatch.setenv("VERTEX_API_KEY", "AQ.test-vertex-key")
    gcloud.set_trial_dates(expires_at=date(2026, 11, 1))
    gcloud.set_deposit_guard(True)

    settings = SimpleNamespace(
        gemini_api_key="",
        gemini_model="gemini-2.5-flash",
        gemini_vision_model="gemini-2.5-flash",
        gemini_transcribe_model="gemini-2.5-flash",
        agent_model="gemini-2.5-flash",
        agent_thinking_budget=0,
    )
    svc = AIService(settings)
    called = []

    async def fail_if_called(*args, **kwargs):
        called.append(True)
        raise AssertionError("HTTP must not be called when $30 guard is triggered")

    monkeypatch.setattr(svc._client, "post", fail_if_called)
    try:
        with pytest.raises(gcloud.CloudBudgetGuardError):
            _run(svc._post_vertex("gemini-2.5-flash", {"contents": []}))
        assert called == []
    finally:
        _run(svc.close())


def test_tool_answers_report_both_balances_and_update_via_set_gcloud_info(fresh):
    _spend("2026-12-01", 0.30)
    ctx = tools.ToolContext(profile=_profile(), text="")
    out = _run(tools.run("ai_status", {}, ctx))
    cred = out["google_ai"]["credit"]
    assert cred["credit_total_usd"] == 300.0
    assert cred["deposit_total_usd"] == 30.0
    assert cred["deposit_started"] is False
    assert "ОБА баланса" in out["answer_rules"]
    assert cred["google_cloud_billing"].startswith("не подключён")

    g = _run(tools.run("gcloud_billing", {}, ctx))
    assert g["credit"]["credit_left_usd"] == cred["credit_left_usd"]
    assert g["credit"]["deposit_left_usd"] == 30.0

    said = _run(
        tools.run(
            "set_gcloud_info",
            {"credit_left_usd": 250, "deposit_left_usd": 29.5, "expires_at": "2027-01-15", "guard_enabled": True},
            ctx,
        )
    )
    assert said["ok"]
    assert said["credit"]["credit_left_usd"] == 250.0
    assert said["credit"]["deposit_left_usd"] == 29.5
    assert said["credit"]["deposit_started"] is True
    assert said["credit"]["expires_at"] == "2027-01-15"
    assert said["credit"]["guard_enabled"] is True
    assert "error" in _run(tools.run("set_gcloud_info", {}, ctx))


def test_about_text_mentions_both_300_bonus_and_30_deposit():
    from bot.about import ABOUT_SELF

    assert "gcloud_billing" in ABOUT_SELF and "$300" in ABOUT_SELF and "$30" in ABOUT_SELF


# ------------------------------------------------------------------ BigQuery Billing Export & детектор $30
ROWS = [
    {"service": "Vertex AI", "sku": "Gemini 2.5 Flash", "day": "2026-10-01", "currency": "USD", "cost": 2.0, "promo": -2.0, "other_credits": 0.0, "last_export_at": "2026-10-02T11:00:00Z"},
    {"service": "Vertex AI", "sku": "Gemini 2.5 Flash", "day": "2026-10-02", "currency": "USD", "cost": 0.5, "promo": -0.5, "other_credits": 0.0, "last_export_at": "2026-10-02T11:00:00Z"},
    {"service": "Cloud Run", "sku": "CPU", "day": "2026-10-02", "currency": "USD", "cost": 30.0, "promo": -30.0, "other_credits": 0.0, "last_export_at": "2026-10-02T11:00:00Z"},
    {"service": "Generative Language API", "sku": "Non-Promo Token", "day": "2026-10-02", "currency": "USD", "cost": 1.0, "promo": 0.0, "other_credits": 0.0, "first_paid_at": "2026-10-02T07:45:00Z", "last_export_at": "2026-10-02T11:00:00Z"},
]


def test_summary_splits_api_counts_credit_and_detects_first_paid_charge():
    s = gcp_billing.summarize(ROWS, date(2026, 10, 2), credit_total_usd=300.0, deposit_total_usd=30.0)
    assert s["today"] == {"api_usd": 1.5, "other_usd": 30.0}
    assert s["yesterday"] == {"api_usd": 2.0, "other_usd": 0.0}
    assert s["total"] == {"api_usd": 3.5, "other_usd": 30.0}
    assert s["credit"] == {"total_usd": 300.0, "used_usd": 32.5, "left_usd": 267.5}
    assert s["net_cost_usd"] == 1.0                     # начислено после кредитов; не выписка банковской карты
    assert s["official_credit_left_usd"] is None and s["credit_is_estimate"]
    assert s["monthly_spend"]["vertex_gross_usd"] == 2.5
    assert s["deposit"]["total_usd"] == 30.0
    assert s["deposit"]["used_usd"] == 1.0
    assert s["deposit"]["left_usd"] == 29.0
    assert s["deposit"]["started"] is True
    assert s["deposit"]["first_charge"]["service"] == "Generative Language API"
    assert s["deposit"]["first_charge"]["at"] == "2026-10-02T07:45:00Z"
    assert s["export_since"] == "2026-10-01"
    assert s["services"][0] == {"service": "Cloud Run", "usd": 30.0}


def test_bigquery_rows_are_parsed():
    result = {
        "schema": {"fields": [{"name": n} for n in ("service", "sku", "day", "currency", "cost", "promo", "other_credits", "first_paid_at", "last_export_at")]},
        "rows": [
            {"f": [{"v": "Vertex AI"}, {"v": "Flash"}, {"v": "2026-10-02"}, {"v": "USD"}, {"v": "1.25"}, {"v": "-1.25"}, {"v": "0"}, {"v": None}, {"v": "2026-10-02T12:00:00Z"}]},
        ],
    }
    parsed = gcp_billing._rows(result)
    assert parsed == [{
        "service": "Vertex AI",
        "sku": "Flash",
        "day": "2026-10-02",
        "currency": "USD",
        "cost": 1.25,
        "promo": -1.25,
        "other_credits": 0.0,
        "last_export_at": "2026-10-02T12:00:00Z",
    }]


def test_bad_billing_rows_do_not_silently_reduce_totals():
    result = {"schema": {"fields": [{"name": n} for n in ("day", "cost")]},
              "rows": [{"f": [{"v": "2026-10-02"}, {"v": "1.25"}]}, {"f": [{"v": None}, {"v": "bad"}]}]}
    with pytest.raises(ValueError, match="суммы не показаны"):
        gcp_billing._rows(result)


def test_table_is_validated_and_query_is_built_from_it(monkeypatch):
    monkeypatch.setenv("GCP_BILLING_TABLE", "my-proj.billing_export.gcp_billing_export_v1_0123")
    assert gcp_billing.table() == "my-proj.billing_export.gcp_billing_export_v1_0123"
    q = gcp_billing.sql(gcp_billing.table(), date(2026, 6, 1))
    assert "`my-proj.billing_export.gcp_billing_export_v1_0123`" in q
    assert "TIMESTAMP('2026-06-01')" in q
    assert "UNNEST(credits)" in q
    assert "first_paid_at" in q
    monkeypatch.setenv("GCP_BILLING_TABLE", "a.b.c`; DROP TABLE x; --")
    assert gcp_billing.table() == ""
    monkeypatch.setenv("GCP_BILLING_TABLE", "just_a_name")
    assert gcp_billing.table() == ""


def test_service_account_key_pkcs8_signs_a_verifiable_jwt():
    priv = crypto_rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = priv.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("ascii")
    key = {"client_email": "jes@proj.iam.gserviceaccount.com", "private_key": pem}
    jwt = gcp_billing.signed_jwt(key, now=1_800_000_000)
    header, claims, sig = jwt.split(".")
    pad = lambda s: s + "=" * (-len(s) % 4)  # noqa: E731
    assert base64.urlsafe_b64decode(pad(header)) == b'{"alg": "RS256", "typ": "JWT"}'
    assert b"jes@proj.iam.gserviceaccount.com" in base64.urlsafe_b64decode(pad(claims))
    assert b"bigquery.readonly" in base64.urlsafe_b64decode(pad(claims))
    # Verify signature with cryptography public key
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding

    priv.public_key().verify(
        base64.urlsafe_b64decode(pad(sig)),
        f"{header}.{claims}".encode("ascii"),
        padding.PKCS1v15(),
        hashes.SHA256(),
    )


def test_fetch_is_none_until_configured_and_accepts_base64_sa(fresh, monkeypatch):
    assert not gcp_billing.configured() and _run(gcp_billing.fetch()) is None
    monkeypatch.setenv("GCP_BILLING_TABLE", "p.d.t")
    monkeypatch.setenv("GCP_SA_JSON", "{}")
    assert not gcp_billing.configured()
    b64 = base64.b64encode(json.dumps({"client_email": "a@b.iam.gserviceaccount.com", "private_key": "k"}).encode()).decode()
    monkeypatch.setenv("GCP_SA_JSON", b64)
    assert gcp_billing.configured()


# ------------------------------------------------------------------ алерты, парсеры и рендер /cloud
def test_alerts_deduplicate_paid_started_and_progress_expiry(fresh):
    gcloud.set_trial_dates(expires_at=date(2026, 12, 7))
    billing.set_gcp(credit_left_usd=20.0, deposit_left_usd=28.0)
    full = billing.gcp_full_status(today=date(2026, 12, 2))
    alerts1, st1 = billing.evaluate_gcp_alerts(full, {})
    keys = {a["key"] for a in alerts1}
    assert "paid_started" in keys
    assert "bonus_pct_90" in keys and "bonus_pct_50" not in keys
    assert "expiry_7d_2026-12-07" in keys and "expiry_30d_2026-12-07" not in keys

    # Повторный тик — без дублей
    alerts2, st2 = billing.evaluate_gcp_alerts(full, st1)
    assert alerts2 == []

    # Через 3 дня (осталось 2 дня) — срабатывает порог 3d
    full_later = billing.gcp_full_status(today=date(2026, 12, 5))
    alerts3, _ = billing.evaluate_gcp_alerts(full_later, st2)
    assert [a["key"] for a in alerts3] == ["expiry_3d_2026-12-07"]


def test_cloud_parsers_and_html_rendering(fresh):
    ref = date(2026, 12, 2)
    assert parse_promo_date_input("28.12.2026", today=ref) == (None, date(2026, 12, 28))
    assert parse_promo_date_input("старт 01.10.2026", today=ref) == (date(2026, 10, 1), date(2026, 12, 30))
    assert parse_promo_date_input("60", today=ref) == (None, date(2027, 1, 31))
    assert parse_calibration_input("284.50;30") == (284.5, 30.0)
    assert parse_calibration_input("$284,50") == (284.5, None)

    bq = gcp_billing.summarize(ROWS, date(2026, 10, 2), credit_total_usd=300.0, deposit_total_usd=30.0)
    full = billing.gcp_full_status(bq_data=bq, bq_configured=True, today=date(2026, 10, 2))
    ru = render_cloud_text(full, "ru")
    uz = render_cloud_text(full, "uz")
    det = render_cloud_details_text(full, "ru")
    assert "$300" in ru and "$30" in ru and "списание началось" in ru
    assert "$300" in uz and "$30" in uz and "yechilish boshlangan" in uz
    assert "Cloud Run" in det


def test_invoice_rounding_error_does_not_false_trigger_deposit_started():
    rows = [
        {"service": "Invoice", "sku": "Rounding Error", "day": "2026-10-01", "currency": "USD", "cost": 0.000108, "promo": 0.0, "other_credits": 0.0},
        {"service": "Vertex AI", "sku": "Gemini Flash", "day": "2026-11-01", "currency": "USD", "cost": 0.7397, "promo": -0.7161, "other_credits": -0.0236},
    ]
    s = gcp_billing.summarize(rows, date(2026, 12, 2), credit_total_usd=300.0, deposit_total_usd=30.0)
    assert s["deposit"]["started"] is False
    assert s["deposit"]["used_usd"] == 0.0
    assert s["deposit"]["left_usd"] == 30.0
    assert s["deposit"]["first_charge"] is None
    assert s["net_cost_usd"] == 0.0


def test_partial_bigquery_history_preserves_console_calibration_and_tracks_new_days(fresh, monkeypatch):
    monkeypatch.setattr(billing, "_today", lambda: "2026-12-02")
    gcloud.set_trial_dates(start_date=date(2026, 9, 29), expires_at=date(2026, 12, 29))
    _spend("2026-12-02", 1.00)
    billing.set_gcp(credit_left_usd=244.42, deposit_left_usd=30.0)

    # День сверки: BigQuery хранит только старый экспорт ($0.72) + Invoice Rounding Error
    bq_partial = gcp_billing.summarize(
        [
            {"service": "Invoice", "sku": "Rounding Error", "day": "2026-10-01", "currency": "USD", "cost": 0.000108, "promo": 0.0, "other_credits": 0.0},
            {"service": "Vertex AI", "sku": "Gemini", "day": "2026-11-01", "currency": "USD", "cost": 0.74, "promo": -0.72, "other_credits": -0.02},
        ],
        date(2026, 12, 2),
    )
    st_today = billing.gcp_full_status(bq_data=bq_partial, bq_configured=True, today=date(2026, 12, 2))
    assert st_today["source"] == "bigquery_hybrid"
    assert st_today["bonus"]["left_usd"] == pytest.approx(244.42)
    assert st_today["deposit"]["started"] is False
    assert st_today["deposit"]["left_usd"] == pytest.approx(30.0)

    # На следующий день BigQuery присылает $1.00 Vertex + $0.30 Cloud TTS (покрыто бонусом)
    bq_next = gcp_billing.summarize(
        [
            {"service": "Vertex AI", "sku": "Gemini", "day": "2026-11-01", "currency": "USD", "cost": 0.74, "promo": -0.72, "other_credits": -0.02},
            {"service": "Vertex AI", "sku": "Gemini", "day": "2026-12-03", "currency": "USD", "cost": 1.00, "promo": -1.00, "other_credits": 0.0},
            {"service": "Cloud Text-to-Speech", "sku": "Chirp", "day": "2026-12-03", "currency": "USD", "cost": 0.30, "promo": -0.30, "other_credits": 0.0},
        ],
        date(2026, 12, 3),
    )
    st_next = billing.gcp_full_status(bq_data=bq_next, bq_configured=True, today=date(2026, 12, 3))
    assert st_next["bonus"]["left_usd"] == pytest.approx(243.12)
    assert st_next["deposit"]["started"] is False

    # И как только в BigQuery появляется реальное списание сверх кредитов ($0.25) — $30 срабатывает мгновенно
    bq_paid = gcp_billing.summarize(
        [
            {"service": "Vertex AI", "sku": "Gemini", "day": "2026-11-01", "currency": "USD", "cost": 0.74, "promo": -0.72, "other_credits": -0.02},
            {"service": "Vertex AI", "sku": "Gemini", "day": "2026-12-03", "currency": "USD", "cost": 0.25, "promo": 0.0, "other_credits": 0.0, "first_paid_at": "2026-12-03T09:15:00Z"},
        ],
        date(2026, 12, 3),
    )
    st_paid = billing.gcp_full_status(bq_data=bq_paid, bq_configured=True, today=date(2026, 12, 3))
    assert st_paid["deposit"]["started"] is True
    assert st_paid["deposit"]["used_usd"] == pytest.approx(0.25)
    assert st_paid["deposit"]["left_usd"] == pytest.approx(29.75)
    assert st_paid["deposit"]["first_charge"]["service"] == "Vertex AI"
