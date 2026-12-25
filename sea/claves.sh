#!/usr/bin/env bash
# Guarda las claves de las integraciones cifradas en AWS. Nunca pasan por el repositorio ni por el chat.
#   bash claves.sh stripe                                  pide la clave de prueba (sk_test_...) y crea el aviso de pagos
#   bash claves.sh entrar-google                           pide el ID y el secreto de cliente; después, bash desplegar.sh
#   bash claves.sh google ID_EMISOR cuenta-de-servicio.json
#   bash claves.sh apple PASS_TYPE_ID TEAM_ID cert.pem clave.pem wwdr.pem
set -euo pipefail
export AWS_REGION=eu-north-1 AWS_PAGER=""
STAGE="${STAGE:-pruebas}"; umask 077; T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
URL=$(aws ssm get-parameter --name "/sea/$STAGE/site_url" --query Parameter.Value --output text) || { echo "Primero: bash desplegar.sh" >&2; exit 1; }
save() { aws ssm put-parameter --name "/sea/$STAGE/$1" --type SecureString --overwrite --value "file://$2" >/dev/null; echo "Guardado: $1"; }
text() { printf '%s' "$2" > "$T/v"; save "$1" "$T/v"; }
case "${1:-}" in
  stripe)
    read -rsp "Clave secreta de prueba de Stripe (sk_test_...): " K; echo
    [[ "$K" == sk_test_* || "$K" == rk_test_* ]] || { echo "Tiene que ser una clave de prueba." >&2; exit 1; }
    curl -sS -K - https://api.stripe.com/v1/webhook_endpoints -d "url=$URL/api/stripe/webhook" \
      -d "enabled_events[]=checkout.session.completed" -d "enabled_events[]=checkout.session.expired" <<<"user = \"$K:\"" > "$T/r"
    W=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("secret",""))' "$T/r")
    [[ "$W" == whsec_* ]] || { echo "Stripe no ha aceptado la clave." >&2; exit 1; }
    text stripe_webhook "$W"; text stripe_key "$K" ;;
  entrar-google)
    read -rp "ID de cliente (....apps.googleusercontent.com): " I; read -rsp "Secreto de cliente: " K; echo
    [[ "$I" == *.apps.googleusercontent.com && -n "$K" ]] || { echo "Eso no parece un cliente de Google." >&2; exit 1; }
    text google_login_id "$I"; text google_login_secret "$K"; echo "Ahora: bash desplegar.sh"; exit ;;
  google) [[ $# == 3 ]] || { sed -n 5p "$0"; exit 1; }; text google_issuer "$2"; save google_sa "$3" ;;
  apple) [[ $# == 6 ]] || { sed -n 6p "$0"; exit 1; }
    text apple_pass_type "$2"; text apple_team "$3"; save apple_cert "$4"; save apple_key "$5"; save apple_wwdr "$6" ;;
  *) sed -n 2,6p "$0"; exit 1 ;;
esac
echo "En unos 5 minutos estará activo en $URL"
