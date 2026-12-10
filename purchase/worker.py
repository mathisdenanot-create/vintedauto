"""A job is an alert, not a financial transaction. No browser or network."""
from .db import fetch_one, now_iso
from .connect import item_link


def process_job(con, log, job):
    # The durable state is read again inside a write transaction.
    con.execute('BEGIN IMMEDIATE')
    try:
        row = fetch_one(con, '''SELECT j.*, c.kill_switch, c.consent_accepted_at,
            r.active, r.mode FROM purchase_jobs j JOIN purchase_clients c ON c.id=j.client_id
            JOIN purchase_rules r ON r.id=j.rule_id AND r.client_id=j.client_id WHERE j.id=?''', (job['id'],))
        if not row or row['status'] != 'running':
            con.commit(); return
        if row.get('payment_started_at'):
            status, reason = 'payment_uncertain', 'historical_payment_requires_review'
        elif row['kill_switch'] or not row['active'] or not row['consent_accepted_at']:
            status, reason = 'cancelled', 'disabled_or_no_consent'
        else:
            try:
                item_link(row['item_url'])
                status, reason = ('dry_run_ok', 'simulation_only') if row['mode'] == 'dry_run' else ('awaiting_user', 'manual_purchase_on_vinted')
            except ValueError:
                status, reason = 'failed', 'invalid_item_url'
        con.execute('''UPDATE purchase_jobs SET status=?,error_code=?,updated_at=?,completed_at=?,locked_at=NULL,locked_by=NULL
                       WHERE id=? AND status='running' ''', (status,reason,now_iso(),now_iso(),row['id']))
        con.commit()
    except Exception:
        con.rollback(); raise
    log('[ACHAT] alerte traitée : ' + status)


def worker_loop(log, stop_event):
    # No automatic execution, including legacy jobs. The dashboard can still show history.
    log('[ACHAT] mode manuel : aucun achat automatisé')
    stop_event.wait()
