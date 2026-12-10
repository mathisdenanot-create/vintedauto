"""Idempotent local alert creation. No automatic job claim."""
import uuid
from .db import fetch_one, insert, now_iso
from .connect import item_link


def idempotency_key(client_id,item_id): return f'{client_id}:{int(item_id)}'


def enqueue_purchase(con,*,client_id,rule,item):
    item_id=int(item.get('id') or item.get('item_id'))
    key=idempotency_key(client_id,item_id)
    if fetch_one(con,'SELECT id FROM purchase_jobs WHERE idempotency_key=?',(key,)): return None
    job={'id':'pj_'+uuid.uuid4().hex,'client_id':client_id,'rule_id':rule['id'],'item_id':item_id,
         'item_url':item_link(item.get('url')),'price_eur':item.get('price'),'currency':'EUR',
         'status':'queued','idempotency_key':key,'created_at':now_iso(),'updated_at':now_iso()}
    for k in ('title','brand','size','condition','seller_country','seller_rating'): job[k]=item.get(k)
    # The unique constraint is final authority even if a concurrent caller saw no row.
    fields=list(job)
    cur=con.execute(f'INSERT INTO purchase_jobs ({", ".join(fields)}) VALUES ({", ".join("?" for _ in fields)}) ON CONFLICT(idempotency_key) DO NOTHING',[job[k] for k in fields])
    if cur.rowcount!=1: return None
    insert(con,'purchase_audit',{'id':'pa_'+uuid.uuid4().hex,'job_id':job['id'],'client_id':client_id,'rule_id':rule['id'],
           'item_id':item_id,'item_url':job['item_url'],'price_eur':job['price_eur'],'status':'alert_created','reason':'local_manual_input','created_at':now_iso()})
    return job


def claim_next_job(con,worker_id):
    return None
