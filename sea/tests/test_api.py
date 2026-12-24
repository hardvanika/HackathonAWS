"""Pruebas de la API con AWS simulado (moto). Uso: pip install -r tests/requirements.txt && pytest sea/tests"""
import hashlib
import hmac
import io
import json
import os
import sys
import time
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from moto import mock_aws

sys.path.insert(0, str(Path(__file__).parents[1] / "backend"))
os.environ.update(TABLE="t", MEDIA_BUCKET="media-sea", CV_BUCKET="cv-sea", TALENT="true", AWS_DEFAULT_REGION="eu-north-1", AWS_REGION="eu-north-1", SES_FROM="hola@sea.test",
                  AWS_ACCESS_KEY_ID="x", AWS_SECRET_ACCESS_KEY="x", ADMIN_EMAILS="jefe@sea.test", JOBS_FUNCTION="jobs",
                  NOTIFY_EMAIL="equipo@sea.test")
TOMORROW = (datetime.now(timezone.utc) + timedelta(hours=20)).strftime("%Y-%m-%d")


@pytest.fixture
def api(monkeypatch):
    with mock_aws():
        import app
        import core
        import pagos
        core.ddb_client.create_table(
            TableName="t", BillingMode="PAY_PER_REQUEST",
            AttributeDefinitions=[{"AttributeName": a, "AttributeType": "S"} for a in ("PK", "SK", "GSI1PK", "GSI1SK")],
            KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
            GlobalSecondaryIndexes=[{"IndexName": "GSI1", "Projection": {"ProjectionType": "ALL"}, "KeySchema": [
                {"AttributeName": "GSI1PK", "KeyType": "HASH"}, {"AttributeName": "GSI1SK", "KeyType": "RANGE"}]}])
        for b in ("media-sea", "cv-sea"):
            core.s3.create_bucket(Bucket=b, CreateBucketConfiguration={"LocationConstraint": "eu-north-1"})
        core._secret = None
        core._params.update(at=time.time(), v={"site_url": "https://sea.test"})
        mails = []
        monkeypatch.setattr(core.ses, "send_email", lambda **k: mails.append(k))
        gone = []
        monkeypatch.setattr(app.cognito, "admin_delete_user", lambda **k: gone.append(k["Username"]))
        monkeypatch.setattr(app.cognito, "list_users", lambda **k: {"Users": [{"Username": "a"}, {"Username": "Google_1"}]})
        monkeypatch.setattr(app.lam, "invoke", lambda **k: app.jobs(json.loads(k["Payload"]), None))

        class A:
            params = core._params["v"]
            sent, deleted = mails, gone
            mod, pay = app, pagos

            def __call__(self, method, path, body=None, who=None, qs=None, headers=None, raw=None, code=200, claims=None):
                ctx = {"http": {"method": method, "path": "/api" + path}}
                if who:
                    ctx["authorizer"] = {"jwt": {"claims": {"sub": "id-" + who, "email": f"{who}@sea.test", "email_verified": "true", **(claims or {})}}}
                r = app.handler({"requestContext": ctx, "rawPath": "/api" + path, "queryStringParameters": qs,
                                 "headers": headers or {}, "body": raw if raw is not None else json.dumps(body or {})}, None)
                assert r["statusCode"] == code, r["body"]
                return json.loads(r["body"]) if "json" in r["headers"]["content-type"] else r

            def user(self, who, club="UC3M"):
                return self("POST", "/me/setup", {"name": who.title() + " Pérez", "university": club, "club": club, "consent": True}, who)

            def event(self, **k):
                return self("POST", "/events", {"title": "Taller", "date": TOMORROW, "from": "19:00", "to": "21:00", "club": "UC3M",
                                                "open": True, **k}, "jefe")
        a = A()
        a.user("jefe")
        yield a


def test_ficha(api):
    assert api("GET", "/me", who="ana")["complete"] is False
    api("PUT", "/me", {"bio": "x"}, "ana", code=409)
    api("POST", "/me/setup", {"name": "Ana", "university": "UC3M", "club": "UC3M"}, "ana", code=400)
    api.user("ana")
    me = api("PUT", "/me", {"linkedin": "linkedin.com/in/ana", "phone": "600 000 000", "role": "sea-admin", "club": "UPM",
                            "points": 99, "skills": ["AWS", "AWS", ""], "notify": {"newsletter": True}}, "ana")
    assert (me["linkedin"], me["phone"], me["role"], me["club"], me["points"]) == \
        ("https://linkedin.com/in/ana", "+34600000000", "member", "UC3M", 0)
    assert me["skills"] == ["AWS"] and me["notify"] == {"confirmations": True, "reminders": True, "newsletter": True}
    api("PUT", "/me", {"linkedin": "https://evil.test/linkedin.com/"}, "ana", code=400)
    api("PUT", "/me", {"website": "javascript:alert(1)"}, "ana", code=400)
    api("PUT", "/me", {"photo": "/media/id-otro/aa.jpg"}, "ana", code=400)
    p = api("POST", "/me/photo", {"type": "image/jpeg"}, "ana")
    assert api("PUT", "/me", {"photo": p["photo"]}, "ana")["photo"] == p["photo"]
    api("GET", "/me", code=401)


def test_club_y_telefonos(api):
    for u, c in (("ana", "UC3M"), ("leo", "UC3M"), ("eva", "UPM")):
        api.user(u, c)
        api("PUT", "/me", {"phone": "+34600000001", "whatsappOk": u == "ana", "degree": "=1+1"}, u)
    api("GET", "/clubs/UC3M/members", who="ana", code=403)
    api("POST", "/admin/roles", {"email": "leo@sea.test", "role": "club-admin"}, "ana", code=403)
    api("POST", "/admin/roles", {"email": "leo@sea.test", "role": "club-admin"}, "jefe", code=400)
    api("POST", "/admin/roles", {"email": "leo@sea.test", "role": "club-admin", "club": "UC3M"}, "jefe")
    m = {x["email"]: x for x in api("GET", "/clubs/UC3M/members", who="leo")["members"]}
    assert "phone" in m["ana@sea.test"] and "phone" not in m["leo@sea.test"] and "eva@sea.test" not in m
    api("GET", "/clubs/UPM/members", who="leo", code=403)
    s = api("POST", "/clubs/UC3M/export", who="leo")
    tok = s["url"].split("t=")[1]
    text = api("GET", "/sheet.csv", qs={"t": tok})["body"]
    assert "'=1+1" in text and "600000001" not in text and "eva@" not in text
    api("GET", "/sheet.csv", qs={"t": tok[:-1] + ("0" if tok[-1] != "0" else "1")}, code=404)
    api("DELETE", "/clubs/UC3M/export", who="leo")
    api("GET", "/sheet.csv", qs={"t": tok}, code=404)


def test_entrada_y_puerta(api):
    api.user("ana"), api.user("leo"), api.user("eva")
    e = api.event(capacity=1, modules={"waitlist": True, "submissions": True}, agenda=[{"time": "19:00", "title": "Inicio"}])
    t = api("POST", f"/events/{e['id']}/register", who="ana")["ticket"]
    assert t["qr"] == "SEA:" + t["id"] and api("POST", f"/events/{e['id']}/register", who="ana")["ticket"]["id"] == t["id"]
    assert api("GET", "/events")["events"][0]["left"] == 0
    w = api("POST", f"/events/{e['id']}/register", who="leo")["ticket"]
    assert w["status"] == "waiting" and w["qr"] == ""
    api("PUT", f"/tickets/{w['id']}", {"status": "ok"}, "jefe", code=409)
    api("POST", "/checkin", {"qr": w["id"]}, "jefe", code=409)
    api("POST", "/checkin", {"qr": t["qr"]}, "ana", code=403)
    api("POST", f"/events/{e['id']}/admins", {"email": "eva@sea.test", "on": True}, "jefe")
    assert [x["id"] for x in api("GET", "/me/managed", who="eva")["events"]] == [e["id"]]
    api("POST", f"/events/{e['id']}/admins", {"email": "ana@sea.test", "on": True}, "eva", code=403)
    assert api("POST", "/checkin", {"qr": t["qr"], "eventId": e["id"]}, "eva")["already"] is False
    assert api("POST", "/checkin", {"qr": t["qr"]}, "eva")["already"] is True
    api("POST", "/checkin", {"qr": t["qr"], "eventId": "otro"}, "eva", code=409)
    assert api("GET", "/me", who="ana")["points"] == 10
    api("POST", "/checkin", {"ticketId": t["id"], "undo": True}, "eva")
    assert api("GET", "/me", who="ana")["points"] == 0
    api("PUT", f"/events/{e['id']}/submission", {"team": "Los A", "repo": "github.com/a/b"}, "ana")
    r = api("POST", f"/events/{e['id']}/import", {"text": "Name,Email\nANA perez,\nNadie Más,"}, "eva")
    assert r == {"found": 2, "matched": 1}
    d = api("GET", f"/events/{e['id']}/admin", who="eva")
    ana = next(p for p in d["people"] if p["name"].startswith("Ana"))
    assert ana["imported"] and ana["team"] == "Los A" and d["submissions"][0]["repo"] == "https://github.com/a/b"
    api("PUT", f"/events/{e['id']}", {"capacity": 2}, "eva")
    api("PUT", f"/tickets/{w['id']}", {"status": "ok"}, "eva")
    assert api("GET", "/events")["events"][0]["left"] == 0
    api("PUT", f"/tickets/{w['id']}", {"status": "cancelled"}, "eva")
    assert api("GET", "/events")["events"][0]["left"] == 1 and api("GET", "/me/tickets", who="leo")["tickets"] == []
    api.sent.clear()
    assert api("POST", f"/events/{e['id']}/notify", {"to": "all", "subject": "Hola", "text": "Aviso", "test": False}, "eva", code=202)["sent"] == 1
    assert [m["Destination"]["ToAddresses"] for m in api.sent] == [["ana@sea.test"]]
    api("DELETE", f"/events/{e['id']}", who="jefe", code=409)
    api("DELETE", f"/me/tickets/{t['id']}", who="leo", code=404)
    api("DELETE", f"/me/tickets/{t['id']}", who="ana")
    api("DELETE", f"/events/{e['id']}", who="jefe")


def test_borrador_y_cerrado(api):
    api.user("ana")
    vacio = api.event(status="draft", date="", title="", **{"from": "", "to": ""})
    api("PUT", f"/events/{vacio['id']}", {"status": "open"}, "jefe", code=400)
    e = api.event(status="draft")
    assert api("GET", "/events")["events"] == [] and e["id"] not in api("GET", "/calendar.ics")["body"]
    api("POST", f"/events/{e['id']}/register", who="ana", code=404)
    api("PUT", f"/events/{e['id']}", {"status": "closed"}, "jefe")
    api("POST", f"/events/{e['id']}/register", who="ana", code=409)
    p = api.event(open=False, club="UPM")
    api("POST", f"/events/{p['id']}/register", who="ana", code=403)


def test_recordatorio_una_vez(api):
    import core
    api.user("ana")
    e = api.event(date="2099-01-01")
    api("POST", f"/events/{e['id']}/register", who="ana")
    api.sent.clear()
    api.mod.jobs({}, None)
    assert not api.sent
    soon = core.to_madrid(core.now() + timedelta(hours=20))
    api("PUT", f"/events/{e['id']}", {"date": f"{soon:%Y-%m-%d}", "from": f"{soon:%H:%M}", "to": ""}, "jefe")
    api.mod.jobs({}, None), api.mod.jobs({}, None)
    assert len(api.sent) == 1 and "See you soon" in api.sent[0]["Content"]["Simple"]["Subject"]["Data"]


def test_calendarios(api):
    import calendario
    import core
    assert core.to_utc("2027-01-14", "19:00").hour == 18 and core.to_utc("2027-07-14", "19:00").hour == 17
    api.user("ana")
    e = api.event(title="Café, té; y más " + "ñ" * 60)
    url = api("GET", "/me/calendar", who="ana")["url"]
    tok = url.split("t=")[1]
    assert e["id"] not in api("GET", "/my.ics", qs={"t": tok})["body"]
    api("POST", f"/events/{e['id']}/register", who="ana")
    ics = api("GET", "/my.ics", qs={"t": tok})["body"]
    assert e["id"] in ics and "Café\\, té\\; y" in ics and all(len(x.encode()) <= 75 for x in ics.split("\r\n"))
    back = calendario.parse(ics)[0]
    assert (back["title"], back["date"], back["from"], back["to"]) == (e["title"], e["date"], "19:00", "21:00")


def test_luma(api, monkeypatch):
    import calendario
    feed = ["BEGIN:VCALENDAR", "BEGIN:VEVENT", "UID:evt-1@events.lu.ma", f"DTSTART:{TOMORROW.replace('-', '')}T180000Z",
            "SUMMARY:Pitch", "DESCRIPTION:Get up-to-date information at: https://luma.com/abc123", "END:VEVENT", "END:VCALENDAR"]
    monkeypatch.setattr(calendario, "fetch_luma", lambda u: calendario.parse("\r\n".join(feed)))
    api("PUT", "/clubs/UC3M/luma", {"url": "https://169.254.169.254/x"}, "jefe", code=400)
    assert api("PUT", "/clubs/UC3M/luma", {"url": "webcal://api.lu.ma/ics/get?entity=calendar&id=cal-x"}, "jefe")["events"] == 1
    ev = api("GET", "/events")["events"][0]
    assert ev["lumaUrl"] == "https://luma.com/abc123" and ev["club"] == "UC3M"
    api.user("ana")
    assert api("POST", f"/events/{ev['id']}/register", who="ana", code=409)["url"] == ev["lumaUrl"]
    feed[1:7] = []
    api.mod.jobs({}, None)
    assert api("GET", "/events")["events"] == []


def test_formularios_y_newsletter(api):
    f = {"kind": "team", "name": "Eva", "email": "Eva@x.test", "message": "Hola", "department": "it", "consent": True}
    api("POST", "/forms", {**f, "consent": False}, code=400)
    api("POST", "/forms", f)
    assert len(api.sent) == 2
    assert api("GET", "/admin/forms", who="jefe", qs={"kind": "team"})["forms"][0]["email"] == "eva@x.test"
    api("GET", "/admin/forms", who="leo", qs={"kind": "team"}, code=403)
    api.sent.clear()
    api("POST", "/newsletter", {"email": "eva@x.test", "summit": True, "consent": True})
    tok = api.sent[0]["Content"]["Simple"]["Body"]["Text"]["Data"].split("t=")[1].split()[0]
    news = {"subject": "Hola", "text": "Uno\n\nDos", "test": False}
    api.sent.clear()
    assert api("POST", "/admin/newsletter", news, "jefe", code=202)["sending"] == 0 and not api.sent
    api("GET", "/newsletter/confirm", qs={"t": tok})
    api("POST", "/admin/newsletter", news, "jefe", code=202)
    un = api.sent[0]["Content"]["Simple"]["Headers"][0]["Value"].split("t=")[1].rstrip(">")
    api("GET", "/newsletter/confirm", qs={"t": un}, code=404)
    api("POST", "/newsletter/unsubscribe", qs={"t": un})
    assert api("POST", "/admin/newsletter", news, "jefe", code=202)["sending"] == 0
    for _ in range(4):
        api("POST", "/forms", f)
    api("POST", "/forms", f, code=429)


def test_pago(api, monkeypatch):
    api.user("ana"), api.user("leo")
    e = api.event(priceCents=500, capacity=1)
    api("POST", f"/events/{e['id']}/register", who="ana", code=501)
    api.params["stripe_key"] = "sk_live_x"
    api("POST", f"/events/{e['id']}/register", who="ana", code=501)  # una clave real no vale en pruebas
    api.params.update(stripe_key="sk_test_x", stripe_webhook="whsec_x")
    made = {}

    def fake(method, path, data=None, idem=None):
        if method == "POST":
            made.update(id="cs_test_1", url="https://checkout.stripe.com/x", payment_status="unpaid", status="open",
                        metadata={k: data[f"metadata[{k}]"] for k in ("event", "uid", "ticket")})
        return dict(made)
    monkeypatch.setattr(api.pay, "call", fake)
    assert api("POST", f"/events/{e['id']}/register", who="ana")["checkoutUrl"] == made["url"]
    api("POST", f"/events/{e['id']}/register", who="leo", code=409)
    assert api("GET", "/me/tickets", who="ana")["tickets"][0]["qr"] == ""
    api("POST", "/me/payments", {"session": "cs_test_1"}, "ana", code=409)

    def hook(kind, sess, key="whsec_x", code=200):
        raw, t = json.dumps({"type": kind, "data": {"object": sess}}), int(time.time())
        mac = hmac.new(key.encode(), f"{t}.{raw}".encode(), hashlib.sha256).hexdigest()
        api("POST", "/stripe/webhook", raw=raw, headers={"stripe-signature": f"t={t},v1={mac}"}, code=code)
    hook("checkout.session.completed", {**made, "payment_status": "paid"}, key="otra", code=400)
    hook("checkout.session.expired", made)
    assert api("GET", "/events")["events"][0]["left"] == 1
    api("POST", f"/events/{e['id']}/register", who="ana")
    made.update(payment_status="paid", payment_intent="pi_1", amount_total=500)
    api("POST", "/me/payments", {"session": "cs_test_1"}, "leo", code=404)
    n = len(api.sent)
    hook("checkout.session.completed", made)
    assert api("POST", "/me/payments", {"session": "cs_test_1"}, "ana")["ticket"]["status"] == "ok"
    assert len(api.sent) == n + 1  # una sola confirmación aunque Stripe avise y la persona vuelva
    tid = api("GET", "/me/tickets", who="ana")["tickets"][0]["id"]
    api("DELETE", f"/me/tickets/{tid}", who="ana", code=409)


def test_wallets(api):
    import base64
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding, rsa
    from cryptography.x509.oid import NameOID
    api.user("ana")
    t = api("POST", f"/events/{api.event(place='Aula 1')['id']}/register", who="ana")["ticket"]
    api("GET", f"/me/tickets/{t['id']}/wallet/google", who="ana", code=501)
    k = rsa.generate_private_key(65537, 2048)
    pem = k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
    n = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "x")])
    d = datetime.now(timezone.utc)
    cert = x509.CertificateBuilder().subject_name(n).issuer_name(n).public_key(k.public_key()).serial_number(1) \
        .not_valid_before(d).not_valid_after(d + timedelta(days=1)).sign(k, hashes.SHA256()).public_bytes(serialization.Encoding.PEM).decode()
    api.params.update(google_issuer="338", google_sa=json.dumps({"client_email": "a@b", "private_key": pem}),
                      apple_cert=cert, apple_key=pem, apple_wwdr=cert, apple_pass_type="pass.sea", apple_team="T")
    url = api("GET", f"/me/tickets/{t['id']}/wallet/google", who="ana")["url"]
    h, p, s = url.split("/save/")[1].split(".")
    b = lambda x: base64.urlsafe_b64decode(x + "=" * (-len(x) % 4))
    k.public_key().verify(b(s), f"{h}.{p}".encode(), padding.PKCS1v15(), hashes.SHA256())
    assert json.loads(b(p))["payload"]["eventTicketObjects"][0]["barcode"]["value"] == t["qr"]
    link = api("GET", f"/me/tickets/{t['id']}/wallet/apple", who="ana")["url"]
    r = api("GET", "/pass.pkpass", qs={"t": link.split("t=")[1]})
    z = zipfile.ZipFile(io.BytesIO(base64.b64decode(r["body"])))
    man = json.loads(z.read("manifest.json"))
    assert all(hashlib.sha1(z.read(f)).hexdigest() == v for f, v in man.items()) and len(z.read("signature")) > 500


def test_google_es_la_misma_persona(api):
    google = {"sub": "id-google", "name": "Ana G", "email": "Ana@sea.test"}
    first = api("GET", "/me", who="ana", claims=google)
    assert (first["complete"], first["name"]) == (False, "Ana G")
    api("GET", "/me", who="ana", claims={**google, "email_verified": "false"}, code=403)
    api.user("ana")
    me = api("GET", "/me", who="ana", claims=google)
    assert me["complete"] and me["id"] == "id-ana" and me["email"] == "ana@sea.test"
    api("DELETE", "/me", who="ana", claims=google)
    assert api.deleted == ["a", "Google_1"] and api("GET", "/me", who="ana")["complete"] is False


def test_contenido(api):
    api.user("ana")
    ok = {"items": [{"title": "Hola: qué tal", "topic": "Madrid", "url": "https://a.test/x", "photo": "/media/content/ab.jpg"}]}
    assert api("GET", "/content") == {"content": {}}
    api("PUT", "/content/newsletter", {"data": ok, "version": 0}, "ana", code=403)
    api("PUT", "/content/otra", {"data": ok, "version": 0}, "jefe", code=404)
    for bad in ({"url": "javascript:alert(1)"}, {"text": " java\tscript:alert(1)"}, {"links": [{"href": "//evil.test"}]}, {"photo": "x\" onerror="}):
        api("PUT", "/content/newsletter", {"data": bad, "version": 0}, "jefe", code=400)
    assert api("PUT", "/content/newsletter", {"data": ok, "version": 0}, "jefe")["version"] == 1
    assert api("PUT", "/content/newsletter", {"data": ok, "version": 0}, "jefe", code=409)["code"] == "stale"
    assert api("GET", "/content")["content"]["newsletter"]["data"] == ok
    for n in range(1, 23):
        api("PUT", "/content/newsletter", {"data": {"n": n}, "version": n}, "jefe")
    h = api("GET", "/content/newsletter/history", who="jefe")["history"]
    assert [x["version"] for x in h] == list(range(23, 3, -1)) and h[0]["by"] == "Jefe Pérez"
    assert api("GET", "/content/newsletter/history/4", who="jefe")["data"] == {"n": 3}
    api("GET", "/content/newsletter/history/1", who="jefe", code=404)
    api("GET", "/content/newsletter/history", who="ana", code=403)
    api("PUT", "/content/texts", {"data": {"a": "ñ" * 145_000}, "version": 0}, "jefe")
    api("PUT", "/content/texts", {"data": {"a": "ñ" * 155_000}, "version": 1}, "jefe", code=413)
    api("POST", "/content/photo", {"type": "image/jpeg"}, "ana", code=403)
    assert api("POST", "/content/photo", {"type": "image/jpeg"}, "jefe")["photo"].startswith("/media/content/")


def cv(api, who, data=b"%PDF-1.4 /Type /Pages /Type /Page x", code=200):
    p = api("POST", "/me/cv", who=who)
    api.mod.s3.put_object(Bucket="cv-sea", Key=p["fields"]["key"], Body=data)
    return api("PUT", "/me/cv", {"key": p["fields"]["key"], "name": "mi cv.pdf"}, who, code=code)


def test_vista_de_admin(api):
    for kind in ("team", "contact"):
        api("POST", "/forms", {"kind": kind, "name": "Eva", "email": "ana@sea.test", "message": "Hola", "consent": True})
    f = api("GET", "/admin/forms", who="jefe", qs={"kind": "team"})["forms"][0]
    assert (f["status"], f["note"], f["answeredAt"]) == ("new", "", "")
    api.user("ana"), api.user("leo", "UPM")
    api.sent.clear()
    url = f"/admin/forms/team/{f['id']}"
    api("PUT", url, {"status": "accepted"}, "ana", code=403), api("PUT", url, {"status": "done"}, "jefe", code=400)
    api("PUT", "/admin/forms/contact/" + f["id"], {"status": "done"}, "jefe", code=404)
    g = api("PUT", url, {"status": "accepted", "note": "Encaja en IT"}, "jefe")["form"]
    assert (g["status"], g["note"], g["by"], g["id"]) == ("accepted", "Encaja en IT", "Jefe Pérez", f["id"]) and g["answeredAt"]
    assert api("PUT", url, {"note": "x"}, "jefe")["form"]["answeredAt"] == g["answeredAt"]
    assert api("PUT", url, {"status": "new"}, "jefe")["form"]["answeredAt"] == "" and not api.sent
    mine = api("GET", "/me/export", who="ana")["forms"]
    assert len(mine) == 2 and not any({"note", "by"} & set(x) for x in mine)
    api("PUT", "/me", {"phone": "+34600000001"}, "ana")
    role = lambda who, by="jefe", code=200, **d: api("POST", "/admin/roles", {"email": f"{who}@sea.test", **d}, by, code=code)
    role("acme", role="company", company="Acme")
    api("GET", "/me", who="acme")
    api("GET", "/admin/people", who="ana", code=403)
    everyone = {x["email"]: x for x in api("GET", "/admin/people", who="jefe")["people"]}
    assert set(everyone) == {f"{u}@sea.test" for u in ("jefe", "ana", "leo", "acme")}
    assert everyone["jefe@sea.test"]["fixed"] is True and "fixed" not in everyone["ana@sea.test"]
    assert everyone["acme@sea.test"]["company"] == "Acme" and "phone" not in everyone["ana@sea.test"]
    role("ana", role="sea-admin")
    assert role("jefe", "ana", 409, role="member")["code"] == "fixed_admin"
    assert role("ana", "ana", 409, role="member")["code"] == "is_you"
    role("leo", "ana", role="club-admin", club="UPM")
    log = api.mod.query("ROLELOG")
    assert [(x["by"], x["member"], x["from"], x["to"]) for x in log[-1:]] == [("id-ana", "id-leo", "member", "club-admin")]


def test_revision_de_talento(api, monkeypatch):
    mails = []
    monkeypatch.setattr(api.mod.correo, "send", lambda to, subject, *a, **k: mails.append((to, subject)) or True)
    api.user("ana")
    api("PUT", "/me", {"partnersOk": True}, "ana")
    cv(api, "ana")
    form = {"kind": "company", "company": "Acme", "name": "Leo", "email": "acme@sea.test", "message": "Hola", "consent": True}
    api("POST", "/forms", form)
    api("GET", "/talent/review", who="ana", code=403)
    r = api("GET", "/talent/review", who="jefe")
    assert [(x["name"], x["review"]["status"]) for x in r["people"]] == [("Ana Pérez", "pending")]
    assert not {"email", "cv", "phone"} & set(r["people"][0])
    co = r["companies"][0]
    assert (co["company"], co["status"]) == ("Acme", "pending")
    api("PUT", f"/talent/companies/{co['id']}", {"status": "approved"}, "ana", code=403)
    api("PUT", f"/talent/companies/{co['id']}", {"status": "approved"}, "jefe")
    assert api("GET", "/me", who="acme")["role"] == "company"
    seen = lambda: [x["name"] for x in api("GET", "/talent", who="acme")["members"]]
    look = lambda status, note="", who="jefe", code=200: api("PUT", "/talent/id-ana/review", {"status": status, "note": note}, who, code=code)
    assert seen() == []
    look("approved", who="ana", code=403), look("approved", who="acme", code=403), look("changes", code=400)
    look("approved")
    assert seen() == ["Ana P."] and api("GET", "/me", who="ana")["review"] == {"status": "approved", "note": ""}
    # un cambio de verdad la marca para volver a mirarla; esconderla y enseñarla, no
    api("PUT", "/me", {"partnersOk": False}, "ana")
    api("PUT", "/me", {"partnersOk": True, "bio": "x", "review": {"status": "x"}}, "ana")
    edited = lambda: api("GET", "/talent/review", who="jefe")["people"][0]["review"]["edited"]
    assert not edited() and seen() == ["Ana P."]
    api("PUT", "/me", {"headline": "Otra"}, "ana")
    assert edited() and seen() == ["Ana P."]
    look("approved")
    assert not edited()
    look("changes", "Cuenta qué has hecho")
    assert seen() == [] and api("GET", "/me", who="ana")["review"]["note"] == "Cuenta qué has hecho"
    assert api("PUT", "/me", {"partnersOk": True}, "ana")["review"]["status"] == "pending"
    api("PUT", f"/talent/companies/{co['id']}", {"status": "declined"}, "jefe")
    api("GET", "/talent", who="acme", code=403)
    assert api("GET", "/talent/review", who="jefe")["companies"][0]["status"] == "declined"
    assert [m for m in mails if m[0] == "acme@sea.test"][-1][1] == "You can search for talent at SEA"
    assert [m[1] for m in mails if m[0] == "ana@sea.test"] == ["Your talent card is out", "Your talent card needs a change"]
    # una solicitud con el email de un admin no le quita el puesto
    api("POST", "/admin/roles", {"email": "ana@sea.test", "role": "club-admin", "club": "UC3M"}, "jefe")
    api("POST", "/forms", {**form, "email": "ana@sea.test"})
    other = next(x for x in api("GET", "/talent/review", who="jefe")["companies"] if x["email"] == "ana@sea.test")
    api("PUT", f"/talent/companies/{other['id']}", {"status": "approved"}, "jefe", code=409)


def test_talento(api, monkeypatch):
    objects = lambda: api.mod.s3.list_objects_v2(Bucket="cv-sea").get("Contents", [])
    api.user("ana"), api.user("leo")
    api("PUT", "/me", {"partnersOk": True}, "ana")
    api("POST", "/admin/roles", {"email": "acme@sea.test", "role": "company", "company": "Acme"}, "jefe")
    api("GET", "/me", who="acme")
    assert api("GET", "/talent", who="acme")["members"] == []  # con permiso pero sin CV no sale
    cv(api, "ana", b"<html>", code=400)
    assert not objects()
    assert cv(api, "ana")["cv"]["pages"] == 1 and cv(api, "ana")["cv"]["name"] == "mi cv.pdf"
    assert len(objects()) == 1
    api("PUT", "/me/cv", {"key": objects()[0]["Key"]}, "leo", code=400)
    me = api("PUT", "/me", {"partnersOk": True, "talent": {"work": ["Internship"], "url": "github.com/a", "x": 1}}, "ana")
    assert "key" not in me["cv"] and me["talent"]["url"] == "https://github.com/a" and "x" not in me["talent"]
    api("GET", "/talent", who="leo", code=403), api("GET", "/talent", who="jefe", code=403)
    c = api("GET", "/me", who="acme")
    assert (c["complete"], c["role"], c["company"]) == (True, "company", "Acme")
    api("PUT", "/talent/id-ana/review", {"status": "approved"}, "jefe")
    t = api("GET", "/talent", who="acme")["members"]
    assert [x["name"] for x in t] == ["Ana P."] and not {"email", "phone", "cv", "photo", "linkedin"} & set(t[0])
    assert "ana@" not in json.dumps(t) and "Pérez" not in json.dumps(t)
    api("PUT", f"/talent/{t[0]['id']}/saved", {"saved": True}, "acme")
    assert api("GET", "/talent", who="acme")["members"][0]["saved"] is True
    d = {"role": "Backend", "work": "Internship", "message": "Hola"}
    api("POST", f"/talent/{t[0]['id']}/requests", d, "leo", code=403)
    r = api("POST", f"/talent/{t[0]['id']}/requests", d, "acme")["request"]
    assert (r["name"], r["email"], r["status"]) == ("Ana P.", "", "waiting")
    api("POST", f"/talent/{t[0]['id']}/requests", d, "acme", code=409)
    api("GET", f"/talent/requests/{r['id']}/cv", who="acme", code=404)
    api("PUT", f"/talent/requests/{r['id']}", {"status": "accepted"}, "acme", code=404)
    assert api("GET", "/talent/requests", who="ana")["requests"][0]["company"] == "Acme"
    api("PUT", f"/talent/requests/{r['id']}", {"status": "accepted"}, "ana")
    seen = api("GET", "/talent/requests", who="acme")["requests"][0]
    assert (seen["name"], seen["email"]) == ("Ana Pérez", "ana@sea.test")
    assert "X-Amz-Signature" in api("GET", f"/talent/requests/{r['id']}/cv", who="acme")["url"] or "Signature" in \
        api("GET", f"/talent/requests/{r['id']}/cv", who="acme")["url"]
    api("PUT", "/me", {"partnersOk": False}, "ana")
    api("GET", f"/talent/requests/{r['id']}/cv", who="acme", code=404)
    seen = api("GET", "/talent/requests", who="acme")["requests"][0]
    assert (seen["status"], seen["name"], seen["email"], seen["person"]) == ("closed", "Ana P.", "", "id-ana")
    api("DELETE", "/me/cv", who="ana")
    seen = api("GET", "/talent/requests", who="acme")["requests"][0]
    assert (seen["status"], seen["name"], seen["email"]) == ("closed", "Ana P.", "") and not objects()
    cv(api, "ana")
    api("PUT", "/me", {"partnersOk": True}, "ana")
    api("PUT", "/talent/id-ana/review", {"status": "approved"}, "jefe")
    r = api("POST", f"/talent/{t[0]['id']}/requests", d, "acme")["request"]
    api("PUT", f"/talent/requests/{r['id']}", {"status": "declined"}, "ana")
    assert api("POST", f"/talent/{t[0]['id']}/requests", d, "acme", code=409)["code"] == "declined"
    api("DELETE", "/me", who="ana")
    left = [i for i in api.mod.table.scan()["Items"] if "id-ana" in json.dumps(i, default=str) or "ana@" in json.dumps(i, default=str)]
    assert not left and not objects()
    monkeypatch.setattr(api.mod.talento, "TALENT", False)
    api("POST", "/me/cv", who="leo", code=501), api("GET", "/talent", who="acme", code=501)


def test_mis_datos(api):
    api.user("ana")
    e = api.event(capacity=5)
    api("POST", f"/events/{e['id']}/register", who="ana")
    api("POST", "/forms", {"kind": "member", "name": "Ana", "email": "ana@sea.test", "message": "x", "consent": True})
    x = api("GET", "/me/export", who="ana")
    assert x["profile"]["email"] == "ana@sea.test" and len(x["events"]) == 1 and len(x["forms"]) == 1
    api("DELETE", "/me", who="ana")
    assert api("GET", "/me", who="ana")["complete"] is False and api("GET", "/events")["events"][0]["left"] == 5
    left = [i for i in api.mod.table.scan()["Items"] if "ana" in json.dumps(i, default=str)]
    assert not left, left
    api("DELETE", "/me", who="jefe", code=409)
