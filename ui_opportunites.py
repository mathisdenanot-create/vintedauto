"""Page Opportunités : les marques d'abord, absentes de tes filtres, en cartes interactives.

Une marque peut venir de quatre sources, de la plus solide à la plus fragile :
  pepite       ventes vérifiées sur un échantillon suivi (pepites.py), offre mesurée
  collecte     ventes observées dans les annonces de tes filtres et de l'exploration
  observation  suivie par le moteur des pépites, pas encore assez d'annonces résolues
  signal       vue dans l'exploration publique : offre et favoris seulement, aucune vente mesurée
Une marque n'apparaît qu'une fois, sous sa source la plus solide.
"""
import html
import json
import math
from urllib.parse import quote

import pepites as P

SOURCES = {"pepite": ("Pépite", "Ventes vérifiées sur un échantillon suivi, offre mesurée sur Vinted"),
           "collecte": ("Vendue dans ta collecte", "Ventes observées dans les annonces collectées"),
           "observation": ("En observation", "Suivie : pas encore assez d'annonces vendues ou résolues pour conclure"),
           "signal": ("Signal", "Repérée dans l'exploration : offre et favoris, aucune vente mesurée")}


def esc(x):
    return html.escape(str(x)) if x is not None else ""


def _links(name, brand_id):
    if brand_id:
        return (f"/filters/new?discover={quote(name)}&brand_id={int(brand_id)}",
                f"https://www.vinted.fr/catalog?brand_ids[]={int(brand_id)}&order=newest_first")
    return (f"/filters/new?discover={quote(name)}",
            f"https://www.vinted.fr/catalog?search_text={quote(name)}&order=newest_first")


def rarity(supply, cfg):
    """0 = au plafond grand public, 1 = juste au-dessus du plancher. None si l'offre n'est pas mesurée."""
    if supply is None:
        return None
    lo = math.log1p(float(cfg.get("pepite_offre_min", 300)))
    hi = math.log1p(float(cfg.get("pepite_offre_max", 15000)))
    return max(0.0, min(1.0, (hi - math.log1p(supply)) / (hi - lo))) if hi > lo else None


def unify(con, cfg, mine, big, pmin, rows, candidates, pep, pep_watch):
    """Liste unique de marques, sans celles de tes filtres, des grandes marques ni des trop bon marché."""
    supply = {r["key"]: r for r in con.execute("SELECT key, supply, supply_exact, brand_id FROM pep_brands")}
    out = {}

    def keep(name):
        key = P.norm(name)
        return key and key != "sans marque" and key not in big and name not in mine and key not in out

    for m in pep:
        if not keep(m["name"]):
            continue
        out[m["key"]] = {"name": m["name"], "source": "pepite", "score": m["score"], "demand": m["rate"],
                         "rate": m["rate"], "sold": m["sold7"], "observed": m["resolved"], "days": m["days"],
                         "price": m["price"], "price_low": m["price_low"], "price_high": m["price_high"],
                         "price_kind": "vendu" if m["price_reliable"] else None, "listed": m.get("listed"),
                         "supply": m["supply"], "supply_exact": m["supply_exact"], "favs": m["favs"],
                         "confidence": m["confidence"], "brand_id": m["brand_id"]}
    for r in rows:
        if r["kind"] != "marque" or not keep(r["name"]):
            continue
        key = P.norm(r["name"])
        s = supply.get(key)
        out[key] = {"name": r["name"], "source": "collecte", "score": r["score"], "demand": r["rate"],
                    "rate": r["rate"], "sold": r["sold"], "observed": r["total"], "days": r["days"],
                    "price": r["price"], "price_low": None, "price_high": None, "price_kind": "vendu",
                    "supply": s["supply"] if s else None, "supply_exact": bool(s["supply_exact"]) if s else True,
                    "favs": None, "confidence": min(100, round(100 * min(1, r["sold"] / 10))),
                    "brand_id": s["brand_id"] if s else None}
    for m in pep_watch:
        if not keep(m["name"]):
            continue
        if m.get("listed") is not None and m["listed"] < pmin:
            continue
        out[m["key"]] = {"name": m["name"], "source": "observation", "score": None, "demand": None,
                         "rate": m["rate"], "sold": m["sold"], "observed": m["resolved"], "days": m["days"],
                         "price": m.get("listed"), "price_low": None, "price_high": None,
                         "price_kind": "affiché" if m.get("listed") is not None else None,
                         "supply": m["supply"], "supply_exact": m["supply_exact"], "favs": m["favs"],
                         "confidence": m["confidence"], "brand_id": m["brand_id"], "needed": m["needed"],
                         "tracked": m["tracked"]}
    by_brand = {}
    for c in candidates:
        by_brand.setdefault(c["brand"], []).append(c)
    for name, cs in by_brand.items():
        if not keep(name):
            continue
        key = P.norm(name)
        s = supply.get(key)
        count = sum(c["count"] for c in cs)
        favs = sum(c["avg_favs"] * c["count"] for c in cs) / count if count else 0
        prices = sorted(c["price"] for c in cs if c["price"] is not None)
        out[key] = {"name": name, "source": "signal", "score": max(c["score"] for c in cs), "demand": None,
                    "rate": None, "sold": 0, "observed": count, "days": None,
                    "price": prices[len(prices) // 2] if prices else None, "price_low": None, "price_high": None,
                    "price_kind": "affiché", "supply": s["supply"] if s else None,
                    "supply_exact": bool(s["supply_exact"]) if s else True, "favs": favs,
                    "confidence": min(100, round(100 * min(1, count / 40))), "brand_id": s["brand_id"] if s else None,
                    "types": sorted({c["type"] for c in cs})}
    rank = {"pepite": 0, "collecte": 1, "observation": 2, "signal": 3}
    res = []
    for key, b in out.items():
        b["key"] = key
        b["rarity"] = rarity(b["supply"], cfg)
        b["create"], b["vinted"] = _links(b["name"], b["brand_id"])
        b["source_label"], b["source_help"] = SOURCES[b["source"]]
        res.append(b)
    res.sort(key=lambda b: (rank[b["source"]], -(b["score"] or 0), -(b["observed"] or 0)))
    return res


def render(cfg, brands, counts, pmin, include_big, secondary_html):
    data = json.dumps(brands, ensure_ascii=False, default=str).replace("</", "<\\/")
    n = {k: sum(1 for b in brands if b["source"] == k) for k in SOURCES}
    best = next((b for b in brands if b["source"] in ("pepite", "collecte")), None)
    toggle = ('<a class="lk" href="/opportunities">Masquer les grandes marques</a>' if include_big else
              '<a class="lk" href="/opportunities?grandes=1">Afficher aussi les grandes marques</a>')
    return f"""<div class="top"><div><h1>Opportunités</h1>
      <p class="sub">Marques <b>absentes de tes filtres</b>, un peu connues mais pas grand public, avec un prix médian
      d’au moins {pmin:.0f} €. {'Grandes marques incluses.' if include_big else 'Grandes marques exclues.'} {toggle}</p></div>
      <a class="btn" href="/filters/new">+ Créer un filtre</a></div>
    <div class="kpis opk">
      <button class="kpi op-k" data-src="pepite"><span>Pépites confirmées</span><b>{n['pepite']}</b><small>ventes vérifiées</small></button>
      <button class="kpi op-k" data-src="collecte"><span>Vendues dans ta collecte</span><b>{n['collecte']}</b><small>ventes observées</small></button>
      <button class="kpi op-k" data-src="observation"><span>En observation</span><b>{n['observation']}</b><small>mesure en cours</small></button>
      <button class="kpi op-k" data-src="signal"><span>Signaux</span><b>{n['signal']}</b><small>offre et favoris</small></button>
      <div class="kpi hl"><span>Meilleure marque</span><b>{esc(best['name']) if best else '—'}</b>
        <small>{(str(best['score']) + '/100 · ' + esc(best['source_label'])) if best else 'pas encore de mesure'}</small></div>
    </div>
    <div class="op-grid">
      <div class="card op-map"><h2>Demande × rareté</h2>
        <p class="h2s">À droite : plus rare sur Vinted. En haut : se vend mieux. Clique un point pour voir la marque.</p>
        <div id="opmap"></div>
        <div class="op-legend"><span class="lg pepite">Pépite</span><span class="lg collecte">Collecte</span>
          <span class="lg observation">Observation</span><span class="lg signal">Signal</span></div></div>
      <div class="card op-detail" id="opdetail"><p class="h2s">Choisis une marque (carte ou point) pour voir le détail.</p></div>
    </div>
    <div class="op-tools">
      <div class="tabs" role="tablist" id="optabs">
        <button data-f="all" aria-selected="true">Toutes <span>{len(brands)}</span></button>
        <button data-f="pepite" aria-selected="false">Pépites <span>{n['pepite']}</span></button>
        <button data-f="collecte" aria-selected="false">Collecte <span>{n['collecte']}</span></button>
        <button data-f="observation" aria-selected="false">Observation <span>{n['observation']}</span></button>
        <button data-f="signal" aria-selected="false">Signaux <span>{n['signal']}</span></button></div>
      <input id="opq" type="search" placeholder="Rechercher une marque…" aria-label="Rechercher une marque">
      <select id="opsort" aria-label="Trier"><option value="score">Meilleur score</option><option value="demand">Plus demandées</option>
        <option value="rarity">Plus rares</option><option value="price">Prix le plus haut</option><option value="speed">Vente la plus rapide</option></select>
      <label class="op-range">Prix médian ≥ <b id="oppv">{pmin:.0f} €</b>
        <input id="opp" type="range" min="{pmin:.0f}" max="200" step="5" value="{pmin:.0f}"></label>
    </div>
    <div class="op-cards" id="opcards"></div>
    <div class="empty" id="opempty" hidden>Aucune marque ne correspond. L’outil en cherche de nouvelles en continu :
      reviens plus tard ou élargis les critères.</div>
    <p class="foot">{esc(counts)}</p>
    {secondary_html}
<script>window.OP_DATA={data};</script><script>{JS}</script>"""


JS = r"""(()=>{
const D=window.OP_DATA||[],$=s=>document.querySelector(s),$$=s=>[...document.querySelectorAll(s)];
const e=s=>(s??'').toString().replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'})[c]);
const eur=x=>x==null?'—':Math.round(x).toLocaleString('fr-FR')+' €';
const pct=x=>x==null?'—':Math.round(x*100)+' %';
const days=x=>x==null?'—':(x<1?Math.max(1,Math.round(x*24))+' h':(Math.round(x*10)/10).toString().replace('.',',')+' j');
const num=x=>x==null?'—':Math.round(x).toLocaleString('fr-FR');
let F='all',Q='',S='score',PMIN=+($('#opp')?.value||0),SEL=null;
function visible(){return D.filter(b=>(F==='all'||b.source===F)&&(!Q||b.name.toLowerCase().includes(Q))
  &&(b.price==null||b.price>=PMIN)).sort((a,c)=>{
  const k={score:x=>x.score??-1,demand:x=>x.demand??x.rate??-1,rarity:x=>x.rarity??-1,price:x=>x.price??-1,speed:x=>x.days==null?-1e9:-x.days}[S];
  return k(c)-k(a);});}
function ring(v,cls){const r=22,C=2*Math.PI*r,f=v==null?0:Math.max(0,Math.min(1,v/100));
  return `<svg class="ring ${cls}" viewBox="0 0 56 56" aria-hidden="true"><circle cx="28" cy="28" r="${r}" class="rb"/>
  <circle cx="28" cy="28" r="${r}" class="rf" stroke-dasharray="${C*f} ${C}" transform="rotate(-90 28 28)"/>
  <text x="28" y="32" text-anchor="middle">${v==null?'…':v}</text></svg>`;}
function bar(v,label,val){const w=v==null?0:Math.max(3,Math.min(100,v*100));
  return `<div class="ob"><span>${label}</span><i><b style="width:${w}%"></b></i><em>${val}</em></div>`;}
function card(b){
  const price=b.price==null?'prix non fiable':`${eur(b.price)}<small>${b.price_kind==='affiché'?' affiché':' vendu'}</small>`;
  const extra=b.source==='observation'?`<div class="onote">Encore ${b.needed} annonce(s) à suivre jusqu’au bout avant de conclure</div>`:
    b.source==='signal'?`<div class="onote">${e((b.types||[]).join(', '))} · aucune vente mesurée</div>`:'';
  return `<article class="ocard ${b.source}${SEL===b.key?' sel':''}" data-k="${e(b.key)}" tabindex="0">
   <header><div><h3>${e(b.name)}</h3><span class="osrc ${b.source}" title="${e(b.source_help)}">${e(b.source_label)}</span></div>
   ${ring(b.score,b.source)}</header>
   ${bar(b.rate,'Vendues &lt; 7 j',b.rate==null?'—':pct(b.rate))}
   ${bar(b.rarity,'Rareté',b.supply==null?'offre ?':num(b.supply)+(b.supply_exact?'':' ≈')+' ann.')}
   <div class="ostats"><div><b>${price}</b><span>prix médian</span></div><div><b>${days(b.days)}</b><span>délai de vente</span></div>
   <div><b>${b.favs==null?'—':String(Math.round(b.favs*10)/10).replace('.',',')}</b><span>favoris / annonce</span></div></div>
   ${extra}
   <footer><a class="btn pri" href="${e(b.create)}">Créer le filtre</a><a class="btn" href="${e(b.vinted)}" target="_blank" rel="noopener">Vinted ↗</a></footer>
  </article>`;}
function map(list){
  const W=560,H=300,P=34,pts=list.filter(b=>b.rarity!=null&&(b.demand!=null||b.rate!=null));
  const x=v=>P+v*(W-2*P),y=v=>H-P-v*(H-2*P);
  let g=`<svg viewBox="0 0 ${W} ${H}" class="opsvg" role="img" aria-label="Demande selon la rareté">
   <rect x="${x(.5)}" y="${P}" width="${W-P-x(.5)}" height="${y(.5)-P}" class="zone"/>
   <text x="${W-P-6}" y="${P+16}" text-anchor="end" class="zt">rares et demandées</text>
   <line x1="${P}" y1="${H-P}" x2="${W-P}" y2="${H-P}" class="ax"/><line x1="${P}" y1="${P}" x2="${P}" y2="${H-P}" class="ax"/>
   <text x="${W/2}" y="${H-8}" text-anchor="middle" class="at">rareté →</text>
   <text x="12" y="${H/2}" text-anchor="middle" class="at" transform="rotate(-90 12 ${H/2})">demande →</text>`;
  for(const b of pts){const d=b.demand??b.rate,r=4+(b.confidence||0)/25;
   g+=`<g class="pt ${b.source}${SEL===b.key?' sel':''}" data-k="${e(b.key)}" tabindex="0"><circle cx="${x(b.rarity)}" cy="${y(d)}" r="${r}"/>
   <title>${e(b.name)} · ${pct(d)} vendues < 7 j · ${num(b.supply)} annonces</title></g>`;}
  if(!pts.length)g+=`<text x="${W/2}" y="${H/2}" text-anchor="middle" class="at">Aucune marque mesurée pour l’instant</text>`;
  return g+'</svg>';}
function detail(b){const el=$('#opdetail');if(!b){el.innerHTML='<p class="h2s">Choisis une marque (carte ou point) pour voir le détail.</p>';return;}
  const range=(b.price_low!=null&&b.price_high!=null)?`<div class="orange"><span>${eur(b.price_low)}</span><i><b></b></i><span>${eur(b.price_high)}</span></div>
   <p class="h2s">Fourchette des prix de vente (moitié centrale des ventes)</p>`:'';
  el.innerHTML=`<div class="odh"><h2>${e(b.name)}</h2><span class="osrc ${b.source}">${e(b.source_label)}</span></div>
   <p class="h2s">${e(b.source_help)}.</p>
   <div class="odk"><div><b>${b.score??'—'}</b><span>score /100</span></div><div><b>${pct(b.rate)}</b><span>vendues &lt; 7 j</span></div>
   <div><b>${days(b.days)}</b><span>délai médian</span></div><div><b>${b.price==null?'—':eur(b.price)}</b><span>prix médian ${b.price_kind||''}</span></div>
   <div><b>${num(b.supply)}${b.supply_exact===false?' ≈':''}</b><span>annonces sur Vinted</span></div><div><b>${b.confidence??'—'} %</b><span>confiance</span></div></div>
   ${range}
   <p class="h2s">${b.sold??0} vendue(s) sur ${b.observed??0} annonce(s) observée(s).</p>
   <div class="formact"><a class="btn pri" href="${e(b.create)}">Créer le filtre</a><a class="btn" href="${e(b.vinted)}" target="_blank" rel="noopener">Voir sur Vinted ↗</a></div>`;}
function select(k){SEL=SEL===k?null:k;draw();detail(D.find(b=>b.key===SEL));
  const c=document.querySelector(`.ocard[data-k="${CSS.escape(k)}"]`);if(c&&SEL)c.scrollIntoView({block:'nearest',behavior:'smooth'});}
function draw(){const L=visible();$('#opcards').innerHTML=L.map(card).join('');$('#opempty').hidden=!!L.length;$('#opmap').innerHTML=map(L);
  $$('[data-k]').forEach(n=>{n.onclick=ev=>{if(ev.target.closest('a'))return;select(n.dataset.k);};
   n.onkeydown=ev=>{if(ev.key==='Enter'||ev.key===' '){ev.preventDefault();select(n.dataset.k);}};});}
$$('#optabs [data-f]').forEach(t=>t.onclick=()=>{F=t.dataset.f;$$('#optabs [data-f]').forEach(x=>x.setAttribute('aria-selected',x===t));draw();});
$$('.op-k').forEach(k=>k.onclick=()=>{const t=document.querySelector(`#optabs [data-f="${k.dataset.src}"]`);if(t)t.click();});
$('#opq').oninput=ev=>{Q=ev.target.value.toLowerCase().trim();draw();};
$('#opsort').onchange=ev=>{S=ev.target.value;draw();};
$('#opp').oninput=ev=>{PMIN=+ev.target.value;$('#oppv').textContent=PMIN+' €';draw();};
draw();})();"""


CSS = """
/* --- Opportunités : marques en cartes, carte demande × rareté --- */
.opk{grid-template-columns:repeat(5,minmax(0,1fr))}
.op-k{font:inherit;text-align:left;color:inherit;cursor:pointer}.op-k:hover{border-color:var(--line2)}
.op-grid{display:grid;grid-template-columns:minmax(0,1.6fr) minmax(280px,1fr);gap:20px;margin-bottom:20px}
.op-grid .card{margin:0}
.opsvg{width:100%;height:auto;display:block}.opsvg .ax{stroke:#3a404d}.opsvg .at{fill:var(--mute);font-size:11px}
.opsvg .zone{fill:rgba(215,255,56,.05);stroke:rgba(215,255,56,.18);stroke-dasharray:4 4}.opsvg .zt{fill:#a9c94a;font-size:11px}
.pt{cursor:pointer}.pt circle{stroke:#0b0d12;stroke-width:1.5;transition:r .15s}
.pt:hover circle,.pt:focus circle{stroke:#fff}.pt.sel circle{stroke:#fff;stroke-width:3}
.pt.pepite circle{fill:#d7ff38}.pt.collecte circle{fill:#43c22b}.pt.observation circle{fill:#f2c14e}.pt.signal circle{fill:#8fb0ff}
.op-legend{display:flex;gap:14px;font-size:11.5px;color:var(--mute);margin-top:6px}
.lg:before{content:"";display:inline-block;width:8px;height:8px;border-radius:50%;margin-right:5px;vertical-align:middle}
.lg.pepite:before{background:#d7ff38}.lg.collecte:before{background:#43c22b}.lg.observation:before{background:#f2c14e}.lg.signal:before{background:#8fb0ff}
.op-detail .odh{display:flex;align-items:center;gap:10px;justify-content:space-between}.op-detail h2{font-size:20px}
.odk{display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin:12px 0}
.odk div{background:#13161d;border:1px solid var(--line);border-radius:10px;padding:9px 10px}
.odk b{display:block;font-size:16px;color:#fff;font-variant-numeric:tabular-nums}.odk span{font-size:11px;color:var(--mute)}
.orange{display:flex;align-items:center;gap:8px;font-size:12px;color:var(--mute)}.orange i{flex:1;height:8px;border-radius:8px;background:#20242d;position:relative}
.orange i b{position:absolute;left:25%;right:25%;top:0;bottom:0;border-radius:8px;background:linear-gradient(90deg,#43c22b,#d7ff38)}
#optabs{overflow-x:auto;max-width:100%;flex-wrap:nowrap}
.op-more{overflow-x:auto}
.op-tools{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin:0 0 14px}
.op-tools input[type=search]{flex:1;min-width:200px;padding:10px 13px;font-size:14px}
.op-range{display:flex;align-items:center;gap:8px;font-size:12.5px;color:var(--mute)}.op-range b{color:#fff;min-width:44px}
.op-range input{accent-color:var(--acc);width:140px}
.op-cards{display:grid;grid-template-columns:repeat(auto-fill,minmax(270px,1fr));gap:14px;margin-bottom:22px}
.ocard{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:15px 16px;display:flex;flex-direction:column;gap:10px;
cursor:pointer;transition:transform .15s,border-color .15s,box-shadow .15s;animation:in .3s ease}
.ocard:hover{transform:translateY(-2px);border-color:var(--line2)}.ocard:focus-visible{outline:2px solid var(--acc)}
.ocard.sel{border-color:var(--acc);box-shadow:0 0 0 2px #334c20}
.ocard.pepite{background:linear-gradient(180deg,#1a2112,var(--card) 55%)}
.ocard header{display:flex;justify-content:space-between;gap:10px;align-items:flex-start}
.ocard h3{margin:0 0 5px;font-size:17px;color:#fff;letter-spacing:-.01em}
.osrc{font-size:10.5px;font-weight:700;letter-spacing:.04em;text-transform:uppercase;border-radius:6px;padding:2px 7px;background:#20242d;color:var(--mute)}
.osrc.pepite{background:var(--acc);color:var(--acci)}.osrc.collecte{background:#1d2b12;color:#9ef01a}
.osrc.observation{background:#2e2714;color:var(--warn)}.osrc.signal{background:var(--bs);color:var(--blue)}
.ring{width:56px;height:56px;flex:none}.ring .rb{fill:none;stroke:#242832;stroke-width:6}
.ring .rf{fill:none;stroke-width:6;stroke-linecap:round;stroke:#d7ff38}.ring.collecte .rf{stroke:#43c22b}.ring.observation .rf{stroke:#f2c14e}
.ring.signal .rf{stroke:#8fb0ff}.ring text{fill:#fff;font-size:14px;font-weight:700}
.ob{display:grid;grid-template-columns:92px 1fr auto;gap:8px;align-items:center;font-size:11.5px;color:var(--mute)}
.ob i{height:6px;border-radius:6px;background:#242832;overflow:hidden}.ob i b{display:block;height:100%;border-radius:6px;background:var(--g)}
.ob em{font-style:normal;color:var(--ink);font-variant-numeric:tabular-nums}
.ostats{display:grid;grid-template-columns:repeat(3,1fr);gap:6px}.ostats div{background:#13161d;border-radius:9px;padding:7px 8px}
.ostats b{display:block;font-size:13.5px;color:#fff;white-space:nowrap}.ostats b small{font-size:10px;color:var(--mute);font-weight:500}
.ostats span{font-size:10.5px;color:var(--mute)}
.onote{font-size:11.5px;color:var(--mute);border-top:1px dashed var(--line2);padding-top:8px}
.ocard footer{display:flex;gap:8px;margin-top:auto}.ocard footer .btn{flex:1;justify-content:center;font-size:12.5px;padding:8px}
.op-more{margin-top:8px}.op-more>summary{cursor:pointer;font-weight:650;color:#fff;padding:10px 0;list-style:none}
.op-more>summary::-webkit-details-marker{display:none}.op-more>summary:before{content:"▸ ";color:var(--mute)}
.op-more[open]>summary:before{content:"▾ "}
@media(max-width:1100px){.opk{grid-template-columns:repeat(3,minmax(0,1fr))}.op-grid{grid-template-columns:1fr}}
@media(max-width:640px){.opk{grid-template-columns:repeat(2,minmax(0,1fr))}.odk{grid-template-columns:repeat(2,1fr)}}
"""
