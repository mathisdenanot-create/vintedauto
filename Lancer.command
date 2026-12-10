#!/bin/bash
# Lanceur local Mac, version de comparaison.
set -euo pipefail
cd "$(dirname "$0")"
if ! command -v python3 >/dev/null; then
  echo 'Python 3 est requis.' >&2; exit 1
fi
if command -v lsof >/dev/null && lsof -tiTCP:8765 -sTCP:LISTEN >/dev/null 2>&1; then
  echo 'Le port 8765 est déjà utilisé. Arrête manuellement le programme concerné.' >&2; exit 1
fi
if [ ! -x .venv/bin/python ]; then
  python3 -m venv .venv
  .venv/bin/python -m pip install -r requirements.txt
fi
# Le secret n'est jamais stocké dans un fichier ni transmis à Vinted.
if [ -z "${VINTED_LOCAL_PASSWORD:-}" ]; then
  read -rsp 'Mot de passe local (24 caractères minimum) : ' VINTED_LOCAL_PASSWORD; echo
fi
if [ "${#VINTED_LOCAL_PASSWORD}" -lt 24 ]; then
  echo 'Mot de passe trop court.' >&2; exit 1
fi
export VINTED_LOCAL_PASSWORD
printf 'Ouvre http://localhost:8765 dans ton navigateur. Identifiant : admin\n'
printf 'Mode local de comparaison : collecte et achat automatiques désactivés.\n'
exec .venv/bin/python server.py
