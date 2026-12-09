import json
import uuid
from .db import fetch_all, fetch_one, insert, now_iso, update
from .queue import enqueue_purchase
from .limits import check_limits
from .notifications import notify


def _norm(s):
    return (s or "").strip().lower()


def rule_matches_item(rule: dict, item: dict) -> bool:
    title = _norm(item.get("title"))
    brand = _norm(item.get("brand"))
    size = _norm(item.get("size"))
    condition = _norm(item.get("condition"))
    seller_country = _norm(item.get("seller_country"))
    category = _norm(item.get("category"))
    price = item.get("price")
    if rule.get("active") != 1:
        return False
    if rule.get("keywords"):
        kws = [k.strip().lower() for k in str(rule["keywords"]).split(",") if k.strip()]
        if kws and not any(k in title or k in brand for k in kws):
            return False
    if rule.get("brand") and _norm(rule["brand"]) not in brand:
        return False
    if rule.get("size") and _norm(rule["size"]) != size:
        return False
    if rule.get("condition") and _norm(rule["condition"]) not in condition:
        return False
    if rule.get("category") and _norm(rule["category"]) not in (category or ""):
        return False
    if rule.get("seller_country") and _norm(rule["seller_country"]) != seller_country:
        return False
    rating = item.get("seller_rating")
    min_rating = rule.get("min_seller_rating")
    if min_rating is not None and (rating is None or float(rating) < float(min_rating)):
        return False
    max_price = rule.get("max_price_eur")
    if max_price is not None and (price is None or float(price) > float(max_price) + 1e-9):
        return False
    if int(rule.get("purchased_quantity") or 0) >= int(rule.get("max_quantity") or 0):
        return False
    return True


def _client_can_buy(con, client: dict, item: dict) -> tuple[bool, str | None]:
    if int(client.get("kill_switch") or 0) == 1:
        return False, "kill_switch_client"
    if not client.get("consent_accepted_at"):
        return False, "consentement_manquant"
    ok, reason = check_limits(con, client, item.get("price"))
    if not ok:
        return False, reason
    return True, None


def enqueue_matching_rules(con, log, *, client_id: str | None, item: dict) -> list[dict]:
    created = []
    clients = fetch_all(con, "SELECT * FROM purchase_clients WHERE (? IS NULL OR id=?)", (client_id, client_id))
    for client in clients:
        rules = fetch_all(con, "SELECT * FROM purchase_rules WHERE client_id=? AND active=1", (client["id"],))
        for rule in rules:
            if not rule_matches_item(rule, item):
                continue
            can_buy, reason = _client_can_buy(con, client, item)
            if not can_buy:
                insert(con, "purchase_audit", {
                    "id": "pa_" + uuid.uuid4().hex[:16],
                    "job_id": None,
                    "client_id": client["id"],
                    "rule_id": rule["id"],
                    "item_id": item.get("id"),
                    "item_url": item.get("url"),
                    "price_eur": item.get("price"),
                    "status": "skipped",
                    "reason": reason,
                    "screenshot_path": None,
                    "metadata_json": json.dumps({"item": item}, ensure_ascii=False),
                    "created_at": now_iso(),
                })
                con.commit()
                if reason and reason.startswith("plafond"):
                    notify(con, log, client["id"], "plafond_atteint", {"rule_id": rule["id"], "item_id": item.get("id"), "reason": reason})
                continue
            job = enqueue_purchase(con, client_id=client["id"], rule=rule, item=item)
            if job:
                created.append(job)
                notify(con, log, client["id"], "job_cree", {"job_id": job["id"], "rule_id": rule["id"], "item_id": item.get("id"), "price_eur": item.get("price"), "url": item.get("url")})
    con.commit()
    return created


def on_new_item(con, log, item: dict, client_id: str | None = None) -> list[dict]:
    # item attendu: id, title, brand, size, condition, price, currency, url, seller_country?, seller_rating?, category?
    try:
        return enqueue_matching_rules(con, log, client_id=client_id, item=item)
    except Exception as e:
        try:
            log(f"[ACHAT] erreur matching: {e}")
        except Exception:
            pass
        return []
