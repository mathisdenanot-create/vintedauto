from __future__ import annotations

from datetime import datetime, timedelta, timezone
from .db import fetch_one


def _parse(ts: str) -> datetime:
    return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def _sum_since(con, client_id: str, since: datetime) -> float:
    row = fetch_one(con, """
        SELECT COALESCE(SUM(amount_eur), 0) AS total
        FROM purchase_spend
        WHERE client_id=? AND spent_at >= ?
    """, (client_id, since.strftime("%Y-%m-%dT%H:%M:%SZ")))
    return float(row["total"] or 0.0)


def spend_snapshot(con, client: dict, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    day = now - timedelta(days=1)
    week = now - timedelta(days=7)
    month = now - timedelta(days=30)
    return {
        "daily_spent_eur": _sum_since(con, client["id"], day),
        "weekly_spent_eur": _sum_since(con, client["id"], week),
        "monthly_spent_eur": _sum_since(con, client["id"], month),
        "daily_limit_eur": float(client.get("daily_limit_eur") or 0),
        "weekly_limit_eur": float(client.get("weekly_limit_eur") or 0),
        "monthly_limit_eur": float(client.get("monthly_limit_eur") or 0),
        "per_purchase_limit_eur": float(client.get("per_purchase_limit_eur") or 0),
    }


def check_limits(con, client: dict, amount_eur: float, now: datetime | None = None) -> tuple[bool, str | None]:
    if amount_eur is None:
        return False, "prix_inconnu"
    amount = float(amount_eur)
    if amount <= 0:
        return False, "prix_invalide"
    per = float(client.get("per_purchase_limit_eur") or 0)
    if per > 0 and amount > per + 1e-9:
        return False, "plafond_par_achat_depasse"
    snap = spend_snapshot(con, client, now)
    daily = float(client.get("daily_limit_eur") or 0)
    weekly = float(client.get("weekly_limit_eur") or 0)
    monthly = float(client.get("monthly_limit_eur") or 0)
    if daily > 0 and snap["daily_spent_eur"] + amount > daily + 1e-9:
        return False, "plafond_journalier_depasse"
    if weekly > 0 and snap["weekly_spent_eur"] + amount > weekly + 1e-9:
        return False, "plafond_hebdomadaire_depasse"
    if monthly > 0 and snap["monthly_spent_eur"] + amount > monthly + 1e-9:
        return False, "plafond_mensuel_depasse"
    return True, None


