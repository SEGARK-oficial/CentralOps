"""``GET /api/integrations/daily-counts``: escopo, zero × não medido, fechamento."""

from __future__ import annotations

from datetime import date, datetime

import pytest

from backend.app.db import models
from backend.app.routers import integration_daily_counts as route
from backend.tests._onboard_support import error_code, service_account_client
from backend.tests.test_aws_role_setup import env  # noqa: F401 — fixture

_URL = "/api/integrations/daily-counts"
FIRST, SECOND, THIRD = date(2026, 12, 19), date(2026, 12, 20), date(2026, 12, 21)


@pytest.fixture()
def seeded(env, monkeypatch):  # noqa: F811
    """Contagem desde 19/12 (dia parcial). ``now`` = 22/12 às 12:00 UTC."""
    ids = {}
    with env["Session"]() as db:

        def add(name, org, *, created=datetime(2026, 12, 1), **kw):
            row = models.Integration(
                organization_id=org, name=name, platform="okta", created_at=created, **kw
            )
            db.add(row)
            db.flush()
            ids[name] = row.id

        add("a", env["org_a"])
        add("quiet", env["org_a"])
        add("off", env["org_a"], is_active=False)
        add("off_counted", env["org_a"], is_active=False)
        add("late", env["org_a"], created=datetime(2026, 12, 21, 23, 59))
        add("tomorrow", env["org_a"], created=datetime(2026, 12, 22))
        add("partner", env["org_a"], kind="partner")
        add("b", env["org_b"])
        for name, day, numbers in (
            ("a", FIRST, (9, 9, 0)),
            ("a", THIRD, (120345, 120001, 300)),
            ("off_counted", THIRD, (5, 5, 0)),
            ("b", THIRD, (3_000_000_000, 3_000_000_000, 0)),
        ):
            db.add(models.IntegrationDailyCount(
                integration_id=ids[name], day=day, updated_at=datetime(2026, 12, 21),
                collected=numbers[0], normalized=numbers[1], quarantined=numbers[2],
            ))
        db.commit()
    now = {"value": datetime(2026, 12, 22, 12)}
    monkeypatch.setattr(route, "_utc_now", lambda: now["value"])
    return {**env, "ids": ids, "now": now}


def _get(client, day="2026-12-21"):
    return client.get(_URL, params={"day": day})


def _by_name(seeded, body):
    names = {v: k for k, v in seeded["ids"].items()}
    return {
        names[i["integration_id"]]: (i["collected"], i["normalized"], i["quarantined"])
        for i in body["items"]
    }


def test_contract_and_zero_versus_not_measured(seeded):
    body = _get(seeded["global_admin"]).json()
    assert list(body) == ["day", "closed", "counted_from", "items", "total"]
    assert (body["day"], body["closed"], body["counted_from"]) == ("2026-12-21", True, "2026-12-20")
    assert body["items"][0] == {
        "integration_id": seeded["ids"]["a"], "organization_id": seeded["org_a"],
        "collected": 120345, "normalized": 120001, "quarantined": 300,
    }
    assert _by_name(seeded, body) == {
        "a": (120345, 120001, 300),
        "quiet": (0, 0, 0),
        "off_counted": (5, 5, 0),  # inativa hoje, mas contada no dia
        "late": (0, 0, 0),
        "b": (3_000_000_000, 3_000_000_000, 0),
    }
    assert body["total"] == 5


def test_day_before_counted_from_lists_only_what_was_counted(seeded):
    assert _by_name(seeded, _get(seeded["global_admin"], "2026-12-19").json()) == {"a": (9, 9, 0)}
    assert _get(seeded["global_admin"], "2026-12-18").json()["items"] == []


def test_first_full_day_without_any_row_is_all_zeros(seeded):
    body = _get(seeded["global_admin"], "2026-12-20").json()
    assert _by_name(seeded, body) == {"a": (0, 0, 0), "quiet": (0, 0, 0), "b": (0, 0, 0)}


@pytest.mark.parametrize("who", ["scoped", "viewer"])
def test_scoped_user_sees_only_their_organization(seeded, who):
    body = _get(seeded[who]).json()
    assert {i["organization_id"] for i in body["items"]} == {seeded["org_a"]}
    assert body["total"] == 4


def test_counted_from_is_global_not_per_organization(seeded):
    """A org B só tem linha em 21/12; o começo da contagem é o da instalação."""
    with seeded["Session"]() as db:
        db.query(models.IntegrationDailyCount).filter_by(
            integration_id=seeded["ids"]["a"], day=FIRST
        ).update({"integration_id": seeded["ids"]["b"]})
        db.commit()
    assert _get(seeded["viewer"]).json()["counted_from"] == "2026-12-20"


def test_empty_table_has_no_counted_from_and_no_items(seeded):
    with seeded["Session"]() as db:
        db.query(models.IntegrationDailyCount).delete()
        db.commit()
    body = _get(seeded["global_admin"]).json()
    assert body["counted_from"] is None and body["items"] == [] and body["total"] == 0


@pytest.mark.parametrize(
    "now, day, closed",
    [
        (datetime(2026, 12, 21, 23, 59), "2026-12-21", False),
        (datetime(2026, 12, 22, 0, 4, 59), "2026-12-21", False),
        (datetime(2026, 12, 22, 0, 5), "2026-12-21", True),
        (datetime(2026, 12, 22, 0, 5), "2026-12-22", False),
    ],
)
def test_closed_five_minutes_after_midnight_utc(seeded, now, day, closed):
    seeded["now"]["value"] = now
    response = _get(seeded["global_admin"], day)
    assert response.status_code == 200
    assert response.json()["closed"] is closed


def test_future_day_is_422(seeded):
    response = _get(seeded["global_admin"], "2026-12-23")
    assert response.status_code == 422
    assert error_code(response) == "integration.daily_counts_future_day"


@pytest.mark.parametrize("day", ["", "ontem", "2026-02-30", "20261221", "2026-12-1", "1766275200",
                                 "2026-12-21T00:00:00", "9999-12-31"])
def test_invalid_day_is_422(seeded, day):
    assert _get(seeded["global_admin"], day).status_code == 422


def test_missing_day_is_422_and_the_path_is_not_an_integration_id(seeded):
    response = seeded["global_admin"].get(_URL)
    assert response.status_code == 422
    # ``/{integration_id}`` reclamaria do caminho, não do parâmetro ``day``.
    assert response.json()["detail"][0]["loc"] == ["query", "day"]


def test_requires_integration_read(seeded):
    token = service_account_client(seeded["global_admin"], name="sem-leitura", scopes=["drift.read"])
    assert _get(token).status_code == 403
    token = service_account_client(seeded["global_admin"], name="leitor", scopes=["integration.read"])
    assert _get(token).status_code == 200
