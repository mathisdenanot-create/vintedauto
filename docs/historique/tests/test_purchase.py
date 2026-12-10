import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

from purchase.db import migrate_purchase, insert, now_iso
from purchase.limits import check_limits, spend_snapshot
from purchase.queue import enqueue_purchase
from purchase.service import rule_matches_item
from purchase.crypto import encrypt_json, decrypt_json


def make_con():
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    migrate_purchase(con)
    return con


class PurchaseTests(unittest.TestCase):
    def test_rule_price_max(self):
        rule = {"active": 1, "keywords": "carhartt", "brand": "carhartt", "size": "m", "condition": "bon", "category": "", "seller_country": "fr", "min_seller_rating": 4.0, "max_price_eur": 50.0, "max_quantity": 1, "purchased_quantity": 0}
        item_ok = {"title": "Carhartt veste", "brand": "Carhartt", "size": "M", "condition": "Bon état", "price": 45.0, "seller_country": "fr", "seller_rating": 4.8}
        item_expensive = {**item_ok, "price": 55.0}
        self.assertTrue(rule_matches_item(rule, item_ok))
        self.assertFalse(rule_matches_item(rule, item_expensive))

    def test_anti_duplicate_queue(self):
        con = make_con()
        now = now_iso()
        insert(con, "purchase_clients", {"id":"c1","name":"C1","default_shipping_mode":None,"proxy_url":None,"daily_limit_eur":100,"weekly_limit_eur":500,"monthly_limit_eur":1000,"per_purchase_limit_eur":60,"kill_switch":0,"consent_accepted_at":now,"consent_text_version":"v1","session_state":None,"session_updated_at":None,"created_at":now,"updated_at":now})
        insert(con, "purchase_rules", {"id":"r1","client_id":"c1","name":"R1","active":1,"keywords":"nike","brand":None,"size":None,"condition":None,"category":None,"max_price_eur":50,"max_quantity":2,"purchased_quantity":0,"seller_country":None,"min_seller_rating":None,"mode":"auto","created_at":now,"updated_at":now})
        item = {"id": 123, "url": "https://www.vinted.fr/items/123", "title":"Nike", "brand":"Nike", "size":"M", "condition":"Bon", "price":30.0, "currency":"EUR"}
        j1 = enqueue_purchase(con, client_id="c1", rule={"id":"r1"}, item=item)
        j2 = enqueue_purchase(con, client_id="c1", rule={"id":"r1"}, item=item)
        self.assertIsNotNone(j1)
        self.assertIsNone(j2)
        n = con.execute("SELECT COUNT(*) FROM purchase_jobs WHERE client_id='c1'").fetchone()[0]
        self.assertEqual(n, 1)

    def test_spending_limits(self):
        con = make_con()
        now = datetime.now(timezone.utc)
        now_s = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        insert(con, "purchase_clients", {"id":"c1","name":"C1","default_shipping_mode":None,"proxy_url":None,"daily_limit_eur":50,"weekly_limit_eur":100,"monthly_limit_eur":200,"per_purchase_limit_eur":40,"kill_switch":0,"consent_accepted_at":now_s,"consent_text_version":"v1","session_state":None,"session_updated_at":None,"created_at":now_s,"updated_at":now_s})
        # existing spend 30 EUR today
        insert(con, "purchase_spend", {"id":"s1","job_id":"j1","client_id":"c1","rule_id":"r1","amount_eur":30.0,"spent_at":now_s,"created_at":now_s})
        ok, reason = check_limits(con, {"id":"c1","daily_limit_eur":50,"weekly_limit_eur":100,"monthly_limit_eur":200,"per_purchase_limit_eur":40}, 15.0, now)
        self.assertTrue(ok)
        ok2, reason2 = check_limits(con, {"id":"c1","daily_limit_eur":50,"weekly_limit_eur":100,"monthly_limit_eur":200,"per_purchase_limit_eur":40}, 25.0, now)
        self.assertFalse(ok2)
        self.assertEqual(reason2, "plafond_journalier_depasse")
        ok3, reason3 = check_limits(con, {"id":"c1","daily_limit_eur":100,"weekly_limit_eur":100,"monthly_limit_eur":200,"per_purchase_limit_eur":20}, 25.0, now)
        self.assertFalse(ok3)
        self.assertEqual(reason3, "plafond_par_achat_depasse")

    def test_idempotence_payment_started_not_retried(self):
        # Simulates worker guard: if payment_started_at is set, we must not resubmit.
        job = {"payment_started_at": "2026-01-01T00:00:00Z", "attempt": 1, "max_attempts": 2}
        should_retry = (not job.get("payment_started_at")) and job["attempt"] < job["max_attempts"]
        self.assertFalse(should_retry)

    def test_crypto_roundtrip(self):
        os.environ["PURCHASE_ENCRYPTION_KEY"] = __import__("base64").b64encode(b"0123456789abcdef0123456789abcdef").decode()
        payload = {"cookies":[{"name":"a","value":"b"}], "origins":[]}
        blob = encrypt_json(payload)
        out = decrypt_json(blob)
        self.assertEqual(out, payload)


if __name__ == "__main__":
    unittest.main()

