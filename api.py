import json
import uuid
from urllib.parse import parse_qs, urlparse
from .db import fetch_all, fetch_one, insert, update, now_iso
from .limits import spend_snapshot
from .crypto import encrypt_json
from .notifications import notify


import os
import secrets

def _json(handler, obj, code=200):
    data = json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")
    handler.send_response(code)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(data)))
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    handler.wfile.write(data)


def _auth_ok(handler, client=None, admin_only=False):
    # Local dashboard (same-origin localhost) is allowed; external API calls require token.
    origin = handler.headers.get("Origin") or ""
    host = (handler.headers.get("Host") or "").lower()
    is_local = host.startswith("127.0.0.1") or host.startswith("localhost")
    token = (handler.headers.get("X-Purchase-Token") or "").strip()
    if not token:
        auth = (handler.headers.get("Authorization") or "").strip()
        if auth.lower().startswith("bearer "):
            token = auth[7:].strip()
    admin = os.environ.get("PURCHASE_ADMIN_TOKEN", "").strip()
    if admin and token and secrets.compare_digest(token, admin):
        return True
    if client and token and client.get("api_token") and secrets.compare_digest(token, str(client["api_token"])):
        return True
    if not admin_only and not admin and is_local and origin.startswith(("http://localhost", "http://127.0.0.1")):
        return True
    if not admin_only and is_local and not token and origin == "":
        # allow same-host browser requests without Origin header in local mode
        return True
    return False


def _read_json(handler):
    n = int(handler.headers.get("Content-Length") or 0)
    raw = handler.rfile.read(n).decode("utf-8") if n else "{}"
    try:
        data = json.loads(raw or "{}")
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _client_payload(d):
    return {
        "id": d.get("id") or ("cl_" + uuid.uuid4().hex[:12]),
        "name": (d.get("name") or "").strip(),
        "api_token": (d.get("api_token") or None),
        "default_shipping_mode": (d.get("default_shipping_mode") or "").strip() or None,
        "proxy_url": (d.get("proxy_url") or "").strip() or None,
        "daily_limit_eur": float(d.get("daily_limit_eur") or 0),
        "weekly_limit_eur": float(d.get("weekly_limit_eur") or 0),
        "monthly_limit_eur": float(d.get("monthly_limit_eur") or 0),
        "per_purchase_limit_eur": float(d.get("per_purchase_limit_eur") or 0),
        "kill_switch": 1 if d.get("kill_switch") else 0,
    }


def _rule_payload(client_id, d):
    mode = (d.get("mode") or "auto").strip().lower()
    if mode not in ("auto", "manual", "dry_run"):
        mode = "auto"
    return {
        "id": d.get("id") or ("pr_" + uuid.uuid4().hex[:12]),
        "client_id": client_id,
        "name": (d.get("name") or "Règle").strip()[:80],
        "active": 1 if d.get("active", True) else 0,
        "keywords": (d.get("keywords") or "").strip() or None,
        "brand": (d.get("brand") or "").strip() or None,
        "size": (d.get("size") or "").strip() or None,
        "condition": (d.get("condition") or "").strip() or None,
        "category": (d.get("category") or "").strip() or None,
        "max_price_eur": float(d.get("max_price_eur") or 0),
        "max_quantity": max(1, int(d.get("max_quantity") or 1)),
        "seller_country": (d.get("seller_country") or "").strip() or None,
        "min_seller_rating": float(d["min_seller_rating"]) if d.get("min_seller_rating") not in (None, "") else None,
        "mode": mode,
    }


def handle_purchase_api(handler, con, log, method: str, path: str) -> bool:
    u = urlparse(path)
    p = u.path.rstrip("/")
    qs = parse_qs(u.query)

    # Clients
    if p == "/api/purchase/clients" and method == "GET":
        if not _auth_ok(handler):
            return _json(handler, {"error": "unauthorized"}, 401) or True
        clients = fetch_all(con, "SELECT * FROM purchase_clients ORDER BY created_at DESC")
        for c in clients:
            c["spend"] = spend_snapshot(con, c)
            c["has_session"] = bool(c.get("session_state"))
            c.pop("session_state", None)
            c.pop("api_token", None)
        return _json(handler, {"clients": clients}) or True

    if p == "/api/purchase/clients" and method == "POST":
        if not _auth_ok(handler):
            return _json(handler, {"error": "unauthorized"}, 401) or True
        d = _read_json(handler)
        if d is None or not (d.get("name") or "").strip():
            return _json(handler, {"error": "nom requis"}, 400) or True
        c = _client_payload(d)
        if not c.get("api_token"):
            c["api_token"] = secrets.token_urlsafe(24)
        now = now_iso()
        c.update({"consent_accepted_at": None, "consent_text_version": None, "session_state": None, "session_updated_at": None, "created_at": now, "updated_at": now})
        insert(con, "purchase_clients", c)
        con.commit()
        c.pop("session_state", None)
        # return token once
        return _json(handler, {"client": c}, 201) or True

    # Client detail/update
    parts = p.split("/")
    if len(parts) == 5 and parts[:4] == ["", "api", "purchase", "clients"]:
        client_id = parts[4]
        client = fetch_one(con, "SELECT * FROM purchase_clients WHERE id=?", (client_id,))
        if not client:
            return _json(handler, {"error": "client introuvable"}, 404) or True
        if not _auth_ok(handler, client=client):
            return _json(handler, {"error": "unauthorized"}, 401) or True
        if method == "GET":
            client["spend"] = spend_snapshot(con, client)
            client["has_session"] = bool(client.get("session_state"))
            client.pop("session_state", None)
            client.pop("api_token", None)
            return _json(handler, {"client": client}) or True
        if method in ("PUT", "PATCH"):
            d = _read_json(handler)
            if d is None:
                return _json(handler, {"error": "json invalide"}, 400) or True
            patch = _client_payload({**client, **d})
            patch.pop("id", None)
            # never wipe token accidentally
            if not patch.get("api_token"):
                patch["api_token"] = client.get("api_token")
            patch["updated_at"] = now_iso()
            update(con, "purchase_clients", "id", client_id, patch)
            con.commit()
            return _json(handler, {"ok": True}) or True
        if method == "DELETE":
            con.execute("DELETE FROM purchase_clients WHERE id=?", (client_id,))
            con.commit()
            return _json(handler, {"ok": True}) or True

    # Consent
    if len(parts) == 6 and parts[:4] == ["", "api", "purchase", "clients"] and parts[5] == "consent" and method == "POST":
        client_id = parts[4]
        client = fetch_one(con, "SELECT * FROM purchase_clients WHERE id=?", (client_id,))
        if not client:
            return _json(handler, {"error": "client introuvable"}, 404) or True
        if not _auth_ok(handler, client=client):
            return _json(handler, {"error": "unauthorized"}, 401) or True
        d = _read_json(handler) or {}
        if not d.get("accepted"):
            return _json(handler, {"error": "consentement requis"}, 400) or True
        version = str(d.get("version") or "v1")
        update(con, "purchase_clients", "id", client_id, {"consent_accepted_at": now_iso(), "consent_text_version": version, "updated_at": now_iso()})
        insert(con, "purchase_audit", {"id":"pa_"+uuid.uuid4().hex[:16], "job_id":None, "client_id":client_id, "rule_id":None, "item_id":None, "item_url":None, "price_eur":None, "status":"consent_accepted", "reason":version, "screenshot_path":None, "metadata_json":json.dumps(d,ensure_ascii=False), "created_at":now_iso()})
        con.commit()
        return _json(handler, {"ok": True}) or True

    # Session import (cookies Playwright storage_state JSON) - stored encrypted
    if len(parts) == 6 and parts[:4] == ["", "api", "purchase", "clients"] and parts[5] == "session" and method == "POST":
        client_id = parts[4]
        client = fetch_one(con, "SELECT * FROM purchase_clients WHERE id=?", (client_id,))
        if not client:
            return _json(handler, {"error": "client introuvable"}, 404) or True
        if not _auth_ok(handler, client=client):
            return _json(handler, {"error": "unauthorized"}, 401) or True
        d = _read_json(handler)
        if not isinstance(d, dict) or not d.get("storage_state"):
            return _json(handler, {"error": "storage_state requis"}, 400) or True
        state = d["storage_state"]
        if isinstance(state, str):
            try:
                state = json.loads(state)
            except Exception:
                return _json(handler, {"error": "storage_state json invalide"}, 400) or True
        if not isinstance(state, dict) or "cookies" not in state:
            return _json(handler, {"error": "storage_state invalide"}, 400) or True
        blob = encrypt_json(state)
        update(con, "purchase_clients", "id", client_id, {"session_state": blob, "session_updated_at": now_iso(), "updated_at": now_iso()})
        insert(con, "purchase_audit", {"id":"pa_"+uuid.uuid4().hex[:16], "job_id":None, "client_id":client_id, "rule_id":None, "item_id":None, "item_url":None, "price_eur":None, "status":"session_imported", "reason":"storage_state", "screenshot_path":None, "metadata_json":None, "created_at":now_iso()})
        con.commit()
        return _json(handler, {"ok": True}) or True

    # Kill switch
    if len(parts) == 6 and parts[:4] == ["", "api", "purchase", "clients"] and parts[5] == "kill-switch" and method == "POST":
        client_id = parts[4]
        client = fetch_one(con, "SELECT * FROM purchase_clients WHERE id=?", (client_id,))
        if not client:
            return _json(handler, {"error": "client introuvable"}, 404) or True
        if not _auth_ok(handler, client=client):
            return _json(handler, {"error": "unauthorized"}, 401) or True
        d = _read_json(handler) or {}
        enabled = 1 if d.get("enabled", True) else 0
        update(con, "purchase_clients", "id", client_id, {"kill_switch": enabled, "updated_at": now_iso()})
        if enabled:
            con.execute("UPDATE purchase_jobs SET status='cancelled', error_code='kill_switch', error_message='kill_switch_client', completed_at=?, updated_at=? WHERE client_id=? AND status IN ('queued','awaiting_manual_confirmation')", (now_iso(), now_iso(), client_id))
        insert(con, "purchase_audit", {"id":"pa_"+uuid.uuid4().hex[:16], "job_id":None, "client_id":client_id, "rule_id":None, "item_id":None, "item_url":None, "price_eur":None, "status":"kill_switch_client", "reason":"enabled" if enabled else "disabled", "screenshot_path":None, "metadata_json":None, "created_at":now_iso()})
        con.commit()
        notify(con, log, client_id, "kill_switch", {"enabled": bool(enabled)})
        return _json(handler, {"ok": True, "kill_switch": bool(enabled)}) or True

    # Global kill switch
    if p == "/api/purchase/kill-switch" and method == "POST":
        if not _auth_ok(handler, admin_only=True):
            # allow local dashboard
            if not _auth_ok(handler):
                return _json(handler, {"error": "unauthorized"}, 401) or True
        d = _read_json(handler) or {}
        enabled = bool(d.get("enabled", True))
        try:
            import tracker as T
            T.save_config({"purchase_global_kill_switch": enabled})
        except Exception:
            pass
        if enabled:
            con.execute("UPDATE purchase_jobs SET status='cancelled', error_code='kill_switch', error_message='kill_switch_global', completed_at=?, updated_at=? WHERE status IN ('queued','awaiting_manual_confirmation')", (now_iso(), now_iso()))
            con.commit()
        return _json(handler, {"ok": True, "enabled": enabled}) or True

    # Rules
    if len(parts) == 6 and parts[:4] == ["", "api", "purchase", "clients"] and parts[5] == "rules" and method == "GET":
        client_id = parts[4]
        client = fetch_one(con, "SELECT * FROM purchase_clients WHERE id=?", (client_id,))
        if not client:
            return _json(handler, {"error": "client introuvable"}, 404) or True
        if not _auth_ok(handler, client=client):
            return _json(handler, {"error": "unauthorized"}, 401) or True
        rules = fetch_all(con, "SELECT * FROM purchase_rules WHERE client_id=? ORDER BY created_at DESC", (client_id,))
        return _json(handler, {"rules": rules}) or True

    if len(parts) == 6 and parts[:4] == ["", "api", "purchase", "clients"] and parts[5] == "rules" and method == "POST":
        client_id = parts[4]
        client = fetch_one(con, "SELECT * FROM purchase_clients WHERE id=?", (client_id,))
        if not client:
            return _json(handler, {"error": "client introuvable"}, 404) or True
        if not _auth_ok(handler, client=client):
            return _json(handler, {"error": "unauthorized"}, 401) or True
        d = _read_json(handler)
        if d is None or not d.get("max_price_eur"):
            return _json(handler, {"error": "max_price_eur requis"}, 400) or True
        r = _rule_payload(client_id, d)
        now = now_iso()
        r.update({"purchased_quantity": 0, "created_at": now, "updated_at": now})
        insert(con, "purchase_rules", r)
        con.commit()
        return _json(handler, {"rule": r}, 201) or True

    if len(parts) == 5 and parts[:3] == ["", "api", "purchase"] and parts[3] == "rules":
        # not used
        pass

    if len(parts) == 5 and parts[:4] == ["", "api", "purchase", "rules"]:
        rule_id = parts[4]
        rule = fetch_one(con, "SELECT * FROM purchase_rules WHERE id=?", (rule_id,))
        if not rule:
            return _json(handler, {"error": "règle introuvable"}, 404) or True
        client = fetch_one(con, "SELECT * FROM purchase_clients WHERE id=?", (rule["client_id"],))
        if not _auth_ok(handler, client=client):
            return _json(handler, {"error": "unauthorized"}, 401) or True
        if method == "GET":
            return _json(handler, {"rule": rule}) or True
        if method in ("PUT", "PATCH"):
            d = _read_json(handler) or {}
            patch = _rule_payload(rule["client_id"], {**rule, **d})
            patch.pop("id", None); patch.pop("client_id", None)
            patch["updated_at"] = now_iso()
            update(con, "purchase_rules", "id", rule_id, patch)
            con.commit()
            return _json(handler, {"ok": True}) or True
        if method == "DELETE":
            con.execute("DELETE FROM purchase_rules WHERE id=?", (rule_id,))
            con.commit()
            return _json(handler, {"ok": True}) or True

    if len(parts) == 6 and parts[:4] == ["", "api", "purchase", "rules"] and parts[5] == "toggle" and method == "POST":
        rule_id = parts[4]
        rule = fetch_one(con, "SELECT * FROM purchase_rules WHERE id=?", (rule_id,))
        if not rule:
            return _json(handler, {"error": "règle introuvable"}, 404) or True
        client = fetch_one(con, "SELECT * FROM purchase_clients WHERE id=?", (rule["client_id"],))
        if not _auth_ok(handler, client=client):
            return _json(handler, {"error": "unauthorized"}, 401) or True
        d = _read_json(handler) or {}
        active = 1 if d.get("active", not bool(rule["active"])) else 0
        update(con, "purchase_rules", "id", rule_id, {"active": active, "updated_at": now_iso()})
        con.commit()
        return _json(handler, {"ok": True, "active": bool(active)}) or True

    # Jobs / history
    if p == "/api/purchase/jobs" and method == "GET":
        if not _auth_ok(handler):
            return _json(handler, {"error": "unauthorized"}, 401) or True
        client_id = (qs.get("client_id") or [None])[0]
        status = (qs.get("status") or [None])[0]
        rows = fetch_all(con, """SELECT * FROM purchase_jobs
                                 WHERE (? IS NULL OR client_id=?) AND (? IS NULL OR status=?)
                                 ORDER BY created_at DESC LIMIT 200""", (client_id, client_id, status, status))
        return _json(handler, {"jobs": rows}) or True

    if len(parts) == 6 and parts[:4] == ["", "api", "purchase", "jobs"] and parts[5] == "confirm" and method in ("POST", "GET"):
        job_id = parts[4]
        job = fetch_one(con, "SELECT * FROM purchase_jobs WHERE id=?", (job_id,))
        if not job:
            return _json(handler, {"error": "job introuvable"}, 404) or True
        client = fetch_one(con, "SELECT * FROM purchase_clients WHERE id=?", (job["client_id"],))
        # token-based confirmation link is allowed; API token also allowed
        d = _read_json(handler) if method == "POST" else {}
        d = d or {}
        audit = fetch_one(con, "SELECT * FROM purchase_audit WHERE job_id=? AND status='awaiting_manual_confirmation' ORDER BY created_at DESC LIMIT 1", (job_id,))
        meta = {}
        try:
            meta = json.loads(audit.get("metadata_json") or "{}") if audit else {}
        except Exception:
            meta = {}
        token = d.get("token") or (qs.get("token") or [None])[0]
        token_ok = bool(token and meta.get("confirm_token") == token)
        if not token_ok and not _auth_ok(handler, client=client):
            return _json(handler, {"error": "unauthorized"}, 401) or True
        if not token_ok and not token:
            return _json(handler, {"error": "token requis"}, 400) or True
        if not token_ok:
            return _json(handler, {"error": "token invalide"}, 403) or True
        if job["status"] not in ("awaiting_manual_confirmation", "action_requise"):
            return _json(handler, {"error": "job non confirmable"}, 400) or True
        update(con, "purchase_jobs", "id", job_id, {"status": "manual_confirmed", "error_code": None, "error_message": "confirmation_manuelle_validee", "completed_at": now_iso(), "updated_at": now_iso()})
        insert(con, "purchase_audit", {"id":"pa_"+uuid.uuid4().hex[:16], "job_id":job_id, "client_id":job["client_id"], "rule_id":job["rule_id"], "item_id":job["item_id"], "item_url":job["item_url"], "price_eur":job.get("price_eur"), "status":"manual_confirmed", "reason":"confirmed_by_user", "screenshot_path":None, "metadata_json":json.dumps({"token":token}, ensure_ascii=False), "created_at":now_iso()})
        con.commit()
        return _json(handler, {"ok": True}) or True

    # Audit/history
    if p == "/api/purchase/audit" and method == "GET":
        if not _auth_ok(handler):
            return _json(handler, {"error": "unauthorized"}, 401) or True
        client_id = (qs.get("client_id") or [None])[0]
        rows = fetch_all(con, """SELECT * FROM purchase_audit WHERE (? IS NULL OR client_id=?) ORDER BY created_at DESC LIMIT 300""", (client_id, client_id))
        return _json(handler, {"audit": rows}) or True

    # Status/summary
    if p == "/api/purchase/status" and method == "GET":
        if not _auth_ok(handler):
            return _json(handler, {"error": "unauthorized"}, 401) or True
        import tracker as T
        cfg = T.load_config()
        counts = fetch_all(con, "SELECT status, COUNT(*) as n FROM purchase_jobs GROUP BY status")
        clients = fetch_all(con, "SELECT * FROM purchase_clients ORDER BY created_at DESC")
        for c in clients:
            c["spend"] = spend_snapshot(con, c)
            c["has_session"] = bool(c.get("session_state"))
            c.pop("session_state", None)
        return _json(handler, {
            "enabled": bool(cfg.get("purchase_enabled")),
            "global_kill_switch": bool(cfg.get("purchase_global_kill_switch")),
            "job_counts": {r["status"]: r["n"] for r in counts},
            "clients": clients,
        }) or True

    return False
