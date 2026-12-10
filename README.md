# Vinted Tracker — intégration de comparaison ChatGPT

Base amont : `declochezzleo-pixel/vinted-tracker` au commit `3aab434a8af5176793d6357b7d015177e158ab4b`.
Ancien module de Mathis : `a9aa923dc47e273704b01f5b7c0a15b570dfe9ae`, conservé dans la branche `backup-original-2026-12-10`.

Cette version de comparaison regroupe le tableau de bord, les filtres et les analyses historiques de Léo avec le module de profils, règles et alertes manuelles. Aucun compte externe n'est lié : Vinted s'ouvre directement dans le navigateur, sans capturer les cookies. Les achats automatiques, la collecte live et les anciens ponts de bots sont désactivés dans cette version.

## Démarrage local

Utiliser une installation neuve, sans ancienne base ni configuration ni secrets. Ne pas exposer le port sur Internet ou via un tunnel : ce n'est pas un SaaS multi-utilisateur.

Sur Mac, lancer `./Lancer.command` dans le terminal. Ou, sur Mac/Linux :

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python -m unittest discover -s tests -p test_correction.py -v
read -rsp 'Mot de passe local (24 caractères minimum) : ' VINTED_LOCAL_PASSWORD; echo
export VINTED_LOCAL_PASSWORD
python server.py
```

La commande read ci-dessus est prévue pour bash. Ouvrir http://localhost:8765 et utiliser le nom d'utilisateur admin et le mot de passe local. Depuis Réglages, ouvrir Vinted pour s'authentifier directement sur le site officiel. Depuis Achats, créer les profils, règles et alertes sur annonces saisies manuellement.

## Tests et historique

- Les 26 tests du module de correction ont été exécutés localement avec succès ; l'ensemble du serveur fusionné n'a pas été démarré dans cet environnement.
- Les tests amont et le workflow historiques sont conservés dans docs/historique, non actifs et non validés pour cette version.
- README_LEO_HISTORIQUE.md décrit l'ancienne version, pas les fonctionnalités actuellement disponibles.
- AUDIT_COMPARAISON.md décrit les modifications et limitations.

Aucune validation de production ni achat réel n'a été effectué. Une intégration Vinted autorisée, une authentification multi-utilisateur et des tests de bout en bout sont nécessaires avant commercialisation.
