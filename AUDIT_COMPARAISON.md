# Audit ciblé et fusion de comparaison

## Diagnostic
Le fichier amont purchase/connect.py:37-54 lançait Chromium avec Playwright en mode visible, puis capturait storage_state sans vérification de connexion. C'est une cause architecturale plausible du blocage ; le signal anti-bot exact n'est pas confirmé. Le statut pouvait retourner les cookies (connect.py:32-34,50-52, server.py:1778-1780), et l'identifiant d'audit constant pouvait provoquer un conflit. Le front JSON était lu via form() et attendait ready alors que le worker attendait finish. Le worker d'achat pouvait confondre clic et confirmation, et relancer un paiement incertain.

## Modifications
- Connexion manuelle par lien HTTPS officiel : aucune capture ou import de session, aucun contournement de challenge.
- Authentification Basic locale obligatoire, mot de passe d'au moins 24 caractères, vérification exacte du Host, pair local et Origin pour écritures.
- Routage JSON avant formulaire, taille de requête limitée, réponses sans secrets, headers de sécurité.
- Validation des entrées, montants et URL, contraintes d'unicité, transactions SQLite pour les alertes.
- Paiements, import de session, ponts d'extensions et collecte automatisée désactivés.
- Conservation des modules historiques de filtres et d'analyse ainsi que du schéma de données compatible ; ne pas réutiliser les anciennes bases contenant des secrets.

## Validation et limites
Les 26 tests unitaires ciblés de la version de comparaison ont été relancés localement avec succès. Les empreintes des fichiers inchangés ont été vérifiées lors du transfert GitHub. Les tests d'intégration du serveur complet, les dépendances, le frontend historique et l'historique Git entier n'ont pas été exhaustivement audités. Le serveur fusionné n'a pas été exécuté ici. Les tests historiques sont conservés à titre documentaire et ne sont pas inclus dans la suite active. Il ne faut pas utiliser cette version en production. L'authentification locale n'est pas une isolation multi-tenant et les limites de budget ne garantissent pas le montant final d'un achat manuel.

Il faut révoquer les anciens secrets éventuellement exposés, procéder à une revue de sécurité indépendante, obtenir une intégration autorisée pour les opérations externes et mettre en place Supabase Auth/RLS, Stripe et des tests de non-régression avant lancement.
