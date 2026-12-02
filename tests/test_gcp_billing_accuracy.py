import asyncio
from datetime import date

import httpx
import pytest

from bot import agent_tools_extra, billing, gcp_billing


def test_monthly_costs_group_by_project_and_do_not_call_net_a_card_charge():
    rows = [dict(project="phone", service="Vertex AI", day="2026-10-01", currency="USD", cost=10, promo=-8, other_credits=-1),
            dict(project="other", service="Cloud Run", day="2026-10-02", currency="USD", cost=20, promo=0, other_credits=0),
            dict(project="phone", service="Vertex AI", day="2026-09-01", currency="USD", cost=100, promo=-100, other_credits=0)]
    out = gcp_billing.summarize(rows, date(2026, 10, 19))
    month = out["monthly_spend"]
    assert month["gross_usd"] == 30 and month["net_usd"] == 21 and month["vertex_gross_usd"] == 10
    assert month["projects"] == [{"project": "other", "gross_usd": 20, "net_usd": 20, "vertex_gross_usd": 0},
                                 {"project": "phone", "gross_usd": 10, "net_usd": 1, "vertex_gross_usd": 10}]
    assert "charged_usd" not in out and out["official_credit_left_usd"] is None


def test_non_usd_export_is_not_reported_as_usd():
    with pytest.raises(ValueError, match="USD"):
        gcp_billing.summarize([dict(currency="UZS")], date.today())


def test_local_and_export_credit_estimates_are_not_combined(monkeypatch):
    monkeypatch.setattr(billing, "gcp_credit", lambda: {"credit_left_usd": 250, "basis": "оценка"})

    async def fetch():
        return {"credit": {"left_usd": 150}, "credit_is_estimate": True}

    monkeypatch.setattr(gcp_billing, "fetch", fetch)
    result = asyncio.run(agent_tools_extra._gcloud_numbers())
    assert result["estimated_credit_left_usd"] == result["credit_left_usd"] == 250
    assert result["export_estimated_credit_left_usd"] == 150 and result["official_credit_left_usd"] is None


@pytest.mark.parametrize("second_page_error", [False, True])
def test_all_query_pages_are_read_or_no_totals_are_returned(monkeypatch, second_page_error):
    fields = ["service", "day", "currency", "cost", "promo", "other_credits"]

    def row(cost):
        return {"f": [{"v": v} for v in ["Vertex AI", "2026-10-19", "USD", str(cost), "0", "0"]]}

    calls = []

    def respond(request):
        calls.append(request)
        if request.method == "POST":
            return httpx.Response(200, json={"jobComplete": True, "schema": {"fields": [{"name": n} for n in fields]},
                                            "rows": [row(1)], "pageToken": "next", "jobReference": {"projectId": "p", "jobId": "job_1", "location": "EU"}})
        if second_page_error:
            return httpx.Response(500, json={"error": "unavailable"})
        assert request.url.params["pageToken"] == "next" and request.url.params["location"] == "EU"
        return httpx.Response(200, json={"jobComplete": True, "rows": [row(2)]})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(respond), **kw))
    monkeypatch.setattr(gcp_billing, "configured", lambda: True)
    monkeypatch.setattr(gcp_billing, "table", lambda: "p.d.t")
    monkeypatch.setattr(gcp_billing, "_key", lambda: {})

    async def token(http):
        return "test-only-token"

    monkeypatch.setattr(gcp_billing, "_access_token", token)
    result = asyncio.run(gcp_billing.fetch(force=True))
    assert len(calls) == 2
    if second_page_error:
        assert "error" in result and "total" not in result
    else:
        assert result["total"]["api_usd"] == 3
