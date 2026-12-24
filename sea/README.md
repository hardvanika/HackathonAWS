# Plataforma de SEA

Servidor de la web de SEA, aparte de la plataforma del hackathon. Todo cuelga de una sola dirección: `/` (web), `/profile/`, `/event-admin/` y `/api/`.

- `template.yaml`: S3 + CloudFront, Cognito, API Gateway, dos Lambdas (API y tareas cada hora), DynamoDB. Stack `sea-pruebas`, en `eu-north-1`.
- `backend/`: `app.py` (rutas), `correo.py` (SES), `calendario.py` (.ics y Luma), `pagos.py` (Stripe), `wallet.py` (Google y Apple).
- `web/sea-api.js`: cliente que usan las páginas (`window.SEA`).

## Desplegar

```bash
aws login
bash desplegar.sh      # WEB=carpeta con home/, profile/ y event-admin/ (por defecto, web-publicar/)
```

El script para si la cuenta no es la de SEA. No toca el stack del hackathon. Los administradores son los mismos que allí.

## Integraciones

| Qué | Cómo se activa |
| --- | --- |
| WhatsApp | Ya funciona: abre el chat con quien haya dado permiso |
| Calendario de Google y Apple | Ya funciona, por suscripción a un `.ics` |
| Google Sheets | Ya funciona: fórmula `IMPORTDATA` con un enlace secreto que se puede anular. No lleva teléfonos |
| Correo | Remitente verificado en SES (`SES_FROM=... bash desplegar.sh`) y salida del modo de prueba |
| Entrar con Google | Cliente OAuth web en Google Cloud con la dirección que da `desplegar.sh`; `bash claves.sh entrar-google` y desplegar otra vez |
| Portal de talento (CVs) | Apagado. `TALENT=true bash desplegar.sh` cuando haya aviso legal y política de privacidad |
| Luma | El enlace iCal del calendario de cada club (`SEA.setLuma`). No necesita Luma Plus |
| Stripe | `bash claves.sh stripe`. Solo acepta claves de prueba salvo `RealPayments=true` |
| Google Wallet | `bash claves.sh google ...` (cuenta de emisor, gratis) |
| Apple Wallet | `bash claves.sh apple ...` (cuenta de desarrollador, de pago) |

Los 10 puntos por asistencia (`POINTS_PER_EVENT`) son provisionales.

## Probar

```bash
pip install -r sea/tests/requirements.txt && pytest sea/tests
python sea/tests/local.py <carpeta de la web>   # web y API en el ordenador, con AWS simulado
```

`local.py` necesita que el navegador mande Cognito y S3 a `/_cognito` y `/_s3`.
