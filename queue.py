import uuid
from .db import fetch_one, insert, now_iso


def idempotency_key(client_id: str, item_id: int) -> str:
    return f"{client_id}:{int(item_id)}"


def enqueue_purchase(con, *, client_id: str, rule: dict, item: dict) -> dict | None:
    item_id = int(item.get("id") or item.get("item_id"))
    key = idempotency_key(client_id, item_id)
    existing = fetch_one(con, "SELECT * FROM purchase_jobs WHERE idempotency_key=?", (key,))
    if existing:
        return None
    job = {
        "id": "pj_" + uuid.uuid4().hex[:16],
        "client_id": client_id,
        "rule_id": rule["id"],
        "item_id": item_id,
        "item_url": item.get("url"),
        "title": item.get("title"),
        "brand": item.get("brand"),
        "size": item.get("size"),
        "condition": item.get("condition"),
        "seller_country": item.get("seller_country"),
        "seller_rating": item.get("seller_rating"),
        "price_eur": item.get("price"),
        "currency": item.get("currency") or "EUR",
        "status": "queued",
        "attempt": 0,
        "max_attempts": 2,
        "idempotency_key": key,
        "error_code": None,
        "error_message": None,
        "next_run_at": now_iso(),
        "locked_at": None,
        "locked_by": None,
        "payment_started_at": None,
        "payment_confirmed_at": None,
        "completed_at": None,
        "created_at": now_iso(),
        "updated_at": now_iso(),
    }
    insert(con, "purchase_jobs", job)
    insert(con, "purchase_audit", {
        "id": "pa_" + uuid.uuid4().hex[:16],
        "job_id": job["id"],
        "client_id": client_id,
        "rule_id": rule["id"],
        "item_id": item_id,
        "item_url": item.get("url"),
        "price_eur": item.get("price"),
        "status": "queued",
        "reason": "matched_rule",
        "screenshot_path": None,
        "metadata_json": None,
        "created_at": now_iso(),
    })
    return job


def claim_next_job(con, worker_id: str) -> dict | None:
    now = now_iso()
    row = con.execute("""
        SELECT j.id FROM purchase_jobs j
        JOIN purchase_clients c ON c.id=j.client_id
        WHERE j.status='queued' AND (j.next_run_at IS NULL OR j.next_run_at <= ?)
          AND COALESCE(c.kill_switch,0)=0
          AND NOT EXISTS (
              SELECT 1 FROM purchase_jobs j2
              WHERE j2.client_id = j.client_id
                AND j2.status = 'running'
          )
        ORDER BY j.created_at ASC
        LIMIT 1
    """, (now,)).fetchone()
    if not row:
        return None
    job_id = row["id"]
    cur = con.execute("""
        UPDATE purchase_jobs
        SET status='running', locked_at=?, locked_by=?, attempt=attempt+1, updated_at=?
        WHERE id=? AND status='queued'
    """, (now, worker_id, now, job_id))
    if cur.rowcount != 1:
        con.commit()
        return None
    con.commit()
    return fetch_one(con, "SELECT * FROM purchase_jobs WHERE id=?", (job_id,))
