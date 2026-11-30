#!/usr/bin/env bash
# Prepara el dominio propio para CloudFront. Se carga con `source` desde actualizar.sh.
#   - Busca la zona de Route 53 de $DOMAIN.
#   - Pide (o reutiliza) el certificado ACM en us-east-1 para $DOMAIN y www.$DOMAIN.
#   - Crea los CNAME de validación en la zona y espera a que el certificado salga emitido.
# Si todo va bien exporta DOMAIN, CERT_ARN y ZONE_ID para deploy.sh.
# Si el certificado aún no está (p. ej. los NS siguen propagando), quita DOMAIN y la web
# se despliega solo en la URL de CloudFront. Basta con volver a lanzar actualizar.sh más tarde.

DOMAIN="${DOMAIN:-}"
[[ -z "$DOMAIN" ]] && return 0 2>/dev/null
CERT_WAIT_MIN="${CERT_WAIT_MIN:-15}"
ACM=(aws acm --region us-east-1)

ZONE_ID="${ZONE_ID:-$(aws route53 list-hosted-zones-by-name --dns-name "$DOMAIN." \
  --query "HostedZones[?Name=='$DOMAIN.' && Config.PrivateZone==\`false\`].Id | [0]" --output text | sed 's#/hostedzone/##')}"
if [[ -z "$ZONE_ID" || "$ZONE_ID" == "None" ]]; then
  echo "AVISO: no hay zona pública de Route 53 para $DOMAIN. Despliego sin dominio propio."
  unset DOMAIN CERT_ARN ZONE_ID; return 0
fi
echo "Zona Route 53 de $DOMAIN: $ZONE_ID"

CERT_ARN=$("${ACM[@]}" list-certificates --certificate-statuses ISSUED PENDING_VALIDATION \
  --query "CertificateSummaryList[?DomainName=='$DOMAIN'] | sort_by(@, &Status) | [0].CertificateArn" --output text)
if [[ -z "$CERT_ARN" || "$CERT_ARN" == "None" ]]; then
  CERT_ARN=$("${ACM[@]}" request-certificate --domain-name "$DOMAIN" \
    --subject-alternative-names "www.$DOMAIN" --validation-method DNS \
    --idempotency-token seabuilds --query CertificateArn --output text)
  echo "Certificado pedido: $CERT_ARN"
fi

status() { "${ACM[@]}" describe-certificate --certificate-arn "$CERT_ARN" --query Certificate.Status --output text; }

if [[ "$(status)" != "ISSUED" ]]; then
  # ACM tarda unos segundos en generar los registros de validación
  RECS=""
  for _ in $(seq 1 12); do
    RECS=$("${ACM[@]}" describe-certificate --certificate-arn "$CERT_ARN" \
      --query "Certificate.DomainValidationOptions[].ResourceRecord.[Name,Type,Value]" --output text | grep -v '^None' | sort -u || true)
    [[ $(wc -l <<<"$RECS") -ge 2 ]] && break
    sleep 5
  done
  CHANGES=$(awk 'NF==3 {printf "%s{\"Action\":\"UPSERT\",\"ResourceRecordSet\":{\"Name\":\"%s\",\"Type\":\"%s\",\"TTL\":300,\"ResourceRecords\":[{\"Value\":\"%s\"}]}}", (n++ ? "," : ""), $1, $2, $3}' <<<"$RECS")
  CHANGES="{\"Changes\":[$CHANGES]}"
  aws route53 change-resource-record-sets --hosted-zone-id "$ZONE_ID" --change-batch "$CHANGES" >/dev/null
  echo "Registros de validación del certificado creados en Route 53. Esperando a ACM (hasta $CERT_WAIT_MIN min)..."
  for _ in $(seq 1 $((CERT_WAIT_MIN * 3))); do
    [[ "$(status)" == "ISSUED" ]] && break
    sleep 20
  done
fi

if [[ "$(status)" == "ISSUED" ]]; then
  echo "Certificado emitido: $CERT_ARN"
  export DOMAIN CERT_ARN ZONE_ID
else
  echo "AVISO: el certificado de $DOMAIN sigue en $(status) (¿los NS de DonDominio aún propagan?)."
  echo "       Despliego sin dominio propio; vuelve a lanzar 'bash actualizar.sh' en un rato."
  unset DOMAIN CERT_ARN ZONE_ID
fi
