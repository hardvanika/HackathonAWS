# Plataforma de participantes · Hackathon AWS Student Builder Group at UC3M x SEA

Portal donde cada participante ve la agenda y los enlaces (Meetup, Builder Center, consola), marca los pasos previos, forma equipo y entrega repo + demo. La organización tiene un panel con todo.

## Arquitectura (serverless, cuenta de SEA, eu-south-2)

```
Navegador ──► CloudFront ──┬─► S3 (landing + /app/)
                           └─► /api/* ─► API Gateway HTTP ─► Lambda (Python) ─► DynamoDB
Navegador ──► Cognito (login con código por email, enviado con SES)
Cuenta AWS del participante: stack "hackathon-checkin" ─► POST /api/checkin (MFA root, presupuesto)
```

| Pieza | Para qué | Coste estimado |
|---|---|---|
| S3 + CloudFront | Web estática (landing y portal) | ~0 € (free tier) |
| Cognito Essentials | Login sin contraseña, grupo `admins` | 0 € hasta 10.000 usuarios activos/mes |
| SES | Códigos de acceso (y avisos) | ~0,10 € / 1.000 emails |
| API Gateway HTTP + Lambda | API | ~0 € |
| DynamoDB on-demand | Datos | ~0 € |
| Route 53 (opcional) | Dominio propio | 0,50 €/mes + dominio |

## Estructura

- `template.yaml`: toda la infraestructura (SAM).
- `backend/app.py`: la API (una Lambda con router).
- `frontend/app/index.html`: el portal (HTML + JS sin dependencias). La landing de `../web/index.html` se sube a la raíz.
- `checker/checkin.yaml`: plantilla que cada participante lanza en **su** cuenta para demostrar que hizo los pasos de consola.
- `deploy.sh`: despliegue en un comando.

## Antes de desplegar (una vez)

1. Activar la región eu-south-2 en la cuenta (es opt-in) si no lo está.
2. **SES**: verificar el dominio (o, mientras tanto, un email) y **pedir salida del sandbox** (Account dashboard > Request production access). Sin eso solo llegan emails a direcciones verificadas. Tarda ~24 h: pedirlo ya.
3. Instalar AWS CLI y SAM CLI.

## Desplegar

```bash
SES_IDENTITY_ARN=arn:aws:ses:eu-south-2:<cuenta>:identity/<dominio-o-email> \
SES_FROM=<remitente> ./deploy.sh
```

Con dominio propio añade `DOMAIN=... CERT_ARN=<ACM en us-east-1> ZONE_ID=<Route 53>`.

## Dominio propio (seabuilds.com)

`actualizar.sh` ya lo hace solo con `DOMAIN=seabuilds.com` (por defecto) a través de `dominio.sh`:

1. Busca la zona pública de Route 53 de `seabuilds.com` (creada a mano; sus 4 NS están puestos en DonDominio).
2. Pide o reutiliza el certificado ACM en **us-east-1** para `seabuilds.com` y `www.seabuilds.com`, crea los CNAME de validación en la zona y espera a que salga emitido (hasta 15 min, `CERT_WAIT_MIN`).
3. Despliega con el dominio: alias en CloudFront, registros A/AAAA para los dos nombres y redirección 301 de `www` al dominio sin `www`.

Si los NS aún no han propagado y el certificado no sale a tiempo, despliega solo en la URL de CloudFront y avisa: basta con relanzar `bash actualizar.sh` más tarde. La URL `https://db1470yzxtmai.cloudfront.net/` sigue funcionando siempre (los QR de los pósters apuntan ahí). Para desplegar sin dominio: `DOMAIN= bash actualizar.sh`.

Cognito no usa URLs de retorno (login con la API, sin Hosted UI) y el frontend usa rutas relativas, así que no hay que tocar nada más.

Después: regístrate en `/app/` y hazte admin con el comando que imprime el script. En **Panel de organización > Configuración** se rellenan enlaces, agenda, hora de cierre y aviso, sin redesplegar.

## Meetup → plataforma

La gente se apunta con su **nombre completo** en Meetup y en la plataforma (decisión de Ivan, 23 nov). Exporta la lista de asistentes de Meetup (CSV) y pégala en **Importar Meetup**: se cruza por nombre (sin tildes, mayúsculas ni espacios de más) y, si el CSV trae emails, también por email. Quien se registre después de la importación se marca solo.

## Comprobación de la cuenta de AWS

El botón **Comprobar mi cuenta** abre CloudFormation en la cuenta del participante con la plantilla `checker/checkin.yaml` y su token ya relleno. Crea una Lambda de solo lectura que mira:

- `mfaRoot`: MFA activado en root (`iam:GetAccountSummary`).
- `budget`: hay al menos un presupuesto en AWS Budgets.

Y envía solo esos booleanos y el ID de cuenta. No damos acceso a su cuenta a nadie. Además demuestra que la cuenta funciona y saben desplegar. Para añadir más pasos, añade la comprobación en la plantilla y su clave en `requiredChecks` (configuración).

Límite honesto: un participante con mala fe podría llamar a `/api/checkin` a mano con su token. Para un hackathon es suficiente.

## Pendiente de confirmar

- Enlaces: Meetup, Builder Center, registro AWS, guía de IA.
- Agenda por horas, hora de cierre de entregas.
- Qué pasos de consola son obligatorios (ahora: MFA root + presupuesto).
- Probar que el quick-create de CloudFormation en eu-west-1 carga la plantilla del bucket de eu-south-2.
- Probar el login con código por email en la región (Cognito Essentials + SES).
