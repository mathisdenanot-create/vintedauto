# Vinted Tracker perso

<!-- Architecture : tracker.py collecte les données et gère SQLite, live.py
     surveille les filtres actifs, et server.py sert l'interface locale. -->

Surveille tes filtres de recherche Vinted, détecte les annonces qui se vendent et sort un rapport : taux de vente, prix médian vendu, délai de vente, marques qui convertissent et flux des dernières ventes.

## Installation (une fois)

<!-- Dépendance réseau : curl_cffi reproduit une session navigateur anonyme. -->

```bash
cd vinted-tracker
python3 -m pip install -r requirements.txt
```

`curl_cffi` imite l'empreinte réseau de Chrome. Sans lui, Vinted bloque presque tout de suite.

## Utilisation

<!-- Parcours recommandé : tester l'accès, ajouter les filtres, puis lancer
     server.py via Lancer.command pour utiliser le flux et les statistiques. -->

**1. Teste l'accès à Vinted** (n'enregistre rien) :
```bash
python3 tracker.py test "https://www.vinted.fr/catalog?search_text=carhartt&price_from=20"
```
Tu dois voir `Recherche → HTTP 200`, quelques annonces, puis une ligne `Vérification de statut → active`.

**2. Ajoute tes trackers** (ou depuis le site : « + Nouveau tracker », avec aperçu et validation). Règle ton filtre sur Vinted (catégorie, marque, prix, état…), copie l'URL de la page de résultats, puis :
```bash
python3 tracker.py add "Carhartt homme > 20€" "https://www.vinted.fr/catalog?..."
python3 tracker.py list
python3 tracker.py remove "Carhartt homme > 20€"            # garde les données
python3 tracker.py remove "Carhartt homme > 20€" --purge    # efface tout
```

**3. Lance la boucle :**
```bash
python3 tracker.py run
```
À chaque cycle (5 min par défaut), l'outil collecte les nouvelles annonces de chaque filtre, vérifie celles qui se sont vendues et met à jour `rapport.html`. Ouvre ce fichier dans ton navigateur. Arrête la boucle avec Ctrl+C. Les données restent dans `tracker.db`, et tu reprends où tu en étais.

Pour la laisser tourner en fond sur Mac sans que l'ordi se mette en veille :
```bash
caffeinate -i nohup python3 tracker.py run > tracker.log 2>&1 &
```

Commandes à l'unité : `collect`, `check`, `report`, `run --once`.

## Lire le rapport

- **Taux de vente** : ventes détectées / annonces suivies.
- **Prix médian vendu** : à comparer au prix médian affiché. Un gros écart indique que les annonces chères ne partent pas.
- **Délai de vente** : mesuré depuis la première détection de l'annonce, à 10 min près.
- **Score marque (0-100)** : taux de vente pondéré par le nombre de ventes. Une marque à 1 vente sur 1 ne passe pas en tête.
- **Disparues** : annonces introuvables (supprimées ou vendues, impossible de trancher). Elles ne sont pas comptées comme ventes, donc les chiffres sont prudents.
- **Invendues** : suivies plus de 30 jours sans vente.

Prévois **5 à 7 jours** avant que les chiffres soient fiables. En dessous de 10 ventes, le rapport l'indique.

## Fiche d'un tracker

- **Marques, prix et tailles qui se vendent** : taux de vente, prix médian et délai pour chaque marque, tranche de prix et taille. La meilleure tranche de prix (5 ventes minimum) est en vert.
- **Exporter en CSV** : toutes les ventes du tracker, lisibles dans Excel ou Numbers.

## Filtres d'achat et bots

Page **Filtres d'achat** (`/filters`) : ce que tes bots surveillent et les annonces tombées sur 7 jours.

- **Organisation** : dossiers repliables (repli mémorisé), onglets Tous / Actifs / Inactifs, recherche (nom, dossier, mot-clé), tri par annonces tombées, nom ou dernière modification.
- **Chaque filtre** : interrupteur Actif (collecte, direct et bots), badge « Nouveau » (48 h), critères en pastilles, prix max, revente (médiane des ventes détectées), icônes ⚡ direct local / V V-Tools / K Kops, compteur 7 jours avec provenance (L = collecte locale, V/K = bots), menu ⋯ (modifier, ouvrir ou copier l'URL Vinted, exporter, appliquer la recommandation, renvoyer aux bots, dupliquer, supprimer).
- **Création / modification** : import d'une URL Vinted (tous ses critères sont conservés, même ceux que le formulaire n'affiche pas), nom, dossier, actif, direct, V-Tools, Kops, mots-clés, catégories, marques et tailles (suggestions apprises des annonces : « Carhartt #362 » = filtre strict par identifiant), états, couleurs, pays (= site Vinted interrogé), prix min/max, aperçu des ventes de la niche.
- **Recommandation de prix** : « Tu peux monter à X € » = prix d'achat maximal qui garde ta marge (`alerte_marge_min_eur` et `alerte_marge_min_pct`) après frais de protection acheteur estimés (`frais_protection_pct` + `frais_protection_fixe`), à partir de la revente médiane (5 ventes minimum). Le bouton met le filtre à jour ; l'envoi aux bots se fait seulement si leur connecteur est réellement connecté, sinon l'état l'indique.
- **Export / import** : JSON (tous ou un filtre) et liste d'URL Vinted. L'import accepte un export JSON ou des URL (une par ligne), renomme ou ignore les noms déjà pris, et peut être annulé (« Annuler cet import »).
- **Annonces tombées sur 7 jours** = nouveautés de la collecte locale (le premier relevé d'un filtre, qui enregistre les annonces déjà en ligne, est exclu) + annonces remontées par les bots. Une annonce vue par plusieurs sources compte une fois.

### Connexion de V-Tools et Kops

Aucun des deux ne publie d'API de synchronisation de filtres. L'outil **ne simule aucune connexion** : il expose un pont local que l'extension du bot (ou un petit script compagnon) doit appeler avec le jeton affiché dans « Connexions » (`bot_token` dans `config.json`). Sans appel, le statut reste « Non connecté » et rien n'est envoyé.

```
En-tête : X-VT-Token: <jeton>
POST /api/bots/<vtools|kops>/hello   {"version": "1.0"}               signe de vie (connecté 90 s)
GET  /api/bots/<vtools|kops>/filters                                  filtres actifs pour ce bot + révision
POST /api/bots/<vtools|kops>/ack     {"name": "…", "rev": 3, "ok": true, "error": null}
POST /api/bots/<vtools|kops>/hits    {"hits": [{"filter": "…", "id": 123, "url": "…", "price": 25, "seen_at": "…"}]}
```

Chaque modification d'un filtre (critères, activation) augmente sa révision ; le bot est « à jour » quand il a confirmé la dernière. Une erreur renvoyée par `ack` s'affiche sur le filtre et dans l'en-tête. Ajouter un bot = une entrée dans `bots.ADAPTERS`.

## Page Opportunités

Les marques d'abord, en cartes : **uniquement des marques absentes de tes filtres** (nom de filtre, mots recherchés ou marque ciblée par identifiant, y compris les variantes comme « Barbour International »), hors grandes marques et hors marques à moins de 25 € de prix médian.
Chaque carte indique sa source (Pépite = ventes vérifiées, Vendue dans ta collecte, En observation, Signal = offre et favoris sans vente mesurée), un score, la part vendue en moins de 7 jours, la rareté sur Vinted, le prix médian, le délai et les favoris, avec « Créer le filtre » et « Vinted ».
Graphique Demande × rareté cliquable, filtres par type, recherche, tri, curseur de prix minimum et panneau de détail. Produits, catégories, mots-clés et fonctionnement de la recherche sont repliés en bas de page.

Recherche des marques : tous les types de vêtements et accessoires (manteau, pull, jean, chemise, robe, sac, baskets, bottes, lunettes…), plus des recherches de style où sortent les marques pointues (streetwear, skate, techwear, gorpcore, archive, y2k, made in Japan, scandinave, créateur, petite marque…). L'exploration reprend après un redémarrage par la recherche la moins récente ; elle ne repart plus de « doudoune ».

## Pépites (page Opportunités)

But : trouver des **marques peu connues mais très demandées**, celles que personne ne surveille encore (pas Nike, Carhartt, Zara…).

Une pépite coche trois cases, toutes **mesurées** :

1. **Un peu connue, pas grand public** : entre `pepite_offre_min` (300) et `pepite_offre_max` (15 000) annonces de la marque sur Vinted. Au-dessus, ou dans `marques_grand_public` (liste modifiable) : grand public, exclue. En dessous : trop confidentielle (trop peu d'annonces pour acheter régulièrement), re-mesurée tous les 14 jours car elle peut grandir. Ces seuils sont des estimations de départ : la colonne « Offre » de la page permet de les ajuster dans `config.json`.
2. **Forte demande** : l'outil suit un échantillon des annonces récentes de chaque marque et vérifie leur page. Il mesure la part vendue en moins de 7 jours, le délai médian et les favoris par annonce (comparés aux autres marques suivies).
3. **Prix de vente fiable** : prix médian et fourchette affichés seulement à partir de `pepite_ventes_prix` ventes (8) ; sinon « prix non fiable ».
4. **Rentable** : prix médian d'au moins `opportunite_prix_min` (25 €). Une marque dont les annonces s'affichent en dessous n'est pas suivie (« trop bon marché », re-mesurée plus tard). Le même seuil s'applique à tous les tableaux de la page Opportunités (marques, mots-clés, produits, catégories, marques à découvrir). Les grandes marques (liste `marques_grand_public`, dont Ralph Lauren, Barbour, Schott, + celles mesurées au-dessus de `pepite_offre_max`) sont aussi exclues de tous les tableaux par défaut ; « Afficher aussi les grandes marques » les remet.

Fonctionnement :

- **Recherche continue et adaptative de nouvelles marques** : l'outil lance des recherches une par une (types de produits, puis catégories des marques prometteuses, ajoutées automatiquement) et descend jusqu'à la page `pepite_pages_max` (5), là où apparaissent les marques moins fréquentes. Chaque recherche est notée selon ce qu'elle rapporte (nouvelles marques, marques en observation, pépites) : les plus productives repassent plus souvent, les autres restent essayées (`pepite_exploration`), avec au moins `pepite_requete_pause_h` (3 h) entre deux passages d'une même recherche. Détail sur la page : « Comment l'outil cherche de nouvelles marques ».
- Les marques déjà vues dans ta collecte et l'exploration publique sont aussi reprises, sans requête supplémentaire.
- Une requête par marque mesure son offre totale et prend son échantillon ; les annonces suivies sont ensuite vérifiées toutes les `pepite_verif_heures` (8 h).
- Une marque est classée dès `pepite_resolues_min` annonces suivies jusqu'au bout (10) : vendues, retirées (« retirée » n'est jamais compté comme vendu) ou toujours en vente après 7 jours. Avant, elle reste « En observation », avec le nombre d'annonces encore nécessaires.
- Score = demande (part vendue en moins de 7 j, vitesse, favoris) × rareté ; à demande égale, la marque la plus rare passe devant.
- Rythme : une action toutes les `pepite_pause_s` (45 s), en rotation (vérifier, mesurer, découvrir), avec sa propre session Vinted (un 429 ici ne ralentit pas le flux direct) et une pause automatique sur erreur.
- « Créer le filtre » crée un filtre strict par identifiant de marque quand il est connu.

## Flux direct

- **Nouveauté** = annonce plus récente que la plus récente déjà vue pour ce filtre. Au lancement (et à l'ajout d'un filtre), une première lecture fixe ce repère sans rien signaler : les annonces déjà en ligne ne déclenchent jamais d'alerte.
- **Rattrapage** : si toute une page de 96 annonces est nouvelle, les pages suivantes sont lues (2 au plus par défaut).
- **Doublons** : une annonce trouvée par plusieurs filtres n'apparaît et ne notifie qu'une fois (elle compte quand même dans les statistiques de chaque filtre).
- **Erreurs** : sur 429, 5xx ou coupure réseau, le flux attend 2 s, 4 s, 8 s… jusqu'à 2 min (ou la durée demandée par Vinted via `Retry-After`, jusqu'à 10 min), puis ouvre de nouvelles sessions après 3 échecs d'affilée. Aucune attente cachée : l'état « pause » s'affiche dès le premier 429.
- **Reprise sans perte** : à la fin d'une coupure, chaque filtre relit jusqu'à `direct_pages_reprise` pages (5 × 96 annonces) pour rattraper ce qui a été publié entre-temps. Le repère de chaque filtre est enregistré : après un redémarrage de moins de `direct_reprise_max_min` (30 min), les annonces publiées pendant l'arrêt sont signalées ; au-delà, le filtre est réamorcé sans avalanche.
- **Un site Vinted = une session et un état** : un filtre sur vinted.be est interrogé sur vinted.be, ses liens pointent vers vinted.be, et une panne de vinted.be (429, 5xx, coupure) ne met en pause que vinted.be : les filtres vinted.fr continuent d'être lus et notifiés. La santé globale devient « dégradé · Partiel » (pastille orange) avec une pastille par site dans le flux direct ; « pause » seulement si tous les sites le sont. Détail par site dans `/api/health` → `domains`.
- **Fils supervisés** : l'analyse des ventes et le flux direct tournent dans deux fils indépendants. Un fil qui s'arrête (même sur une erreur inattendue) est relancé automatiquement ; un fil figé est signalé (`/api/health` → `threads`). Après un redémarrage de l'application, les deux reprennent : analyse immédiate, flux direct depuis son repère enregistré.
- **Liens exacts** : `https://<site Vinted>/items/<id>`, sans paramètres de suivi. Un lien vers un autre site ou une autre annonce (API, extension d'un bot) est remplacé par le lien canonique, et la page ne notifie jamais un lien non conforme.
- **Santé** : pastille à côté de « Flux direct » (vert = OK, orange = dégradé, rouge = pause) et détail sur `http://localhost:8765/api/health`.

## Notifications

- **Une notification par annonce**, jamais deux fois la même. **Un clic ouvre l'annonce exacte sur Vinted.**
- **Page « Flux direct » ouverte** (avec la permission du navigateur) : c'est le navigateur qui notifie. Les notifications macOS sont alors suspendues pour éviter les doublons.
- **Page fermée** : notifications macOS. Pour qu'un clic ouvre l'annonce, installe une fois `brew install terminal-notifier`. Sans lui, macOS ne sait pas ouvrir un lien depuis une notification : l'annonce s'ouvre alors directement dans le navigateur (`mac_secours`: `ouvrir`), ou rien ne se passe (`aucun`).
- **Bouton « Notifications : activées / coupées »** : coupe ou réactive tout (navigateur et macOS) sans changer le mode `toutes` / `affaires`. Les annonces continuent d'arriver dans le flux.
  Le bouton affiche toujours l'état confirmé par le serveur : pendant la requête il est désactivé (pas de double clic), et en cas d'échec il l'indique et garde l'état précédent. Un changement de mode dans `config.json` est pris en compte sans recharger la page.
- **Plusieurs onglets** ouverts sur le flux : une seule notification par annonce (registre partagé entre onglets).

## Tests

```bash
python3 -m unittest discover -s tests -p "test_*.py"   # flux direct, filtres, site local (aucune requête Vinted)
python3 -m pip install -r requirements-dev.txt && python3 -m playwright install chromium
python3 tests/browser_notifications.py                 # scénarios navigateur
python3 tests/browser_filters.py
python3 tests/browser_domains.py
python3 tests/browser_opportunities.py
VT_ARTIFACTS=artifacts python3 tests/browser_filters.py  # + captures, trace Playwright, console, resultats.json
```

La CI GitHub (`.github/workflows/tests.yml`) lance à chaque push : compilation, pyflakes, tests unitaires et API, puis les quatre scénarios navigateur dans Chromium. Les artefacts « diagnostic-navigateur » (captures des états clés, capture de chaque vérification ratée, trace Playwright, journal de console) sont conservés 14 jours, et le résumé de chaque scénario s'affiche dans l'onglet de l'exécution.

## Réglages (`config.json`)

`config.json` est créé au premier lancement et n'est jamais écrasé : après une mise à jour, recopie les nouvelles clés depuis `config.example.json` (ou supprime `config.json` pour repartir des valeurs par défaut).

<!-- Les réglages « direct » concernent seulement la boucle de nouveautés ;
     les pauses sont adaptatives pour éviter les réponses HTTP 429. -->

| Clé | Défaut | Rôle |
|---|---|---|
| `pages_max` | 10 | Pages de 96 annonces relues par tracker à chaque analyse (l'outil s'arrête avant s'il n'y en a pas autant) |
| `intervalle_cycle_minutes` | 5 | Fréquence des analyses |
| `intervalle_verif_heures` | 12 | Contrôle de fond des annonces trop anciennes pour être dans les pages relues |
| `max_verifs_par_cycle` | 300 | Plafond de pages d'annonces ouvertes par analyse |
| `duree_suivi_jours` | 30 | Après ce délai, une annonce est classée invendue |
| `pause_min_s` / `pause_max_s` | 0,8 / 30 | Bornes du rythme automatique : l'outil accélère quand Vinted répond bien, ralentit dès qu'il freine |
| `min_annonces_marque` | 5 | Seuil d'affichage d'une marque (et d'une taille) |
| `direct_pause_s` | 0,5 | Flux direct : pause minimale entre deux requêtes, rallongée automatiquement si Vinted renvoie 429 |
| `direct_intervalle_filtre_s` | 0 | Flux direct : écart minimal entre deux lectures d'un même filtre (0 = au plus vite) |
| `direct_pages_rattrapage` | 2 | Flux direct : pages lues en plus quand toute une page est nouvelle (grosse vague) |
| `direct_backoff_max_s` | 120 | Flux direct : attente maximale après des erreurs répétées (429, 5xx, réseau) |
| `direct_retry_after_max_s` | 600 | Durée maximale d'un `Retry-After` de Vinted respecté |
| `direct_reprise_max_min` | 30 | Après un arrêt plus court, reprise sans perte ; au-delà, réamorçage |
| `direct_pages_reprise` | 5 | Pages relues au plus pour rattraper une coupure |
| `notifications` | true | Interrupteur général des notifications (bouton du flux direct) |
| `notif_mac` | toutes | `toutes`, `affaires` (bonnes affaires seulement) ou `aucune` |
| `notif_max_par_passage` | 5 | Notifications au plus par lecture d'un filtre (les autres restent dans le flux) |
| `mac_secours` | ouvrir | Sans terminal-notifier : `ouvrir` l'annonce dans le navigateur, ou `aucun` |
| `reco_ventes_min` | 5 | Ventes détectées minimum avant de recommander un prix max |
| `reco_ecart_min_eur` | 3 | Écart minimal (ou 5 %) pour proposer de changer le prix max |
| `frais_protection_pct` / `frais_protection_fixe` | 5 / 0,70 | Frais de protection acheteur estimés, utilisés par la recommandation |

**Comment l'outil limite ses requêtes** : à chaque analyse, il relit tes recherches (96 annonces par requête). Une annonce encore présente est en vente. Il n'ouvre la page d'une annonce que si elle a disparu des résultats, pour savoir si elle a été vendue ou supprimée.

## En cas de problème

- **HTTP 403 ou 401 en boucle** : Vinted te bloque. Arrête quelques heures, augmente les pauses et réduis `max_verifs_par_cycle`. Ne lance pas l'outil depuis un VPN de datacenter.
- **Beaucoup d'« indéterminé » dans le log** : l'API de vérification a changé. Lance `test` et envoie-moi la sortie.
- **Une URL ne donne rien** : certaines pages Vinted (/member, /items) ne sont pas des recherches. Il faut une URL `/catalog?...`.

## Limites

- L'outil utilise l'API web non officielle de Vinted. Elle peut changer sans préavis, et l'extraction automatisée est contraire aux conditions d'utilisation de Vinted. Usage perso uniquement, à volume raisonnable.
- Il ne voit que les ventes postérieures au lancement d'un tracker : pas d'historique.
- Le statut « vendu » se déduit de la fermeture de l'annonce. Une annonce fermée pour une autre raison peut rarement passer pour une vente.
