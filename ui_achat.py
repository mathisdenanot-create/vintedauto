import html
from purchase.db import fetch_all
from purchase.connect import item_link, VINTED_URL


def esc(value):
    return html.escape(str(value if value is not None else ''), quote=True)


def page_purchase(con, cfg):
    rows = []
    for j in fetch_all(con, 'SELECT id,title,item_url,status,price_eur FROM purchase_jobs ORDER BY created_at DESC LIMIT 100'):
        link = 'Lien invalide'
        try: link = f'<a href="{esc(item_link(j["item_url"]))}" target="_blank" rel="noopener noreferrer">Voir sur Vinted</a>'
        except ValueError: pass
        button = f'<button type="button" class="dismiss btn" data-id="{esc(j["id"])}">Ignorer</button>' if j['status']=='awaiting_user' else ''
        rows.append(f'<tr><td>{esc(j["title"])}</td><td>{esc(j["price_eur"])}</td><td>{esc(j["status"])}</td><td>{link} {button}</td></tr>')
    clients=fetch_all(con,'SELECT id,name,kill_switch FROM purchase_clients ORDER BY created_at DESC')
    opts=''.join(f'<option value="{esc(c["id"])}">{esc(c["name"])}</option>' for c in clients if not c['kill_switch'])
    profiles=''.join(f'<li>{esc(c["name"])} — {"désactivé" if c["kill_switch"] else "actif"}</li>' for c in clients)
    rules=''.join(f'<li>{esc(r["name"])} — {esc(r["mode"])} — {esc(r["max_price_eur"])} €</li>' for r in fetch_all(con,'SELECT name,mode,max_price_eur FROM purchase_rules ORDER BY created_at DESC LIMIT 100'))
    return f'''<div class="top"><h1>Achats et alertes — mode manuel</h1></div>
<div class="card"><p>Les historiques sont conservés pour consultation. Les anciens états de paiement ne sont pas une preuve d'achat. Vérifiez le montant final et confirmez vous-même sur Vinted. Aucun budget n'est débité ou garanti par ce logiciel.</p>
<a class="btn pri" href="{VINTED_URL}" target="_blank" rel="noopener noreferrer">Ouvrir Vinted</a></div>
<div class="card"><h2>Profils locaux</h2><ul>{profiles}</ul>
<form id="profile"><label>Nom <input name="name" maxlength="80" required></label><button class="btn">Créer le profil</button></form></div>
<div class="card"><h2>Règles d'alerte</h2><ul>{rules}</ul>
<form id="rule"><label>Profil <select name="client_id" required>{opts}</select></label>
<label>Nom <input name="name" maxlength="80" required></label><label>Mots-clés <input name="keywords" maxlength="120"></label>
<label>Marque <input name="brand" maxlength="120"></label><label>Taille <input name="size" maxlength="120"></label>
<label>Prix article maximal (€) <input name="max_price_eur" type="number" min="0.01" max="100000" step="0.01" required></label>
<label>Mode <select name="mode"><option value="manual">Alerte manuelle</option><option value="dry_run">Simulation</option></select></label><button class="btn">Créer la règle</button></form></div>
<div class="card"><h2>Saisir une annonce manuellement</h2><p>Aucun appel réseau n'est effectué par le serveur. Saisissez les informations que vous avez consultées sur Vinted.</p>
<form id="item"><label>Lien Vinted <input name="url" type="url" required></label><label>Titre <input name="title" maxlength="120" required></label>
<label>Marque <input name="brand" maxlength="120"></label><label>Taille <input name="size" maxlength="120"></label>
<label>Prix article (€) <input name="price" type="number" min="0.01" max="100000" step="0.01" required></label><button class="btn">Analyser les règles</button></form><p id="result" role="status"></p></div>
<div class="card"><h2>Historique local</h2><table><thead><tr><th>Article</th><th>Prix indicatif (€)</th><th>État</th><th>Action</th></tr></thead><tbody>{''.join(rows)}</tbody></table></div>
<script>
async function manualPost(route, data) {{
 const r=await fetch('/api/purchase/'+route,{{method:'POST',headers:{{'Content-Type':'application/json'}},body:JSON.stringify(data)}});
 if(!r.ok) throw Error('Requête refusée ('+r.status+')'); return await r.json();
}}
for(const [id,route] of [['profile','clients'],['rule','rules'],['item','opportunities']]) {{
 document.getElementById(id).addEventListener('submit',async e=>{{e.preventDefault();try{{
 const j=await manualPost(route,Object.fromEntries(new FormData(e.target)));
 if(id==='item'&&!j.created.length) document.getElementById('result').textContent='Aucune nouvelle correspondance.';
 else location.reload();
 }}catch(err){{document.getElementById('result').textContent=err.message;}}}});
}}
for(const el of document.querySelectorAll('.dismiss')) el.addEventListener('click',async()=>{{try{{await manualPost('dismiss-job',{{id:el.dataset.id}});location.reload();}}catch(e){{document.getElementById('result').textContent=e.message;}}}});
</script>'''
