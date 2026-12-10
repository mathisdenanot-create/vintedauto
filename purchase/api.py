"""Local operator API: manages alert profiles; never authenticates to Vinted or pays."""
import json
import re
import uuid
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit
from .security import authenticated, same_origin
from .db import fetch_all, fetch_one, insert, now_iso, update
from .connect import status, item_link
from .service import rule_matches_item
from .queue import enqueue_purchase


class BadInput(ValueError):
    pass


def text_field(d, key, required=False, limit=120):
    v = d.get(key, '')
    if not isinstance(v, str) or len(v) > limit or any(ord(c) < 32 for c in v):
        raise BadInput(key)
    v = v.strip()
    if required and not v: raise BadInput(key)
    return v or None


def cents(v, zero=True):
    try:
        if isinstance(v, bool) or len(str(v)) > 24: raise BadInput('montant')
        d = Decimal(str(v))
        if not d.is_finite() or d < (0 if zero else Decimal('.01')) or d > 100000 or d != d.quantize(Decimal('.01')):
            raise BadInput('montant')
        return int(d*100)
    except (InvalidOperation, ValueError, TypeError) as e:
        raise BadInput('montant') from e


def _body(h):
    if h.headers.get('Transfer-Encoding') or h.headers.get('Content-Type','').split(';')[0].strip().lower() != 'application/json':
        raise BadInput('json requis')
    try: n = int(h.headers.get('Content-Length', '0'))
    except ValueError as e: raise BadInput('taille') from e
    if not 0 < n <= 16384: raise BadInput('taille')
    try: data = json.loads(h.rfile.read(n).decode('utf-8'), parse_constant=lambda x: (_ for _ in ()).throw(BadInput('nombre invalide')))
    except (ValueError, UnicodeError) as e: raise BadInput('json invalide') from e
    if not isinstance(data, dict): raise BadInput('objet requis')
    return data


def _client_payload(d):
    return {'id':'cl_'+uuid.uuid4().hex, 'name':text_field(d,'name',True,80),
            'api_token':None,'proxy_url':None,'default_shipping_mode':None,
            **{k:cents(d.get(k,0))/100 for k in ('daily_limit_eur','weekly_limit_eur','monthly_limit_eur','per_purchase_limit_eur')},
            'kill_switch':0,'consent_accepted_at':None,'consent_text_version':None,'session_state':None,
            'session_updated_at':None,'created_at':now_iso(),'updated_at':now_iso()}


def _create_rule(con,d):
    client_id=text_field(d,'client_id',True)
    if not fetch_one(con,'SELECT id FROM purchase_clients WHERE id=?',(client_id,)): raise BadInput('profil inconnu')
    mode=d.get('mode','manual')
    if mode not in ('manual','dry_run'): raise BadInput('mode')
    qty=d.get('max_quantity',1)
    if type(qty) is not int or not 1<=qty<=1000: raise BadInput('quantité')
    rule={'id':'pr_'+uuid.uuid4().hex,'client_id':client_id,'name':text_field(d,'name',True,80),
          'active':1,'max_price_eur':cents(d.get('max_price_eur'),False)/100,'max_quantity':qty,
          'purchased_quantity':0,'min_seller_rating':None,'mode':mode,'created_at':now_iso(),'updated_at':now_iso()}
    for key in ('keywords','brand','size','condition','category','seller_country'): rule[key]=text_field(d,key)
    insert(con,'purchase_rules',rule)
    return rule


def _manual_item(con,d):
    try: url=item_link(d.get('url'))
    except ValueError as e: raise BadInput('url Vinted invalide') from e
    match=re.fullmatch(r'/items/(\d{1,15})(?:-[^/]+)?/?',urlsplit(url).path)
    if not match or int(match.group(1))<=0: raise BadInput('identifiant annonce')
    item={'id':int(match.group(1)),'url':url,'title':text_field(d,'title',True),
          'price':cents(d.get('price'),False)/100,'currency':'EUR'}
    for key in ('brand','size','condition','category','seller_country'): item[key]=text_field(d,key)
    # This is explicit local input, not a request to Vinted. Deduplication per profile/item.
    rules=fetch_all(con,'''SELECT r.* FROM purchase_rules r JOIN purchase_clients c ON c.id=r.client_id
                           WHERE r.active=1 AND c.kill_switch=0 ORDER BY r.created_at,r.id''')
    created=[]
    for rule in rules:
        if not rule_matches_item(rule,item): continue
        job=enqueue_purchase(con,client_id=rule['client_id'],rule=rule,item=item)
        if job:
            state='dry_run_ok' if rule['mode']=='dry_run' else 'awaiting_user'
            update(con,'purchase_jobs','id',job['id'],{'status':state,'updated_at':now_iso()})
            created.append(job['id'])
    return created


def handle_purchase_api(handler, con, log, method, path):
    p = urlsplit(path).path.rstrip('/')
    if not p.startswith('/api/purchase/'): return False
    def reply(data, code=200):
        handler.send_json(data, code); return True
    if not authenticated(handler): return reply({'error':'unauthorized'},401)
    if method=='GET':
        if p=='/api/purchase/connect/status': data=status()
        elif p=='/api/purchase/clients': data={'clients':fetch_all(con,'SELECT id,name,kill_switch,created_at FROM purchase_clients')}
        elif p=='/api/purchase/jobs': data={'jobs':fetch_all(con,'SELECT id,client_id,rule_id,item_id,title,status,price_eur,created_at FROM purchase_jobs ORDER BY created_at DESC LIMIT 200')}
        elif p=='/api/purchase/rules': data={'rules':fetch_all(con,'SELECT id,client_id,name,mode,active,max_price_eur FROM purchase_rules ORDER BY created_at DESC LIMIT 200')}
        elif p=='/api/purchase/status': data={'enabled':False,'mode':'manual_only','linked':False}
        else: return reply({'error':'not_found'},404)
        return reply(data)
    if method!='POST' or not same_origin(handler): return reply({'error':'forbidden'},403)
    if p not in ('/api/purchase/clients','/api/purchase/rules','/api/purchase/opportunities','/api/purchase/disable-profile','/api/purchase/dismiss-job'):
        return reply({'error':'manual_only','message':'Aucun achat automatique ni import de session.'},410)
    try:
        d=_body(handler)
        con.execute('BEGIN IMMEDIATE')
        if p=='/api/purchase/clients':
            c=_client_payload(d); insert(con,'purchase_clients',c); result={'id':c['id']}
        elif p=='/api/purchase/rules': result={'id':_create_rule(con,d)['id']}
        elif p=='/api/purchase/opportunities': result={'created':_manual_item(con,d)}
        elif p=='/api/purchase/disable-profile':
            cid=text_field(d,'id',True)
            if con.execute('UPDATE purchase_clients SET kill_switch=1,updated_at=? WHERE id=?',(now_iso(),cid)).rowcount!=1: raise BadInput('profil inconnu')
            con.execute("UPDATE purchase_jobs SET status='cancelled',updated_at=? WHERE client_id=? AND status IN ('queued','awaiting_user') AND payment_started_at IS NULL",(now_iso(),cid)); result={'ok':True}
        else:
            jid=text_field(d,'id',True)
            if con.execute("UPDATE purchase_jobs SET status='dismissed',updated_at=? WHERE id=? AND status='awaiting_user' AND payment_started_at IS NULL",(now_iso(),jid)).rowcount!=1: raise BadInput('alerte non disponible')
            result={'ok':True}
        con.commit(); return reply(result,201)
    except BadInput:
        con.rollback(); return reply({'error':'invalid_input'},400)
    except Exception:
        con.rollback(); log('[ACHAT] erreur API interne'); return reply({'error':'internal_error'},500)
