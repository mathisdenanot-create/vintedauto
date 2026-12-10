import json
from .db import insert, now_iso


def notify(con, log, client_id: str, event: str, payload: dict) -> None:
    msg = f"[ACHAT][{event}] client={client_id} {json.dumps(payload, ensure_ascii=False)}"
    try:
        log(msg)
    except Exception:
        pass
    try:
        insert(con, "purchase_audit", {
            "id": f"ntf_{abs(hash((client_id, event, now_iso(), json.dumps(payload, sort_keys=True))))}_{now_iso().replace(':','').replace('-','')}",
            "job_id": payload.get("job_id"),
            "client_id": client_id,
            "rule_id": payload.get("rule_id"),
            "item_id": payload.get("item_id"),
            "item_url": payload.get("item_url"),
            "price_eur": payload.get("price_eur"),
            "status": f"notification:{event}",
            "reason": msg[:500],
            "screenshot_path": None,
            "metadata_json": json.dumps(payload, ensure_ascii=False),
            "created_at": now_iso(),
        })
        con.commit()
    except Exception:
        pass

