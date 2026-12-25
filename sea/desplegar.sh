#!/usr/bin/env bash
# Despliega la plataforma de SEA en su propia dirección, aparte de la del hackathon.
#   aws login            (una vez, si la sesión ha caducado)
#   bash desplegar.sh
# Opcional: STAGE=pruebas  SES_FROM=correo@verificado  NOTIFY_EMAIL=quien@recibe  WEB=carpeta con home/, profile/ y event-admin/
set -euo pipefail
cd "$(dirname "$0")"
export AWS_REGION=eu-north-1 AWS_PAGER=""
STAGE="${STAGE:-pruebas}"; STACK="sea-$STAGE"; WEB="${WEB:-web-publicar}"
die() { echo "PARO: $*" >&2; exit 1; }

ACCOUNT=$(aws sts get-caller-identity --query Account --output text 2>/dev/null) || die "no hay sesión de AWS. Ejecuta: aws login"
# La cuenta de SEA es la que ya tiene la plataforma del hackathon. Así no se despliega por error en otra
old() { aws cloudformation describe-stacks --stack-name hackathon-plataforma --query "Stacks[0].Parameters[?ParameterKey=='$1'].ParameterValue" --output text; }
ADMINS=$(old AdminEmails 2>/dev/null) || die "la cuenta ${ACCOUNT} no es la de SEA (no tiene la plataforma del hackathon). Cambia de cuenta con aws login o AWS_PROFILE=..."
[[ -f "$WEB/home/index.html" ]] || die "no encuentro la web en $WEB/"
PARAMS=("Stage=$STAGE")
[[ -n "$ADMINS" ]] && PARAMS+=("AdminEmails=$ADMINS")

# Correo: el remitente que se pase, o el que ya usa el hackathon, solo si está verificado
SES_FROM="${SES_FROM:-$(old SesFromEmail)}"
if [[ -n "$SES_FROM" ]]; then
  ID="$SES_FROM"; OK=$(aws sesv2 get-email-identity --email-identity "$ID" --query VerifiedForSendingStatus --output text 2>/dev/null || true)
  [[ "$OK" == "True" ]] || { ID="${SES_FROM#*@}"; OK=$(aws sesv2 get-email-identity --email-identity "$ID" --query VerifiedForSendingStatus --output text 2>/dev/null || true); }
  if [[ "$OK" == "True" ]]; then
    PARAMS+=("SesFrom=$SES_FROM")
    if [[ $(aws sesv2 get-account --query ProductionAccessEnabled --output text) == "True" ]]; then
      PARAMS+=("SesIdentityArn=arn:aws:ses:$AWS_REGION:$ACCOUNT:identity/$ID"); echo "Correo: activo para todo el mundo."
    else echo "Correo: SES sigue en modo de prueba, solo llega a direcciones verificadas. Los códigos de las cuentas sí llegan (50 al día)."; fi
  else echo "Correo: $SES_FROM no está verificado en SES, así que no se manda. Los códigos de las cuentas sí llegan (50 al día)."; fi
else echo "Correo: sin remitente. Los códigos de las cuentas sí llegan (50 al día)."; fi
[[ -n "${TALENT:-}" ]] && PARAMS+=("Talent=$TALENT")  # portal de CVs: TALENT=true solo con aviso legal y privacidad
[[ -n "${NOTIFY_EMAIL:-}" ]] && PARAMS+=("NotifyEmail=$NOTIFY_EMAIL")

# Entrar con Google: con las claves de `bash claves.sh entrar-google` y la dirección del primer despliegue
key() { aws ssm get-parameter --name "/sea/$STAGE/$1" --with-decryption --query Parameter.Value --output text 2>/dev/null || true; }
GID=$(key google_login_id); URL0=$(key site_url)
if [[ -n "$GID" && -n "$URL0" ]]; then PARAMS+=("SiteUrl=$URL0" "GoogleId=$GID" "GoogleSecret=$(key google_login_secret)"); echo "Google: activo."
else echo "Google: sin activar todavía."; fi

# Código + librería de firmas para Wallet, en la versión de Lambda (arm64, Python 3.12)
rm -rf .build && cp -r backend .build && rm -rf .build/__pycache__
if [[ -d vendor ]]; then cp -r vendor/. .build/
else python3 -m pip install -q -r backend/requirements.txt -t .build --platform manylinux2014_aarch64 --python-version 3.12 --only-binary=:all:; fi

ART="sea-artifacts-$ACCOUNT-$AWS_REGION"
aws s3api head-bucket --bucket "$ART" 2>/dev/null || aws s3api create-bucket --bucket "$ART" --create-bucket-configuration LocationConstraint="$AWS_REGION" >/dev/null
aws cloudformation package --template-file template.yaml --s3-bucket "$ART" --output-template-file .packaged.yaml >/dev/null
echo "Desplegando $STACK en la cuenta $ACCOUNT. La primera vez tarda varios minutos."
aws cloudformation deploy --template-file .packaged.yaml --stack-name "$STACK" --capabilities CAPABILITY_IAM CAPABILITY_AUTO_EXPAND \
  --no-fail-on-empty-changeset --parameter-overrides "${PARAMS[@]}"
out() { aws cloudformation describe-stacks --stack-name "$STACK" --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text; }

SITE=$(mktemp -d); trap 'rm -rf "$SITE"' EXIT
cp -r "$WEB/home/." "$SITE/"
for d in profile event-admin site-edit talent admin; do [[ -d "$WEB/$d" ]] && cp -r "$WEB/$d" "$SITE/$d"; done
rm -f "$SITE"/*/*.md "$SITE"/*/*.py "$SITE"/site-edit/demo-*  # notas y pruebas que no son de la web
cp web/sea-api.js "$SITE/"
BUCKET=$(out SiteBucket)
# Las páginas y los scripts se piden de nuevo cada vez; fotos y letras se guardan un día
aws s3 sync "$SITE/" "s3://$BUCKET/" --delete --only-show-errors --cache-control "public,max-age=86400" --exclude "*.html" --exclude "*.js"
aws s3 cp "$SITE/" "s3://$BUCKET/" --recursive --only-show-errors --cache-control "no-cache" --exclude "*" --include "*.html" --include "*.js"
aws cloudfront create-invalidation --distribution-id "$(out DistributionId)" --paths "/*" >/dev/null

# Eventos de ejemplo: solo si todavía no hay ninguno
[[ -f semilla.json ]] && aws lambda invoke --function-name "$(out JobsFunction)" --cli-binary-format raw-in-base64-out --payload file://semilla.json /dev/null >/dev/null

URL=$(out SiteUrl)
echo; for p in / /profile/ /event-admin/ /talent/ /admin/ /sea-api.js /api/config /api/events /api/calendar.ics; do
  printf '%s %s\n' "$(curl -s -o /dev/null -w '%{http_code}' "$URL$p")" "$p"; done
[[ $(curl -s -o /dev/null -w '%{http_code}' "$URL/api/me") == 401 ]] && echo "401 /api/me (bien: exige entrar)"
echo; echo "Listo: $URL"
[[ -z "$GID" ]] && echo "Para entrar con Google, dirección de redirección: $(out GoogleRedirect)"
exit 0
