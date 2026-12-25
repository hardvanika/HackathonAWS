"""Web y API en el ordenador, con AWS simulado: python sea/tests/local.py <carpeta sea-web> [puerto]
El código de confirmación de cualquier cuenta es 123456. jefe@sea.test administra todo."""
import base64
import json
import mimetypes
import os
import sys
import time
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

HERE = Path(__file__).parents[1]
WEB, PORT = Path(sys.argv[1]), int(sys.argv[2]) if len(sys.argv) > 2 else 8000
for k in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
    os.environ.pop(k, None)
os.environ.update(TABLE="t", MEDIA_BUCKET="media-sea", CV_BUCKET="cv-sea", TALENT="true", AWS_DEFAULT_REGION="eu-north-1", AWS_REGION="eu-north-1", SES_FROM="hola@sea.test",
                  AWS_ACCESS_KEY_ID="x", AWS_SECRET_ACCESS_KEY="x", ADMIN_EMAILS="jefe@sea.test", JOBS_FUNCTION="jobs", LOGIN_DOMAIN="login.sea.test")
from moto import mock_aws  # noqa: E402

mock_aws().start()
import boto3  # noqa: E402

idp = boto3.client("cognito-idp")
pool = idp.create_user_pool(PoolName="sea", UsernameAttributes=["email"], AutoVerifiedAttributes=["email"], Policies={"PasswordPolicy": {
    "MinimumLength": 8, "RequireLowercase": False, "RequireUppercase": False, "RequireNumbers": False, "RequireSymbols": False}})["UserPool"]["Id"]
client = idp.create_user_pool_client(UserPoolId=pool, ClientName="web")["UserPoolClient"]["ClientId"]
os.environ.update(USER_POOL_ID=pool, USER_POOL_CLIENT_ID=client)
sys.path.insert(0, str(HERE / "backend"))
import app  # noqa: E402
import core  # noqa: E402

core.ddb_client.create_table(
    TableName="t", BillingMode="PAY_PER_REQUEST",
    AttributeDefinitions=[{"AttributeName": a, "AttributeType": "S"} for a in ("PK", "SK", "GSI1PK", "GSI1SK")],
    KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
    GlobalSecondaryIndexes=[{"IndexName": "GSI1", "Projection": {"ProjectionType": "ALL"}, "KeySchema": [
        {"AttributeName": "GSI1PK", "KeyType": "HASH"}, {"AttributeName": "GSI1SK", "KeyType": "RANGE"}]}])
for b in ("media-sea", "cv-sea"):
    core.s3.create_bucket(Bucket=b, CreateBucketConfiguration={"LocationConstraint": "eu-north-1"})
core._params.update(at=time.time() + 1e9, v={"site_url": f"http://localhost:{PORT}"})
core.ses.send_email = lambda **k: print("CORREO", k["Destination"]["ToAddresses"], k["Content"]["Simple"]["Subject"]["Data"], flush=True)
app.lam.invoke = lambda **k: app.jobs(json.loads(k["Payload"]), None)
ROUTES = {"/": WEB / "home", "/profile/": WEB / "profile", "/event-admin/": WEB / "event-admin", "/site-edit/": WEB / "site-edit", "/talent/": WEB / "talent",
          "/admin/": WEB / "admin"}


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def out(self, code, body, ctype="application/json", extra=None):
        self.send_response(code)
        for k, v in {"content-type": ctype, "content-length": str(len(body)), **(extra or {})}.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def any(self):
        u, raw = urlsplit(self.path), self.rfile.read(int(self.headers.get("content-length") or 0))
        if u.path == "/_cognito":
            return self.cognito(raw)
        if u.path == "/_s3":
            return self.upload(raw)
        if u.path.startswith("/api/"):
            ctx = {"http": {"method": self.command, "path": u.path}}
            tok = self.headers.get("authorization")
            if tok:
                p = tok.split(".")[1]
                c = json.loads(base64.urlsafe_b64decode(p + "=" * (-len(p) % 4)))
                user = idp.admin_get_user(UserPoolId=pool, Username=c["sub"])
                at = {a["Name"]: a["Value"] for a in user["UserAttributes"]}
                ctx["authorizer"] = {"jwt": {"claims": {"sub": at["sub"], "email": at["email"], "email_verified": "true",
                                                        "cognito:username": user["Username"]}}}
            r = app.handler({"requestContext": ctx, "rawPath": u.path, "queryStringParameters": dict(parse_qsl(u.query)),
                             "headers": {k.lower(): v for k, v in self.headers.items()}, "body": raw.decode()}, None)
            b = base64.b64decode(r["body"]) if r["isBase64Encoded"] else r["body"].encode()
            return self.out(r["statusCode"], b, r["headers"].pop("content-type"), r["headers"])
        if u.path.startswith("/media/"):
            return self.out(200, core.s3.get_object(Bucket="media-sea", Key=u.path[1:])["Body"].read(), "image/jpeg")
        if u.path.startswith("/_cv/"):  # el enlace firmado, que en AWS va directo a S3
            return self.out(200, core.s3.get_object(Bucket="cv-sea", Key=u.path[5:])["Body"].read(), "application/pdf")
        if u.path == "/sea-api.js":
            return self.out(200, (HERE / "web/sea-api.js").read_bytes(), "text/javascript")
        base = max((k for k in ROUTES if u.path.startswith(k)), key=len)
        f = ROUTES[base] / (u.path[len(base):] or "index.html")
        if not f.is_file():
            return self.out(404, b"no")
        self.out(200, f.read_bytes(), mimetypes.guess_type(f.name)[0] or "application/octet-stream")

    do_GET = do_POST = do_PUT = do_DELETE = any

    def cognito(self, raw):
        action, d = self.headers["x-amz-target"].split(".")[1], json.loads(raw)
        name = "".join("_" + c.lower() if c.isupper() else c for c in action).lstrip("_")
        try:
            if action == "ConfirmSignUp" and d["ConfirmationCode"] != "123456":
                return self.out(400, b'{"__type":"CodeMismatchException"}')
            r = getattr(idp, name)(**d)
            r.pop("ResponseMetadata", None)
            self.out(200, json.dumps(r, default=str).encode())
        except Exception as e:
            code = getattr(e, "response", {}).get("Error", {}).get("Code", type(e).__name__)
            print("cognito", action, repr(e)[:200], flush=True)
            self.out(400, json.dumps({"__type": code}).encode())

    def upload(self, raw):
        m = BytesParser().parsebytes(b"Content-Type: " + self.headers["content-type"].encode() + b"\r\n\r\n" + raw)
        f = {p.get_param("name", header="content-disposition"): p.get_payload(decode=True) for p in m.get_payload()}
        core.s3.put_object(Bucket="media-sea" if f["key"].startswith(b"media/") else "cv-sea", Key=f["key"].decode(), Body=f["file"])
        self.out(204, b"")


print(f"http://localhost:{PORT}", flush=True)
ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
