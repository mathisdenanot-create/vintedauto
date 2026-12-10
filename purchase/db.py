"""Local SQLite data model, compatible with the original purchase tables."""
import re
import sqlite3
from datetime import datetime, timezone


def now_iso():
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


SCHEMA = '''
CREATE TABLE IF NOT EXISTS purchase_clients (
 id TEXT PRIMARY KEY, name TEXT NOT NULL, api_token TEXT, default_shipping_mode TEXT, proxy_url TEXT,
 daily_limit_eur REAL NOT NULL DEFAULT 0, weekly_limit_eur REAL NOT NULL DEFAULT 0,
 monthly_limit_eur REAL NOT NULL DEFAULT 0, per_purchase_limit_eur REAL NOT NULL DEFAULT 0,
 kill_switch INTEGER NOT NULL DEFAULT 0, consent_accepted_at TEXT, consent_text_version TEXT,
 session_state BLOB, session_updated_at TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS purchase_rules (
 id TEXT PRIMARY KEY, client_id TEXT NOT NULL, name TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1,
 keywords TEXT, brand TEXT, size TEXT, condition TEXT, category TEXT, max_price_eur REAL NOT NULL,
 max_quantity INTEGER NOT NULL DEFAULT 1, purchased_quantity INTEGER NOT NULL DEFAULT 0,
 seller_country TEXT, min_seller_rating REAL, mode TEXT NOT NULL DEFAULT 'manual',
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
 FOREIGN KEY(client_id) REFERENCES purchase_clients(id) ON DELETE CASCADE);
CREATE INDEX IF NOT EXISTS idx_purchase_rules_client_active ON purchase_rules(client_id,active);
CREATE TABLE IF NOT EXISTS purchase_jobs (
 id TEXT PRIMARY KEY, client_id TEXT NOT NULL, rule_id TEXT NOT NULL, item_id INTEGER NOT NULL,
 item_url TEXT NOT NULL, title TEXT, brand TEXT, size TEXT, condition TEXT, seller_country TEXT,
 seller_rating REAL, price_eur REAL, currency TEXT, status TEXT NOT NULL, attempt INTEGER NOT NULL DEFAULT 0,
 max_attempts INTEGER NOT NULL DEFAULT 2, idempotency_key TEXT NOT NULL UNIQUE, error_code TEXT,
 error_message TEXT, next_run_at TEXT, locked_at TEXT, locked_by TEXT, payment_started_at TEXT,
 payment_confirmed_at TEXT, completed_at TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
 FOREIGN KEY(client_id) REFERENCES purchase_clients(id) ON DELETE CASCADE,
 FOREIGN KEY(rule_id) REFERENCES purchase_rules(id) ON DELETE CASCADE);
CREATE INDEX IF NOT EXISTS idx_purchase_jobs_status_next ON purchase_jobs(status,next_run_at);
CREATE INDEX IF NOT EXISTS idx_purchase_jobs_client ON purchase_jobs(client_id,created_at);
CREATE TABLE IF NOT EXISTS purchase_audit (
 id TEXT PRIMARY KEY, job_id TEXT, client_id TEXT NOT NULL, rule_id TEXT, item_id INTEGER,
 item_url TEXT, price_eur REAL, status TEXT NOT NULL, reason TEXT, screenshot_path TEXT,
 metadata_json TEXT, created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_purchase_audit_client ON purchase_audit(client_id,created_at);
CREATE INDEX IF NOT EXISTS idx_purchase_audit_job ON purchase_audit(job_id,created_at);
CREATE TABLE IF NOT EXISTS purchase_spend (
 id TEXT PRIMARY KEY, job_id TEXT NOT NULL UNIQUE, client_id TEXT NOT NULL, rule_id TEXT,
 amount_eur REAL NOT NULL, spent_at TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_purchase_spend_client_time ON purchase_spend(client_id,spent_at);
'''
TABLES = {'purchase_clients','purchase_rules','purchase_jobs','purchase_audit','purchase_spend'}


def migrate_purchase(con):
    con.execute('PRAGMA foreign_keys=ON')
    con.executescript(SCHEMA)
    cols = {r[1] for r in con.execute('PRAGMA table_info(purchase_clients)')}
    for col,typ in (('session_state','BLOB'),('session_updated_at','TEXT'),('api_token','TEXT')):
        if col not in cols: con.execute(f'ALTER TABLE purchase_clients ADD COLUMN {col} {typ}')
    con.commit()


def row_to_dict(row):
    return dict(row) if row is not None else None


def fetch_one(con,sql,args=()): return row_to_dict(con.execute(sql,args).fetchone())
def fetch_all(con,sql,args=()): return [row_to_dict(r) for r in con.execute(sql,args)]


def _columns(con,table,keys):
    if table not in TABLES: raise ValueError('table interdite')
    keys=list(keys)
    allowed={r[1] for r in con.execute(f'PRAGMA table_info({table})')}
    if not keys or any(k not in allowed or not re.fullmatch(r'[a-z_]+',k) for k in keys):
        raise ValueError('colonne interdite')
    return keys


def insert(con,table,data):
    keys=_columns(con,table,data)
    con.execute(f'INSERT INTO {table} ({", ".join(keys)}) VALUES ({", ".join("?" for _ in keys)})',[data[k] for k in keys])


def update(con,table,key,key_value,data):
    keys=_columns(con,table,data); _columns(con,table,[key])
    con.execute(f'UPDATE {table} SET {", ".join(k+"=?" for k in keys)} WHERE {key}=?',[data[k] for k in keys]+[key_value])
