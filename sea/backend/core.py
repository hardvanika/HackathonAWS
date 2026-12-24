"""Utilidades comunes: tabla, errores, firmas, fechas, claves de integraciones."""
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from datetime import date, datetime, timedelta, timezone

import boto3
from boto3.dynamodb.conditions import Key
from boto3.dynamodb.types import TypeSerializer
from botocore.config import Config
from botocore.exceptions import ClientError

TABLE = os.environ["TABLE"]
POOL = os.environ.get("USER_POOL_ID", "")
CLIENT_ID = os.environ.get("USER_POOL_CLIENT_ID", "")
REGION = os.environ.get("AWS_REGION", "eu-north-1")
MEDIA_BUCKET = os.environ.get("MEDIA_BUCKET", "")
CV_BUCKET = os.environ.get("CV_BUCKET", "")
TALENT = os.environ.get("TALENT", "false") == "true"
SES_FROM = os.environ.get("SES_FROM", "")
NOTIFY_EMAIL = os.environ.get("NOTIFY_EMAIL", "")
SSM_PREFIX = os.environ.get("SSM_PREFIX", "/sea/pruebas")
LOGIN_DOMAIN = os.environ.get("LOGIN_DOMAIN", "")  # vacío = sin Google
JOBS_FUNCTION = os.environ.get("JOBS_FUNCTION", "")
REAL_PAYMENTS = os.environ.get("REAL_PAYMENTS", "false") == "true"
ADMIN_EMAILS = {e.strip().lower() for e in os.environ.get("ADMIN_EMAILS", "").split(",") if e.strip()}

retry = Config(retries={"mode": "adaptive", "max_attempts": 6})
table = boto3.resource("dynamodb").Table(TABLE)
ddb_client = boto3.client("dynamodb")
cognito = boto3.client("cognito-idp")
ses = boto3.client("sesv2", config=retry)
ssm = boto3.client("ssm")
lam = boto3.client("lambda")
s3 = boto3.client("s3", region_name=REGION, endpoint_url=f"https://s3.{REGION}.amazonaws.com",
                  config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"}))
ser = TypeSerializer()

CLUBS = ["UC3M", "ICADE", "UPM", "UCJC", "UCM", "UE", "CUNEF", "Open Pool"]
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
URL_RE = re.compile(r"^https://[^\s<>\"']{4,400}$")


class HttpError(Exception):
    def __init__(self, status, msg, code="", **extra):
        super().__init__(msg)
        self.status, self.msg, self.code, self.extra = status, msg, code, extra


def now():
    return datetime.now(timezone.utc)


def now_iso():
    return now().isoformat(timespec="seconds")


def in_days(n):
    return int(time.time()) + n * 86400


# ---------------- tabla ----------------
def get(pk, sk):
    return table.get_item(Key={"PK": pk, "SK": sk}).get("Item")


def delete(pk, sk):
    table.delete_item(Key={"PK": pk, "SK": sk})


def query(pk, prefix=None, gsi=False, **kw):
    a, b = ("GSI1PK", "GSI1SK") if gsi else ("PK", "SK")
    cond = Key(a).eq(pk)
    if prefix:
        cond &= Key(b).begins_with(prefix)
    args = dict(KeyConditionExpression=cond, **kw)
    if gsi:
        args["IndexName"] = "GSI1"
    out = []
    while True:
        r = table.query(**args)
        out += r["Items"]
        if "LastEvaluatedKey" not in r:
            return out
        args["ExclusiveStartKey"] = r["LastEvaluatedKey"]


def update(pk, sk, values, cond=None):
    """SET de varios campos; con cond, falla con ConditionalCheckFailedException."""
    names = {f"#k{i}": k for i, k in enumerate(values)}
    vals = {f":v{i}": v for i, v in enumerate(values.values())}
    kw = {"ConditionExpression": cond} if cond else {}
    return table.update_item(
        Key={"PK": pk, "SK": sk},
        UpdateExpression="SET " + ", ".join(f"#k{i} = :v{i}" for i in range(len(values))),
        ExpressionAttributeNames=names, ExpressionAttributeValues=vals, ReturnValues="ALL_NEW", **kw)["Attributes"]


def tx(items):
    """TransactWriteItems con valores python."""
    out = []
    for kind, spec in items:
        s = dict(spec, TableName=TABLE)
        for f in ("Key", "Item", "ExpressionAttributeValues"):
            if f in s:
                s[f] = {k: ser.serialize(v) for k, v in s[f].items()}
        out.append({kind: s})
    ddb_client.transact_write_items(TransactItems=out)


def tx_reasons(e):
    return [r.get("Code") for r in e.response.get("CancellationReasons", [])]


def limit(key, times, seconds):
    """Como mucho `times` usos de `key` por ventana."""
    slot = int(time.time()) // seconds
    h = hashlib.sha256(key.encode()).hexdigest()[:32]
    n = table.update_item(
        Key={"PK": f"RATE#{h}#{slot}", "SK": "RATE"}, UpdateExpression="ADD n :o SET expires = :t",
        ExpressionAttributeValues={":o": 1, ":t": int(time.time()) + seconds * 2}, ReturnValues="UPDATED_NEW")
    if n["Attributes"]["n"] > times:
        raise HttpError(429, "Too many attempts. Please try again later.", "slow_down")


# ---------------- claves y firmas ----------------
_params = {"at": 0, "v": {}}


def param(name):
    """Claves de integraciones, en SSM Parameter Store (cifradas). Se releen cada 5 minutos."""
    if time.time() - _params["at"] > 300:
        found, args = {}, dict(Path=SSM_PREFIX, WithDecryption=True)
        try:
            while True:
                r = ssm.get_parameters_by_path(**args)
                found.update({p["Name"].rsplit("/", 1)[1]: p["Value"] for p in r["Parameters"]})
                if not r.get("NextToken"):
                    break
                args["NextToken"] = r["NextToken"]
        except ClientError as e:
            print("ssm:", e)
        _params.update(at=time.time(), v=found)
    return _params["v"].get(name, "")


def site():
    return param("site_url").rstrip("/")


_secret = None


def secret():
    """Clave de firma propia: se crea sola la primera vez y vive en la tabla."""
    global _secret
    if not _secret:
        try:
            table.put_item(Item={"PK": "CONFIG", "SK": "SECRET", "v": secrets.token_hex(32)},
                           ConditionExpression="attribute_not_exists(PK)")
        except ClientError as e:
            if e.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise
        _secret = table.get_item(Key={"PK": "CONFIG", "SK": "SECRET"}, ConsistentRead=True)["Item"]["v"].encode()
    return _secret


def sign(kind, *parts):
    body = base64.urlsafe_b64encode(json.dumps([kind, *parts]).encode()).decode().rstrip("=")
    return body + "." + hmac.new(secret(), body.encode(), hashlib.sha256).hexdigest()[:40]


def unsign(kind, token):
    try:
        body, mac = str(token).split(".")
        good = hmac.new(secret(), body.encode(), hashlib.sha256).hexdigest()[:40]
        if hmac.compare_digest(good.encode(), mac.encode()):
            k, *parts = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
            if k == kind:
                return parts
    except ValueError:
        pass
    raise HttpError(404, "This link is not valid any more.", "bad_link")


# ---------------- fechas (hora de Madrid) ----------------
def _last_sunday(y, m):
    d = date(y, m, 31)
    return d - timedelta(days=(d.weekday() + 1) % 7)


def madrid_offset(utc):
    y = utc.year
    a = datetime(y, 3, _last_sunday(y, 3).day, 1, tzinfo=timezone.utc)
    b = datetime(y, 10, _last_sunday(y, 10).day, 1, tzinfo=timezone.utc)
    return timedelta(hours=2 if a <= utc < b else 1)


def to_utc(day, hour):
    naive = datetime.fromisoformat(f"{day}T{hour or '00:00'}:00").replace(tzinfo=timezone.utc)
    guess = naive - timedelta(hours=1)
    return naive - madrid_offset(guess)


def to_madrid(utc):
    return utc + madrid_offset(utc)


def event_times(ev):
    """Inicio y fin en UTC. Sin hora de fin: dos horas. Si acaba antes de empezar, es del día siguiente."""
    a = to_utc(ev["date"], ev.get("from"))
    b = to_utc(ev["date"], ev["to"]) if ev.get("to") else a + timedelta(hours=2)
    return a, b if b > a else b + timedelta(days=1)
