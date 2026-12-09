import html
import json
from urllib.parse import quote
from purchase.db import fetch_all, fetch_one
from purchase.limits import spend_snapshot


def esc(x):
    return html.escape(str(x)) if x is not None else ""


def eur(x):
    if x is None:
        return "—"
    try:
        return f"{float(x):.2f} €".replace(".", ",")
    except Exception:
        return esc(x)


def page_purchase(con, cfg):
    clients = fetch_all(con, "SELECT * FROM purchase_clients ORDER BY created_at DESC")
    rules = fetch_all(con, "SELECT r.*, c.name AS client_name FROM purchase_rules r JOIN purchase_clients c ON c.id=r.client_id ORDER BY r.created_at DESC LIMIT 200")
    jobs = fetch_all(con, "SELECT j.*, c.name AS client_name, r.name AS rule_name FROM purchase_jobs j JOIN purchase_clients c ON c.id=j.client_id JOIN purchase_rules r ON r.id=j.rule_id ORDER BY j.created_at DESC LIMIT 100")
    audit = fetch_all(con, "SELECT a.*, c.name AS client_name FROM purchase_audit a LEFT JOIN purchase_clients c ON c.id=a.client_id ORDER BY a.created_at DESC LIMIT 100")
    counts = {}
    for r in con.execute("SELECT status, COUNT(*) n FROM purchase_jobs GROUP BY status"):
        counts[r["status"]] = r["n"]

    client_opts = "".join(f'<option value="{esc(c["id"])}">{esc(c["name"])}</option>' for c in clients)
    rows_clients = []
    for c in clients:
        snap = spend_snapshot(con, c)
        rows_clients.append(
            f"<tr><td><b>{esc(c['name'])}</b><div class='sub'>{esc(c['id'])}</div></td>"
            f"<td>{'oui' if c.get('consent_accepted_at') else 'non'}</td>"
            f"<td>{'oui' if c.get('session_state') else 'non'}</td>"
            f"<td>{'ON' if c.get('kill_switch') else 'off'}</td>"
            f"<td>{eur(snap['daily_spent_eur'])} / {eur(snap['daily_limit_eur'])}<br><span class='sub'>sem. {eur(snap['weekly_spent_eur'])} / {eur(snap['weekly_limit_eur'])} · mois {eur(snap['monthly_spent_eur'])} / {eur(snap['monthly_limit_eur'])}</span></td>"
            f"<td>{esc(c.get('default_shipping_mode') or '—')}</td>"
            f"<td>{esc(c.get('proxy_url') or '—')}</td>"
            f"<td><button class='btn' onclick=\"toggleKill('{esc(c['id'])}', {0 if c.get('kill_switch') else 1})\">{'Désactiver KS' if c.get('kill_switch') else 'Kill switch'}</button></td></tr>"
        )
    rows_rules = []
    for r in rules:
        rows_rules.append(
            f"<tr><td>{esc(r['client_name'])}</td><td><b>{esc(r['name'])}</b><div class='sub'>{esc(r['id'])}</div></td>"
            f"<td>{'actif' if r['active'] else 'inactif'}</td><td>{esc(r.get('keywords') or '—')}</td><td>{esc(r.get('brand') or '—')}</td>"
            f"<td>{esc(r.get('size') or '—')}</td><td>{esc(r.get('condition') or '—')}</td><td>{eur(r.get('max_price_eur'))}</td>"
            f"<td>{int(r.get('purchased_quantity') or 0)}/{int(r.get('max_quantity') or 0)}</td><td>{esc(r.get('mode') or 'auto')}</td>"
            f"<td><button class='btn' onclick=\"toggleRule('{esc(r['id'])}', {0 if r.get('active') else 1})\">{'Désactiver' if r.get('active') else 'Activer'}</button></td></tr>"
        )
    rows_jobs = []
    for j in jobs:
        confirm = ""
        if j["status"] == "awaiting_manual_confirmation":
            confirm = f" <button class='btn' onclick=\"confirmJob('{esc(j['id'])}')\">Confirmer</button>"
        rows_jobs.append(
            f"<tr><td>{esc(j['created_at'])}</td><td>{esc(j['client_name'])}</td><td>{esc(j['rule_name'])}</td>"
            f"<td><a class='lk' href='{esc(j.get('item_url') or '#')}' target='_blank' rel='noopener'>{esc((j.get('title') or str(j.get('item_id')))[:60])}</a></td>"
            f"<td>{eur(j.get('price_eur'))}</td><td>{esc(j['status'])}{confirm}</td><td>{esc(j.get('error_code') or '')}</td><td>{esc((j.get('error_message') or '')[:120])}</td></tr>"
        )
    rows_audit = []
    for a in audit:
        rows_audit.append(
            f"<tr><td>{esc(a['created_at'])}</td><td>{esc(a.get('client_name') or a.get('client_id') or '—')}</td><td>{esc(a.get('status') or '')}</td>"
            f"<td>{esc(str(a.get('item_id') or ''))}</td><td>{eur(a.get('price_eur'))}</td><td>{esc((a.get('reason') or '')[:160])}</td></tr>"
        )

    def opt(v, l):
        return f'<option value="{v}">{l}</option>'

    return f"""
<div class="top"><div><h1>Achat automatique</h1>
<p class="sub">Règles, files, plafonds, kill switch, consentement et audit. Paiement uniquement via le moyen déjà enregistré sur Vinted.</p></div>
<div style="display:flex;gap:8px;flex-wrap:wrap">
  <button class="btn {'pri' if not cfg.get('purchase_global_kill_switch') else 'dan'}" onclick="toggleGlobalKS({ 'false' if cfg.get('purchase_global_kill_switch') else 'true' })">{'Activer kill switch global' if not cfg.get('purchase_global_kill_switch') else 'Désactiver kill switch global'}</button>
  <button class="btn" onclick="location.reload()">Rafraîchir</button>
</div></div>
<div class="warn">L'achat automatique utilise la session Vinted du client (cookies chiffrés AES-256-GCM en base). Aucune carte bancaire n'est collectée ni stockée. Le flux s'arrête sur captcha/challenge, session expirée, plafond atteint, ou kill switch.</div>
<div class="kpis">
  <div class="kpi"><span>Clients</span><b>{len(clients)}</b></div>
  <div class="kpi"><span>Règles</span><b>{len(rules)}</b></div>
  <div class="kpi"><span>Jobs en file</span><b>{counts.get('queued',0)}</b></div>
  <div class="kpi"><span>Action requise</span><b>{counts.get('action_requise',0) + counts.get('awaiting_manual_confirmation',0)}</b></div>
  <div class="kpi hl"><span>Achats payés</span><b>{counts.get('paid',0)}</b></div>
  <div class="kpi"><span>Kill switch global</span><b>{'ON' if cfg.get('purchase_global_kill_switch') else 'off'}</b></div>
</div>

<div class="two">
  <div class="card form">
    <h2>Créer un client</h2>
    <p class="h2s">Plafonds EUR, proxy optionnel, mode livraison par défaut.</p>
    <label>Nom</label><input id="c_name" placeholder="Client A">
    <div class="filter-form-grid">
      <div><label>Plafond par achat (€)</label><input id="c_per" type="number" step="0.01" value="50"></div>
      <div><label>Plafond journalier (€)</label><input id="c_day" type="number" step="0.01" value="100"></div>
      <div><label>Plafond hebdo (€)</label><input id="c_week" type="number" step="0.01" value="300"></div>
      <div><label>Plafond mensuel (€)</label><input id="c_month" type="number" step="0.01" value="800"></div>
    </div>
    <label>Mode livraison par défaut</label><input id="c_ship" placeholder="Mondial Relay / Colissimo / ...">
    <label>Proxy résidentiel (optionnel)</label><input id="c_proxy" placeholder="http://user:pass@host:port">
    <button class="btn pri" onclick="createClient()">Créer le client</button>
  </div>

  <div class="card form">
    <h2>Consentement & session Vinted</h2>
    <p class="h2s">Le consentement explicite est obligatoire avant activation. La session est un storage_state Playwright (cookies) chiffré en base.</p>
    <label>Client</label><select id="s_client">{client_opts or '<option value="">Aucun client</option>'}</select>
    <label><input type="checkbox" id="s_consent"> J'accepte l'activation de l'achat automatique pour ce client et la clause de responsabilité (le client reste responsable des achats effectués avec son compte Vinted).</label>
    <div style="display:flex;gap:8px;margin:10px 0"><button class="btn" onclick="saveConsent()">Enregistrer le consentement</button></div>
    <label>Session Playwright storage_state (JSON)</label>
    <textarea id="s_state" rows="8" style="width:100%;background:#0f1218;color:var(--ink);border:1px solid #303642;border-radius:10px;padding:10px;font:12px ui-monospace,Menlo,monospace" placeholder='{{"cookies":[...],"origins":[]}}'></textarea>
    <div style="display:flex;gap:8px;margin-top:10px"><button class="btn pri" onclick="saveSession()">Importer la session chiffrée</button></div>
  </div>
</div>

<div class="card form">
  <h2>Créer une règle d'achat</h2>
  <p class="h2s">Déclenchée sur les nouvelles annonces détectées par le flux. Anti-doublon par client+annonce.</p>
  <div class="filter-form-grid">
    <div><label>Client</label><select id="r_client">{client_opts or '<option value="">Aucun client</option>'}</select></div>
    <div><label>Nom de règle</label><input id="r_name" placeholder="Carhartt M <= 45€"></div>
    <div><label>Mots-clés (virgules)</label><input id="r_keywords" placeholder="carhartt, detroit"></div>
    <div><label>Marque</label><input id="r_brand" placeholder="Carhartt"></div>
    <div><label>Taille</label><input id="r_size" placeholder="M"></div>
    <div><label>État</label><input id="r_condition" placeholder="Très bon état"></div>
    <div><label>Catégorie</label><input id="r_category" placeholder="vestes"></div>
    <div><label>Prix max EUR</label><input id="r_price" type="number" step="0.01" placeholder="45"></div>
    <div><label>Quantité max</label><input id="r_qty" type="number" step="1" value="1"></div>
    <div><label>Pays vendeur</label><input id="r_country" placeholder="fr"></div>
    <div><label>Note vendeur min</label><input id="r_rating" type="number" step="0.1" placeholder="4.5"></div>
    <div><label>Mode</label><select id="r_mode"><option value="auto">auto</option><option value="manual">manual (confirmation avant paiement)</option><option value="dry_run">dry-run (sans paiement final)</option></select></div>
  </div>
  <button class="btn pri" onclick="createRule()">Créer la règle</button>
</div>

<div class="card">
  <h2>Clients & plafonds</h2>
  <div class="filter-table"><table><thead><tr><th>Client</th><th>Consentement</th><th>Session</th><th>Kill switch</th><th>Dépenses / plafonds</th><th>Livraison</th><th>Proxy</th><th></th></tr></thead>
  <tbody>{''.join(rows_clients) or '<tr><td colspan="8" class="empty">Aucun client.</td></tr>'}</tbody></table></div>
</div>

<div class="card">
  <h2>Règles d'achat</h2>
  <div class="filter-table"><table><thead><tr><th>Client</th><th>Règle</th><th>Statut</th><th>Mots-clés</th><th>Marque</th><th>Taille</th><th>État</th><th>Prix max</th><th>Qté</th><th>Mode</th><th></th></tr></thead>
  <tbody>{''.join(rows_rules) or '<tr><td colspan="11" class="empty">Aucune règle.</td></tr>'}</tbody></table></div>
</div>

<div class="card">
  <h2>Historique des jobs</h2>
  <div class="filter-table"><table><thead><tr><th>Date</th><th>Client</th><th>Règle</th><th>Annonce</th><th>Prix</th><th>Statut</th><th>Code</th><th>Détail</th></tr></thead>
  <tbody>{''.join(rows_jobs) or '<tr><td colspan="8" class="empty">Aucun job.</td></tr>'}</tbody></table></div>
</div>

<div class="card">
  <h2>Journal d'audit</h2>
  <div class="filter-table"><table><thead><tr><th>Date</th><th>Client</th><th>Statut</th><th>Annonce</th><th>Prix</th><th>Raison</th></tr></thead>
  <tbody>{''.join(rows_audit) or '<tr><td colspan="6" class="empty">Aucun audit.</td></tr>'}</tbody></table></div>
</div>

<script>
async function post(url, body) {{
  const r = await fetch(url, {{method:'POST', headers:{{'Content-Type':'application/json'}}, body: JSON.stringify(body||{{}})}});
  const t = await r.text(); let j; try{{j=JSON.parse(t)}}catch(_){{j={{raw:t}}}}
  if(!r.ok) throw new Error(j.error || t || ('HTTP '+r.status));
  return j;
}}
async function createClient() {{
  try {{
    await post('/api/purchase/clients', {{
      name: document.getElementById('c_name').value,
      per_purchase_limit_eur: parseFloat(document.getElementById('c_per').value||'0'),
      daily_limit_eur: parseFloat(document.getElementById('c_day').value||'0'),
      weekly_limit_eur: parseFloat(document.getElementById('c_week').value||'0'),
      monthly_limit_eur: parseFloat(document.getElementById('c_month').value||'0'),
      default_shipping_mode: document.getElementById('c_ship').value,
      proxy_url: document.getElementById('c_proxy').value
    }});
    location.reload();
  }} catch(e) {{ alert(e.message); }}
}}
async function saveConsent() {{
  const id = document.getElementById('s_client').value; if(!id) return alert('Client requis');
  if(!document.getElementById('s_consent').checked) return alert('Consentement requis');
  try {{ await post(`/api/purchase/clients/${{id}}/consent`, {{accepted:true, version:'v1'}}); location.reload(); }} catch(e) {{ alert(e.message); }}
}}
async function saveSession() {{
  const id = document.getElementById('s_client').value; if(!id) return alert('Client requis');
  let st = document.getElementById('s_state').value;
  try {{ st = JSON.parse(st); }} catch(e) {{ return alert('JSON session invalide'); }}
  try {{ await post(`/api/purchase/clients/${{id}}/session`, {{storage_state: st}}); location.reload(); }} catch(e) {{ alert(e.message); }}
}}
async function createRule() {{
  const client_id = document.getElementById('r_client').value; if(!client_id) return alert('Client requis');
  try {{
    await post(`/api/purchase/clients/${{client_id}}/rules`, {{
      name: document.getElementById('r_name').value,
      keywords: document.getElementById('r_keywords').value,
      brand: document.getElementById('r_brand').value,
      size: document.getElementById('r_size').value,
      condition: document.getElementById('r_condition').value,
      category: document.getElementById('r_category').value,
      max_price_eur: parseFloat(document.getElementById('r_price').value||'0'),
      max_quantity: parseInt(document.getElementById('r_qty').value||'1'),
      seller_country: document.getElementById('r_country').value,
      min_seller_rating: document.getElementById('r_rating').value ? parseFloat(document.getElementById('r_rating').value) : null,
      mode: document.getElementById('r_mode').value,
      active: true
    }});
    location.reload();
  }} catch(e) {{ alert(e.message); }}
}}
async function toggleKill(id, enabled) {{ try {{ await post(`/api/purchase/clients/${{id}}/kill-switch`, {{enabled: !!enabled}}); location.reload(); }} catch(e) {{ alert(e.message); }} }}
async function toggleGlobalKS(enabled) {{ try {{ await post('/api/purchase/kill-switch', {{enabled: !!enabled}}); location.reload(); }} catch(e) {{ alert(e.message); }} }}
async function toggleRule(id, active) {{ try {{ await post(`/api/purchase/rules/${{id}}/toggle`, {{active: !!active}}); location.reload(); }} catch(e) {{ alert(e.message); }} }}
async function confirmJob(id) {{
  const token = prompt('Token de confirmation (voir notification/audit):');
  if(!token) return;
  try {{ await post(`/api/purchase/jobs/${{id}}/confirm?token=${{encodeURIComponent(token)}}`, {{token}}); location.reload(); }} catch(e) {{ alert(e.message); }}
}}
</script>
"""
