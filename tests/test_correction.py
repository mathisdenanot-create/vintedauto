import base64
import io
import json
import os
import sqlite3
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from purchase import api, connect, db, security, service, worker, queue
from ui_achat import page_purchase
from ui_settings import page_settings

PASSWORD = 'a-long-local-test-secret-12345'
AUTH = 'Basic '+base64.b64encode(('admin:'+PASSWORD).encode()).decode()


class Handler:
    def __init__(self, payload=None, auth=AUTH, origin='http://localhost:8765', host='localhost:8765', raw=None, peer='127.0.0.1'):
        data = raw if raw is not None else json.dumps(payload or {}).encode()
        self.headers={'Host':host,'Authorization':auth,'Origin':origin,'Content-Length':str(len(data)),'Content-Type':'application/json'}
        self.server=SimpleNamespace(server_address=('127.0.0.1',8765)); self.client_address=(peer,1)
        self.rfile=io.BytesIO(data); self.response=None
    def send_json(self,d,code=200): self.response=(code,d)


class CorrectionTests(unittest.TestCase):
    def setUp(self):
        self.env=patch.dict(os.environ,{'VINTED_LOCAL_PASSWORD':PASSWORD}); self.env.start(); self.addCleanup(self.env.stop)
        self.con=sqlite3.connect(':memory:'); self.con.row_factory=sqlite3.Row; db.migrate_purchase(self.con); self.addCleanup(self.con.close)
    def call(self,path,method='GET',payload=None,**kw):
        h=Handler(payload,**kw); self.assertTrue(api.handle_purchase_api(h,self.con,lambda s:None,method,'/api/purchase/'+path)); return h.response
    def profile(self,name='Test'):
        code,d=self.call('clients','POST',{'name':name}); self.assertEqual(code,201); return d['id']
    def rule(self,cid,mode='manual'):
        code,d=self.call('rules','POST',{'client_id':cid,'name':'Nike','keywords':'nike','max_price_eur':'35.00','mode':mode}); self.assertEqual(code,201); return d['id']
    def item(self,**kw):
        return {'url':'https://www.vinted.fr/items/123-nike','title':'Nike veste','brand':'Nike','price':'30.00',**kw}
    def test_auth_required(self): self.assertEqual(self.call('status',auth='')[0],401)
    def test_password_wrong(self): self.assertEqual(self.call('status',auth='Basic YWRtaW46YmFk')[0],401)
    def test_external_peer(self): self.assertEqual(self.call('status',peer='192.0.2.1')[0],401)
    def test_host_prefix_rejected(self): self.assertEqual(self.call('status',host='localhost.evil.test:8765')[0],401)
    def test_origin_exact(self): self.assertEqual(self.call('clients','POST',{'name':'A'},origin='http://localhost.evil.test:8765')[0],403)
    def test_missing_origin(self): self.assertEqual(self.call('clients','POST',{'name':'A'},origin='')[0],403)
    def test_manual_not_linked(self):
        code,d=self.call('connect/status'); self.assertEqual(code,200); self.assertFalse(d['linked']); self.assertNotIn('storage_state',d); self.assertEqual(d['url'],connect.VINTED_URL)
    def test_no_session_endpoint(self): self.assertEqual(self.call('connect/start','POST',{'client_id':'x'})[0],410)
    def test_no_payment_endpoint(self): self.assertEqual(self.call('jobs/x/confirm','POST',{})[0],410)
    def test_no_cookie_import(self): self.assertEqual(self.call('clients/x/session','POST',{})[0],410)
    def test_no_token_exposure(self):
        cid=self.profile(); self.con.execute('UPDATE purchase_clients SET api_token=?,session_state=?,proxy_url=? WHERE id=?',('secret','cookie','proxy',cid)); self.con.commit()
        for p in ('status','clients','connect/status','jobs','rules'):
            serialized=json.dumps(self.call(p)[1]); self.assertNotIn('secret',serialized); self.assertNotIn('cookie',serialized); self.assertNotIn('proxy',serialized)
    def test_reject_auto_mode(self):
        cid=self.profile(); self.assertEqual(self.call('rules','POST',{'client_id':cid,'name':'X','max_price_eur':20,'mode':'auto'})[0],400)
    def test_invalid_money(self):
        for x in ('NaN','Infinity','-1','1.001',True,'1e1000'):
            with self.subTest(x=x): self.assertEqual(self.call('clients','POST',{'name':'A','daily_limit_eur':x})[0],400)
    def test_json_invalid(self): self.assertEqual(self.call('clients','POST',raw=b'{broken')[0],400)
    def test_body_limit(self): self.assertEqual(self.call('clients','POST',raw=b'x'*17000)[0],400)
    def test_link_allowlist(self):
        for u in ('http://www.vinted.fr/items/1','https://vinted.fr.evil.test/items/1','https://www.vinted.fr@evil.test/items/1','https://www.vinted.fr:443/items/1','javascript:alert(1)','https://www.vinted.fr/items/1\\bad'):
            with self.subTest(url=u):
                with self.assertRaises(ValueError): connect.item_link(u)
        self.assertEqual(connect.item_link('https://www.vinted.fr/items/1?a=b#c'),'https://www.vinted.fr/items/1')
    def test_local_rule_and_duplicate(self):
        cid=self.profile(); self.rule(cid)
        c,d=self.call('opportunities','POST',self.item()); self.assertEqual(c,201); self.assertEqual(len(d['created']),1)
        self.assertEqual(self.call('opportunities','POST',self.item())[1]['created'],[])
        row=db.fetch_one(self.con,'SELECT * FROM purchase_jobs'); self.assertEqual(row['status'],'awaiting_user'); self.assertIsNone(row['payment_started_at']); self.assertIsNone(row['payment_confirmed_at'])
        self.assertEqual(db.fetch_all(self.con,'SELECT * FROM purchase_spend'),[])
    def test_high_price_no_alert(self):
        self.rule(self.profile()); self.assertEqual(self.call('opportunities','POST',self.item(price='40.00'))[1]['created'],[])
    def test_dry_run_no_payment(self):
        self.rule(self.profile(),'dry_run'); self.call('opportunities','POST',self.item()); self.assertEqual(db.fetch_one(self.con,'SELECT status FROM purchase_jobs')['status'],'dry_run_ok')
    def test_profile_disabled(self):
        cid=self.profile(); self.rule(cid); self.call('disable-profile','POST',{'id':cid}); self.assertEqual(self.call('opportunities','POST',self.item())[1]['created'],[])
    def test_dismiss_no_financial_change(self):
        self.rule(self.profile()); jid=self.call('opportunities','POST',self.item())[1]['created'][0]; self.assertEqual(self.call('dismiss-job','POST',{'id':jid})[0],201); self.assertEqual(db.fetch_one(self.con,'SELECT status FROM purchase_jobs')['status'],'dismissed')
    def test_xss(self):
        self.profile('<script>alert(1)</script>'); self.assertIn('&lt;script&gt;',page_purchase(self.con,{})); self.assertNotIn('<script>alert(1)</script>',page_purchase(self.con,{})); self.assertIn('noopener noreferrer',page_settings(self.con,{}))
    def test_no_automatic_claim(self): self.assertIsNone(queue.claim_next_job(self.con,'test')); self.assertEqual(service.on_new_item(self.con,lambda x:None,{}),[])
    def test_uncertain_job_not_retried(self):
        self.rule(self.profile()); jid=self.call('opportunities','POST',self.item())[1]['created'][0]
        self.con.execute("UPDATE purchase_jobs SET status='running',payment_started_at=? WHERE id=?",(db.now_iso(),jid)); self.con.commit()
        worker.process_job(self.con,lambda s:None,{'id':jid}); self.assertEqual(db.fetch_one(self.con,'SELECT status FROM purchase_jobs')['status'],'payment_uncertain')
    def test_dynamic_sql_identifiers(self):
        with self.assertRaises(ValueError): db.insert(self.con,'purchase_clients; DROP TABLE purchase_jobs',{'name':'a'})
        with self.assertRaises(ValueError): db.update(self.con,'purchase_clients','id; DELETE FROM purchase_jobs','a',{'name':'b'})
    def test_no_password_config(self):
        with patch.dict(os.environ,{'VINTED_LOCAL_PASSWORD':''}): self.assertFalse(security.authenticated(Handler()))

if __name__=='__main__': unittest.main()
