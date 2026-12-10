from purchase.connect import VINTED_URL


def page_settings(con, cfg):
    return f'''<div class="top"><h1>Réglages</h1></div>
<div class="card form"><h2>Accès à Vinted</h2>
<p>Connectez-vous directement sur le site officiel. Ce logiciel ne lit ni vos identifiants ni vos cookies.</p>
<p>Le compte Vinted n'est pas lié au tableau de bord. Aucun achat automatique n'est disponible.</p>
<a class="btn pri" href="{VINTED_URL}" target="_blank" rel="noopener noreferrer">Ouvrir Vinted</a>
<a class="btn" href="/purchase">Profils et historique local</a></div>'''
