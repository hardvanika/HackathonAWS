"""API de la plataforma de SEA (una Lambda con rutas) y sus tareas de fondo.

Tabla única:
  USER#<uid>    / PROFILE     ficha del miembro            GSI1: CLUB#<club> / nombre
  EMAIL#<email> / USER        email -> uid
  EVENT#<id>    / META        evento                       GSI1: EVENTS / fecha#hora
  EVENT#<id>    / REG#<uid>   inscripción                  GSI1: REGS#<uid> / id del evento
  EVENT#<id>    / WORK#<uid>, IMPORT   entregas y lista importada
  TICKET#<cod>  / REF         código del QR -> evento, uid
  FORM#<tipo>   / fecha#id    solicitudes de la web (caducan a los 12 meses)
  SUB#<email>   / NEWS        newsletter y Summit          GSI1: SUBS / email
  CONTENT       / <clave>     contenido publicado de la web; CONTENT#<clave> / V#<n> sus últimas versiones
  CLUB#<club>   / META        hoja de Google y calendario de Luma
  CONFIG        / SECRET      clave de firma               RATE#... límites de uso
"""
import base64
import csv
import io
import json
import re
import secrets
import time
import unicodedata
from datetime import datetime, timedelta
from html import escape

from boto3.dynamodb.conditions import Attr
from botocore.exceptions import ClientError

import calendario
import correo
import pagos
import talento
import wallet
from core import (ADMIN_EMAILS, CLIENT_ID, CLUBS, EMAIL_RE, JOBS_FUNCTION, LOGIN_DOMAIN, MEDIA_BUCKET, POOL, REGION, TALENT, URL_RE,
                  HttpError, cognito, delete, event_times, get, in_days, lam, limit, now, now_iso, query, s3, sign, site, table,
                  to_madrid, to_utc, tx, tx_reasons, unsign, update)

POINTS_PER_EVENT = 10  # provisional: SEA no ha cerrado los valores
HOLD = 31 * 60         # plaza reservada mientras se paga (Stripe exige 30 min como mínimo)
TEXT = {"name": 80, "headline": 120, "university": 80, "degree": 100, "year": 20, "bio": 1200}
LISTS = {"interests": 20, "skills": 20, "lookingFor": 10, "free": 21}
LINKS = ("linkedin", "github", "website")
BOOLS = ("whatsappOk", "partnersOk")
KINDS = ("club", "team", "member", "contact", "company")
PRIVATE = ("PK", "SK", "GSI1PK", "GSI1SK", "calVersion", "consentAt", "createdAt", "attended")


# ---------------- entrada y salida ----------------
def resp(status, body, ctype="application/json", headers=None):
    raw = isinstance(body, bytes)
    text = base64.b64encode(body).decode() if raw else \
        body if isinstance(body, str) else json.dumps(body, default=_json, ensure_ascii=False)
    return {"statusCode": status, "isBase64Encoded": raw, "body": text,
            "headers": {"content-type": ctype, "cache-control": "no-store", **(headers or {})}}


def _json(o):
    if isinstance(o, set):
        return sorted(o)
    return int(o) if o == int(o) else float(o)


def raw_body(event, size=100_000):
    b = (event.get("body") or "")
    b = base64.b64decode(b) if event.get("isBase64Encoded") else b.encode()
    if len(b) > size:
        raise HttpError(413, "That is too long.")
    return b


def body_of(event, size=100_000):
    try:
        d = json.loads(raw_body(event, size) or b"{}")
    except ValueError:
        d = None
    if not isinstance(d, dict):
        raise HttpError(400, "Bad request")
    return d


def ip_of(event):
    h = (event.get("headers") or {}).get("x-forwarded-for", "")
    ips = [x.strip() for x in h.split(",") if x.strip()]
    return ips[-2] if len(ips) > 1 else (ips or ["?"])[0]


def s(data, field, size, need=False):
    v = data.get(field)
    v = v.strip()[:size] if isinstance(v, str) else ""
    if need and not v:
        raise HttpError(400, f"Please fill in: {field}.", "missing_" + field)
    return v


def email_in(data):
    e = s(data, "email", 120).lower()
    if not EMAIL_RE.match(e):
        raise HttpError(400, "Please check the email address.", "bad_email")
    return e


def url_in(data, field):
    u = s(data, field, 400)
    if u and not re.match(r"^[a-z]+:", u, re.I):
        u = "https://" + u
    if u and not URL_RE.match(u):
        raise HttpError(400, f"Please use a full https:// address: {field}.", "bad_" + field)
    return u


def need_consent(data):
    if data.get("consent") is not True:
        raise HttpError(400, "Please accept the use of your details first.", "consent")


def link(path, *signed):
    return f"{site()}/api/{path}?t={sign(*signed)}"


# ---------------- quién llama ----------------
def claims_of(event):
    c = (((event.get("requestContext") or {}).get("authorizer") or {}).get("jwt") or {}).get("claims")
    if not c or not c.get("email"):
        raise HttpError(401, "Please sign in.", "signed_out")
    if str(c.get("email_verified")).lower() != "true":
        raise HttpError(403, "Please confirm your email first.", "email_not_confirmed")
    return c


class Me:
    def __init__(self, event):
        c = claims_of(event)
        self.email, self.name = c["email"].lower(), c.get("name", "")
        # Google y contraseña son dos accesos distintos en Cognito. El email, ya confirmado, dice que es la misma persona
        self.uid = (get(f"EMAIL#{self.email}", "USER") or {}).get("uid") or c["sub"]
        self.p = get(f"USER#{self.uid}", "PROFILE")
        self.role = "sea-admin" if self.email in ADMIN_EMAILS else (self.p or {}).get("role", "member")

    def profile(self):
        if not self.p:
            raise HttpError(409, "Please finish your profile first.", "incomplete")
        return self.p

    def runs(self, club):
        return self.role == "sea-admin" or (self.role == "club-admin" and club in CLUBS and (self.p or {}).get("club") == club)

    def need(self, club):
        if not self.runs(club):
            raise HttpError(403, "You do not have access to this.", "forbidden")

    def need_event(self, e, owner=False):
        """Quien lleva el club del evento, o su equipo de puerta y gestión (staff)."""
        if not self.runs(e["club"]) and (owner or self.uid not in (e.get("staff") or [])):
            raise HttpError(403, "You do not have access to this.", "forbidden")

    def need_sea(self):
        if self.role != "sea-admin":
            raise HttpError(403, "You do not have access to this.", "forbidden")


def card(p, role=None):
    out = {k: v for k, v in p.items() if k not in PRIVATE}
    out["photo"] = out.get("photo") or ""
    out["cv"] = talento.public_cv(p.get("cv"))
    out["events"] = p.get("attended", 0)
    if out.get("review"):
        out["review"] = {k: out["review"].get(k, "") for k in ("status", "note")}
    out["role"] = role or out.get("role", "member")
    return out


# ---------------- web pública ----------------
def config(event):
    from core import SES_FROM
    return resp(200, {"auth": {"region": REGION, "clientId": CLIENT_ID, "domain": LOGIN_DOMAIN}, "clubs": CLUBS, "features": {
        "email": bool(SES_FROM), "google": bool(LOGIN_DOMAIN), "talent": TALENT, "payments": bool(pagos.key()), "googleWallet": wallet.google_on(),
        "appleWallet": wallet.apple_on()}})


FORM = {"name": 80, "university": 80, "degree": 100, "role": 80, "club": 80, "company": 100, "department": 30, "hasClub": 80,
        "about": 80, "message": 4000}


def send_form(event):
    d = body_of(event)
    kind = d.get("kind")
    if kind not in KINDS:
        raise HttpError(400, "Bad request")
    if d.get("nickname"):  # campo trampa: solo lo rellenan los robots
        return resp(200, {"ok": True})
    need_consent(d)
    item = {k: s(d, k, n, need=k in ("name", "message")) for k, n in FORM.items()}
    item.update(email=email_in(d), link=url_in(d, "link"))
    limit("form:" + ip_of(event), 20, 3600)
    limit("form:" + item["email"], 5, 3600)
    at, fid = now_iso(), secrets.token_hex(4)
    table.put_item(Item={**{k: v for k, v in item.items() if v}, "PK": f"FORM#{kind}", "SK": f"{at}#{fid}", "kind": kind,
                         "at": at, "expires": in_days(365)})
    label = {"club": "Your club's application", "team": "Your team application", "member": "Your application",
             "contact": "Your message", "company": "Your request"}[kind]
    correo.send(item["email"], f"{label} is with us", [
        f"Hi {item['name'].split()[0]},", "Thanks for writing to SEA. We have what you sent us and a person from the team will read it.",
        "If you want to add something, reply to this email."])
    correo.notify_team(f"New form: {kind}, {item['name']}", [f"{k}: {v}" for k, v in item.items() if v], reply_to=item["email"])
    return resp(200, {"ok": True})


def subscribe(event):
    d = body_of(event)
    need_consent(d)
    email = email_in(d)
    limit("sub:" + ip_of(event), 20, 3600)
    limit("sub:" + email, 4, 86400)
    key = {"PK": f"SUB#{email}", "SK": "NEWS"}
    r = table.update_item(
        Key=key, ReturnValues="ALL_NEW",
        UpdateExpression="SET email = :e, GSI1PK = :g, GSI1SK = :e, #s = if_not_exists(#s, :p), consentAt = :t"
                         + (", summit = :y" if d.get("summit") is True else ""),
        ExpressionAttributeNames={"#s": "status"},
        ExpressionAttributeValues={":e": email, ":g": "SUBS", ":p": "pending", ":t": now_iso(),
                                   **({":y": True} if d.get("summit") is True else {})})["Attributes"]
    if r["status"] != "confirmed":
        correo.send(email, "Confirm your email", ["Press the button and we will keep you in the loop about SEA events"
                    + (" and the SEA Summit." if r.get("summit") else "."), "If this was not you, ignore this email."],
                    button=("Keep me in the loop", link("newsletter/confirm", "sub", email)))
    return resp(200, {"ok": True})


def html_page(title, text, form=""):
    return resp(200, f'<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
                f'<title>{escape(title)} | SEA</title><body style="margin:0;font:18px/1.5 Archivo,Arial,sans-serif;color:#0A0A0A">'
                f'<main style="max-width:560px;margin:12vh auto;padding:0 24px"><div style="height:6px;background:#FF4B2B"></div>'
                f'<h1 style="font-size:36px;line-height:1.1">{escape(title)}</h1><p>{escape(text)}</p>{form}'
                f'<p><a href="/" style="color:#0A0A0A">Go to SEA</a></p></main></body></html>', "text/html; charset=utf-8")


def token_of(event):
    return (event.get("queryStringParameters") or {}).get("t", "")


def confirm_sub(event):
    email, = unsign("sub", token_of(event))
    update(f"SUB#{email}", "NEWS", {"status": "confirmed", "email": email, "GSI1PK": "SUBS", "GSI1SK": email})
    return html_page("You are in the loop", "We will write when there is something worth your time.")


def unsub_page(event):
    unsign("unsub", token_of(event))
    return html_page("Unsubscribe", "Press the button and we will stop sending you the newsletter.",
                     f'<form method="post" action="/api/newsletter/unsubscribe?t={escape(token_of(event))}">'
                     '<button style="font:inherit;font-weight:700;background:#FF4B2B;border:0;padding:12px 22px">Unsubscribe</button></form>')


def unsub(event):
    email, = unsign("unsub", token_of(event))
    delete(f"SUB#{email}", "NEWS")
    ref = get(f"EMAIL#{email}", "USER")
    if ref:
        table.update_item(Key={"PK": f"USER#{ref['uid']}", "SK": "PROFILE"}, UpdateExpression="SET notify.newsletter = :n",
                          ConditionExpression="attribute_exists(PK)", ExpressionAttributeValues={":n": False})
    return html_page("Done", "You will not get the newsletter any more.")


# ---------------- eventos ----------------
EVENT_OUT = ("id", "date", "from", "to", "title", "club", "type", "open", "text", "sample", "place", "priceCents",
             "capacity", "lumaUrl", "agenda", "speakers", "announcement", "status", "links")
ADMIN_OUT = (*EVENT_OUT, "goal", "deadline", "timerMinutes", "timerStart", "modules")


def event_out(e, admin=False):
    out = {k: e[k] for k in (ADMIN_OUT if admin else EVENT_OUT) if k in e}
    cap = int(e.get("capacity") or 0)
    out["left"] = max(0, cap - int(e.get("taken") or 0)) if cap else None
    return out


def upcoming(club=None, past_days=400):
    since = (now() - timedelta(days=past_days)).date().isoformat()
    ev = [e for e in query("EVENTS", gsi=True) if e["GSI1SK"] >= since]
    return [e for e in ev if e["club"] == club] if club else ev


def public(evs):
    return [e for e in evs if e.get("status") != "draft"]


def events(event):
    return resp(200, {"events": [event_out(e) for e in public(upcoming())]})


def public_ics(event):
    club = (event.get("queryStringParameters") or {}).get("club")
    club = club if club in [*CLUBS, "SEA"] else None
    return resp(200, calendario.build(public(upcoming(club, 60)), f"SEA events, {club}" if club else "SEA events"),
                "text/calendar; charset=utf-8")


def the_event(eid):
    e = get(f"EVENT#{eid}", "META")
    if not e:
        raise HttpError(404, "We cannot find that event.", "no_event")
    return e


def rows(d, field, cols, must):
    """Listas editables (agenda, ponentes): hasta 40 filas con textos cortos."""
    if not isinstance(d.get(field) or [], list):
        raise HttpError(400, "Bad request")
    out = []
    for x in (d.get(field) or [])[:40]:
        row = {k: url_in(x, k) if k == "url" else s(x, k, n) for k, n in cols.items()} if isinstance(x, dict) else {}
        if row.get(must):
            out.append(row)
    return out


def save_event(event, eid=None):
    me, d = Me(event), body_of(event)
    old = the_event(eid) if eid else {}
    if old:
        me.need_event(old)
        d = {**{k: v for k, v in old.items() if k in ADMIN_OUT}, **d}  # al editar basta con lo que cambia
    club = s(d, "club", 20)
    if club not in [*CLUBS, "SEA"]:
        raise HttpError(400, "Choose the club that runs the event.", "bad_club")
    if club != old.get("club"):
        me.need(club)
    ready = d.get("status") != "draft"  # un borrador se puede guardar a medias
    v = {"title": s(d, "title", 120, need=ready) or "Untitled event", "date": s(d, "date", 10, need=ready), "from": s(d, "from", 5, need=ready),
         "to": s(d, "to", 5), "type": s(d, "type", 40) or "Event", "text": s(d, "text", 1200), "place": s(d, "place", 160),
         "lumaUrl": url_in(d, "lumaUrl"), "open": d.get("open") is True, "sample": d.get("sample") is True, "club": club,
         "announcement": s(d, "announcement", 500), "status": d.get("status") or "open", "deadline": s(d, "deadline", 25), "timerStart": s(d, "timerStart", 25),
         "links": {k: url_in(d["links"], k) if isinstance(d.get("links"), dict) else "" for k in ("chat", "page")},
         "modules": {k: isinstance(d.get("modules"), dict) and d["modules"].get(k) is True
                     for k in ("waitlist", "submissions", "timer")},
         "agenda": rows(d, "agenda", {"time": 5, "title": 120, "detail": 400}, "title"),
         "speakers": rows(d, "speakers", {"name": 80, "role": 80, "org": 80, "url": 400}, "name")}
    try:
        v["date"] and datetime.strptime(v["date"], "%Y-%m-%d")
        for t in (v["from"], v["to"]):
            t and datetime.strptime(t, "%H:%M")
        for t in (v["deadline"], v["timerStart"]):
            t and datetime.fromisoformat(t)
        cap, price = int(d.get("capacity") or 0), int(d.get("priceCents") or 0)
        v.update(goal=max(0, int(d.get("goal") or 0)), timerMinutes=max(0, int(d.get("timerMinutes") or 0)))
    except (ValueError, TypeError):
        raise HttpError(400, "Please check the date, times, places and price.", "bad_event")
    if not 0 <= cap <= 10000 or not (price == 0 or 50 <= price <= 50000):
        raise HttpError(400, "Places must be up to 10,000 and the price 0 or between 0.50 € and 500 €.", "bad_event")
    if v["status"] not in ("draft", "open", "closed", "cancelled"):
        raise HttpError(400, "Bad request")
    if cap and cap < int(old.get("taken") or 0):
        raise HttpError(409, "More people than that have already signed up.", "bad_capacity")
    eid = eid or f"ev-{secrets.token_hex(5)}"
    v.update(id=eid, capacity=cap, priceCents=price, GSI1PK="EVENTS", GSI1SK=f"{v['date'] or '9999'}#{v['from']}#{eid}")
    if not old:
        v["taken"] = 0
    return resp(200, event_out(update(f"EVENT#{eid}", "META", v), True))


def delete_event(event, eid):
    e = the_event(eid)
    Me(event).need(e["club"])
    if query(f"EVENT#{eid}", "REG#"):
        raise HttpError(409, "People have already signed up. Cancel their places first.", "has_people")
    for x in query(f"EVENT#{eid}"):
        delete(x["PK"], x["SK"])
    return resp(200, {"ok": True})


# ---------------- inscripciones y entradas ----------------
def qr_of(code):
    return "SEA:" + code


def ticket_out(e, r):
    return {"id": r["ticket"], "eventId": e["id"], "title": e["title"], "date": e["date"], "from": e.get("from", ""),
            "to": e.get("to", ""), "place": e.get("place", ""), "club": e["club"],
            "qr": qr_of(r["ticket"]) if r["status"] in ("ok", "used") else "", "status": r["status"],
            "submissions": (e.get("modules") or {}).get("submissions") is True, "deadline": e.get("deadline", "")}


def release(r):
    """Borra una inscripción y devuelve la plaza, si la tenía."""
    free = [] if r["status"] == "waiting" else [
        ("Update", {"Key": {"PK": r["PK"], "SK": "META"}, "UpdateExpression": "ADD taken :m",
                    "ConditionExpression": "attribute_exists(PK)", "ExpressionAttributeValues": {":m": -1}})]
    try:
        tx([*free, ("Delete", {"Key": {"PK": r["PK"], "SK": r["SK"]}, "ConditionExpression": "ticket = :t AND #s = :s",
                        "ExpressionAttributeNames": {"#s": "status"},
                        "ExpressionAttributeValues": {":t": r["ticket"], ":s": r["status"]}}),
            ("Delete", {"Key": {"PK": f"TICKET#{r['ticket']}", "SK": "REF"}})])
        return True
    except ClientError as e:
        if e.response["Error"]["Code"] != "TransactionCanceledException":
            raise
        return False


def register(event, eid):
    me = Me(event)
    p, e = me.profile(), the_event(eid)
    if e.get("status") == "draft":
        raise HttpError(404, "We cannot find that event.", "no_event")
    if e.get("status") == "cancelled":
        raise HttpError(409, "This event has been cancelled.", "cancelled")
    if e.get("lumaUrl"):
        raise HttpError(409, "You sign up for this event on Luma.", "on_luma", url=e["lumaUrl"])
    if event_times(e)[1] < now():
        raise HttpError(409, "This event is over.", "over")
    if not e.get("open") and e["club"] not in (p["club"], "SEA") and me.role != "sea-admin":
        raise HttpError(403, f"This event is only for members of {e['club']}.", "members_only")
    paid = int(e.get("priceCents") or 0) > 0
    if paid and not pagos.key():
        raise HttpError(501, "Payments are not switched on yet.", "payments_off")
    old = get(f"EVENT#{eid}", f"REG#{me.uid}")
    if old and old["status"] != "pending":
        return resp(200, {"ticket": ticket_out(e, old)})
    if old:
        if old.get("checkoutUrl") and int(old["holdUntil"]) > time.time() + 60:
            return resp(200, {"checkoutUrl": old["checkoutUrl"]})
        done = sweep_one(old)
        if done:
            return resp(200, {"ticket": ticket_out(e, done)})
    if e.get("status") == "closed":
        raise HttpError(409, "Sign-ups for this event are closed.", "closed")
    code, until = secrets.token_hex(10), int(time.time()) + HOLD
    reg = {"PK": f"EVENT#{eid}", "SK": f"REG#{me.uid}", "GSI1PK": f"REGS#{me.uid}", "GSI1SK": eid, "uid": me.uid,
           "email": me.email, "name": p["name"], "club": p["club"], "ticket": code, "at": now_iso(),
           "status": "pending" if paid else "ok"}
    if paid:
        reg["holdUntil"] = until
    if event_times(e)[0] - now() < timedelta(hours=24):
        reg["reminded"] = True  # acaba de recibir la confirmación: no hace falta otro correo
    try:
        tx([("Put", {"Item": reg, "ConditionExpression": "attribute_not_exists(PK)"}),
            ("Update", {"Key": {"PK": f"EVENT#{eid}", "SK": "META"}, "UpdateExpression": "ADD taken :o",
                        "ConditionExpression": "attribute_exists(PK) AND (#c = :z OR taken < #c)",
                        "ExpressionAttributeNames": {"#c": "capacity"}, "ExpressionAttributeValues": {":o": 1, ":z": 0}}),
            ("Put", {"Item": {"PK": f"TICKET#{code}", "SK": "REF", "event": eid, "uid": me.uid}})])
    except ClientError as x:
        if x.response["Error"]["Code"] != "TransactionCanceledException":
            raise
        if tx_reasons(x)[0] == "ConditionalCheckFailed":
            raise HttpError(409, "You are already signed up.", "already")
        if tx_reasons(x)[1] == "ConditionalCheckFailed":
            if paid or not (e.get("modules") or {}).get("waitlist"):
                raise HttpError(409, "This event is full.", "full")
            reg["status"] = "waiting"
            tx([("Put", {"Item": reg, "ConditionExpression": "attribute_not_exists(PK)"}),
                ("Put", {"Item": {"PK": f"TICKET#{code}", "SK": "REF", "event": eid, "uid": me.uid}})])
            return resp(200, {"ticket": ticket_out(e, reg)})
        raise HttpError(503, "Please try again.", "busy")
    if not paid:
        welcome(e, reg, p)
        return resp(200, {"ticket": ticket_out(e, reg)})
    try:
        ses_ = pagos.checkout(e, me.email, me.uid, code, until)
    except HttpError:
        release(reg)
        raise
    update(reg["PK"], reg["SK"], {"checkoutUrl": ses_["url"], "session": ses_["id"]})
    return resp(200, {"checkoutUrl": ses_["url"]})


def when(e):
    a = to_madrid(event_times(e)[0])
    return f"{a:%A} {a.day} {a:%B}, {a:%H:%M}"


def welcome(e, r, p):
    if (p.get("notify") or {}).get("confirmations", True):
        correo.send(r["email"], f"Your place at {e['title']}", [
            f"Hi {r['name'].split()[0]}, you are in.", f"When: {when(e)}", f"Where: {e.get('place') or 'to be announced'}",
            "Your ticket is in your profile. Show the QR code at the door."], button=("See my ticket", site() + "/profile/#profile-tickets"))


def settle(sess):
    """Una sesión de Stripe pagada convierte la reserva en entrada. Se puede llamar varias veces."""
    if sess.get("payment_status") != "paid":
        return None
    m = sess.get("metadata") or {}
    e, r = get(f"EVENT#{m.get('event')}", "META"), get(f"EVENT#{m.get('event')}", f"REG#{m.get('uid')}")
    if not e or not r or r["ticket"] != m.get("ticket"):
        print("PAGO SIN PLAZA", sess.get("id"))
        correo.notify_team("Payment without a place", [f"Check this Stripe session: {sess.get('id')}"])
        return None
    if r["status"] != "pending":
        return r
    try:
        r = table.update_item(
            Key={"PK": r["PK"], "SK": r["SK"]}, ReturnValues="ALL_NEW", ConditionExpression="#s = :p AND ticket = :t",
            UpdateExpression="SET #s = :k, payment = :i, paidCents = :c REMOVE holdUntil, checkoutUrl",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={":p": "pending", ":k": "ok", ":t": r["ticket"], ":i": sess.get("payment_intent") or "",
                                       ":c": sess.get("amount_total") or 0})["Attributes"]
    except ClientError as x:
        if x.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise
        return get(r["PK"], r["SK"])
    welcome(e, r, get(f"USER#{r['uid']}", "PROFILE") or {})
    return r


def sweep_one(r):
    """Reserva sin terminar: si se pagó, entrada; si caducó, plaza libre."""
    if r.get("session"):
        sess = pagos.session(r["session"])
        if sess.get("payment_status") == "paid":
            return settle(sess)
        if sess.get("status") == "open":
            return None
    release(r)
    return None


def confirm_payment(event):
    me = Me(event)
    sid = s(body_of(event), "session", 200, need=True)
    if not re.fullmatch(r"cs_[A-Za-z0-9_]+", sid):
        raise HttpError(400, "Bad request")
    sess = pagos.session(sid)
    if (sess.get("metadata") or {}).get("uid") != me.uid:
        raise HttpError(404, "We cannot find that payment.", "no_payment")
    r = settle(sess)
    if not r:
        raise HttpError(409, "The payment is not finished yet.", "not_paid")
    return resp(200, {"ticket": ticket_out(the_event(r["GSI1SK"]), r)})


def stripe_webhook(event):
    e = pagos.verify_webhook(raw_body(event), (event.get("headers") or {}).get("stripe-signature"))
    sess = (e.get("data") or {}).get("object") or {}
    m = sess.get("metadata") or {}
    if m.get("ticket"):
        if e.get("type") == "checkout.session.completed":
            settle(sess)
        elif e.get("type") == "checkout.session.expired":
            r = get(f"EVENT#{m.get('event')}", f"REG#{m.get('uid')}")
            if r and r["ticket"] == m["ticket"] and r["status"] == "pending":
                release(r)
    return resp(200, {"ok": True})


def my_regs(uid):
    out = []
    for r in query(f"REGS#{uid}", gsi=True):
        e = get(f"EVENT#{r['GSI1SK']}", "META")
        if e:
            out.append((e, r))
    return sorted(out, key=lambda x: x[0]["GSI1SK"])


def tickets(event):
    return resp(200, {"tickets": [ticket_out(e, r) for e, r in my_regs(Me(event).uid)]})


def my_ticket(me, code):
    ref = get(f"TICKET#{code}", "REF")
    r = get(f"EVENT#{ref['event']}", f"REG#{me.uid}") if ref and ref["uid"] == me.uid else None
    if not r or r["ticket"] != code:
        raise HttpError(404, "We cannot find that ticket.", "no_ticket")
    return the_event(ref["event"]), r


def cancel(event, code):
    e, r = my_ticket(Me(event), code)
    if r["status"] == "used":
        raise HttpError(409, "This ticket has already been used.", "used")
    if r.get("payment"):
        raise HttpError(409, "Write to us to cancel a paid ticket, so we can return your money.", "paid")
    if r["status"] == "pending":
        raise HttpError(409, "This payment is still open. The place is released if you do not pay.", "pending")
    release(r)
    return resp(200, {"ok": True})


def wallet_link(event, code, kind):
    me = Me(event)
    e, r = my_ticket(me, code)
    if r["status"] in ("pending", "waiting"):
        raise HttpError(409, "This ticket is not confirmed yet.", "not_confirmed")
    if not (wallet.google_on() if kind == "google" else wallet.apple_on()):
        raise HttpError(501, "This wallet is not switched on yet.", "wallet_off")
    if kind == "google":
        return resp(200, {"url": wallet.google_url(e, r["name"], code, qr_of(code))})
    return resp(200, {"url": link("pass.pkpass", "pass", code, me.uid)})


def apple_file(event):
    code, uid = unsign("pass", token_of(event))
    ref = get(f"TICKET#{code}", "REF")
    r = get(f"EVENT#{ref['event']}", f"REG#{uid}") if ref else None
    if not r or r["ticket"] != code or not wallet.apple_on():
        raise HttpError(404, "This link is not valid any more.", "bad_link")
    return resp(200, wallet.apple_pass(the_event(ref["event"]), r["name"], code, qr_of(code)),
                "application/vnd.apple.pkpass", {"content-disposition": 'attachment; filename="sea-ticket.pkpass"'})


# ---------------- mi ficha ----------------
def get_me(event):
    me = Me(event)
    if not me.p:
        ok = get(f"EMAIL#{me.email}", "ROLE")
        if ok:  # empresa aprobada por SEA: no pasa por universidad ni club
            table.put_item(Item={"PK": f"USER#{me.uid}", "SK": "PROFILE", "id": me.uid, "email": me.email, "club": "", "points": 0,
                                 "name": me.name or ok["company"], "company": ok["company"], "role": "company", "calVersion": 1,
                                 "notify": {"confirmations": True, "reminders": True, "newsletter": False},
                                 "consentAt": now_iso(), "createdAt": now_iso()})
            table.put_item(Item={"PK": f"EMAIL#{me.email}", "SK": "USER", "uid": me.uid})
            delete(f"EMAIL#{me.email}", "ROLE")
            return get_me(event)
        return resp(200, {"id": me.uid, "email": me.email, "name": me.name, "role": me.role, "complete": False})
    return resp(200, {**card(me.p, me.role), "complete": True})


def setup(event):
    me, d = Me(event), body_of(event)
    if me.p:
        return get_me(event)
    need_consent(d)
    club = s(d, "club", 20)
    if club not in CLUBS:
        raise HttpError(400, "Choose your club, or Open Pool if you do not have one.", "bad_club")
    name = s(d, "name", 80, need=True)
    try:
        tx([("Put", {"Item": {
                "PK": f"USER#{me.uid}", "SK": "PROFILE", "GSI1PK": f"CLUB#{club}", "GSI1SK": f"{name.lower()}#{me.uid}",
                "id": me.uid, "email": me.email, "name": name, "club": club, "role": "member",
                "university": s(d, "university", 80, need=True), "points": 0, "calVersion": 1, "whatsappOk": False,
                "partnersOk": False, "interests": [], "skills": [], "lookingFor": [], "free": [],
                "notify": {"confirmations": True, "reminders": True, "newsletter": False},
                "consentAt": now_iso(), "createdAt": now_iso()}, "ConditionExpression": "attribute_not_exists(PK)"}),
            ("Put", {"Item": {"PK": f"EMAIL#{me.email}", "SK": "USER", "uid": me.uid}, "ConditionExpression": "attribute_not_exists(PK)"})])
    except ClientError as e:
        if e.response["Error"]["Code"] != "TransactionCanceledException":
            raise
    return get_me(event)


def put_me(event):
    me, d = Me(event), body_of(event)
    p, v = me.profile(), {}
    for k, n in TEXT.items():
        if k in d:
            v[k] = s(d, k, n, need=k in ("name", "university"))
    for k, n in LISTS.items():
        if k in d:
            if not isinstance(d[k], list):
                raise HttpError(400, "Bad request")
            v[k] = list(dict.fromkeys(x.strip()[:60] for x in d[k] if isinstance(x, str) and x.strip()))[:n]
    for k in LINKS:
        if k in d:
            v[k] = url_in(d, k)
    if v.get("linkedin") and not re.match(r"^https://([a-z]+\.)?linkedin\.com/", v["linkedin"], re.I):
        raise HttpError(400, "That is not a LinkedIn address.", "bad_linkedin")
    if v.get("github") and not re.match(r"^https://(www\.)?github\.com/", v["github"], re.I):
        raise HttpError(400, "That is not a GitHub address.", "bad_github")
    for k in BOOLS:
        if k in d:
            v[k] = d[k] is True
    if "talent" in d:
        v["talent"] = talento.clean(d["talent"], s, url_in)
    if "phone" in d:
        ph = re.sub(r"[\s().-]", "", s(d, "phone", 30))
        ph = "+34" + ph if re.fullmatch(r"[67]\d{8}", ph) else ph
        if ph and not re.fullmatch(r"\+[1-9]\d{7,14}", ph):
            raise HttpError(400, "Please write the phone with its country code, like +34 600 000 000.", "bad_phone")
        v["phone"] = ph
    if "photo" in d:
        ph = s(d, "photo", 200)
        if ph and not re.fullmatch(rf"/media/{re.escape(me.uid)}/[a-f0-9]+\.(jpg|png|webp)", ph):
            raise HttpError(400, "Please upload the photo again.", "bad_photo")
        v["photo"] = ph
    if isinstance(d.get("notify"), dict):
        v["notify"] = {k: d["notify"].get(k, (p.get("notify") or {}).get(k)) is True
                       for k in ("confirmations", "reminders", "newsletter")}
        if v["notify"]["newsletter"]:
            update(f"SUB#{me.email}", "NEWS", {"email": me.email, "status": "confirmed", "consentAt": now_iso(),
                                             "GSI1PK": "SUBS", "GSI1SK": me.email})
        elif (p.get("notify") or {}).get("newsletter"):
            delete(f"SUB#{me.email}", "NEWS")
    if "name" in v:
        v["GSI1SK"] = f"{v['name'].lower()}#{me.uid}"
    review = talento.review_after(p, v)
    if review:
        v["review"] = review
    if v:
        new = update(f"USER#{me.uid}", "PROFILE", v, "attribute_exists(PK)")
        old = p.get("photo")
        if old and "photo" in v and v["photo"] != old:
            s3.delete_object(Bucket=MEDIA_BUCKET, Key=old.lstrip("/"))
        p = new
    return resp(200, {**card(p, me.role), "complete": True})


def photo(event):
    me = Me(event)
    me.profile()
    return upload_to(event, me, me.uid)


def content_photo(event):
    me = Me(event)
    me.need_sea()
    return upload_to(event, me, "content")


def upload_to(event, me, folder):
    limit("photo:" + me.uid, 60 if folder == "content" else 20, 3600)
    ctype = s(body_of(event), "type", 20)
    ext = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}.get(ctype)
    if not ext:
        raise HttpError(400, "Use a JPG, PNG or WebP photo.", "bad_photo")
    key = f"media/{folder}/{secrets.token_hex(8)}.{ext}"
    post = s3.generate_presigned_post(MEDIA_BUCKET, key, Fields={"Content-Type": ctype}, ExpiresIn=300,
                                      Conditions=[{"Content-Type": ctype}, ["content-length-range", 1, 3_000_000]])
    return resp(200, {**post, "photo": "/" + key})


def my_calendar(event):
    me = Me(event)
    return resp(200, {"url": link("my.ics", "cal", me.uid, int(me.profile()["calVersion"]))})


def my_ics(event):
    uid, version = unsign("cal", token_of(event))
    p = get(f"USER#{uid}", "PROFILE")
    if not p or int(p["calVersion"]) != version:
        raise HttpError(404, "This link is not valid any more.", "bad_link")
    return resp(200, calendario.build([e for e, r in my_regs(uid) if r["status"] in ("ok", "used")], "My SEA events"),
                "text/calendar; charset=utf-8")


def export_me(event):
    me = Me(event)
    sub = get(f"SUB#{me.email}", "NEWS")
    forms = [f for k in KINDS
             for f in query(f"FORM#{k}", FilterExpression=Attr("email").eq(me.email))]
    clean = lambda i: {k: talento.public_cv(v) if k == "cv" else {"status": v["status"], "note": v["note"]} if k == "review" and v else v for k, v in i.items() if k not in PRIVATE or k in ("consentAt", "createdAt")}
    return resp(200, {"profile": clean(me.p or {}), "events": [{**ticket_out(e, r), "signedUpAt": r["at"]} for e, r in my_regs(me.uid)],
                      "newsletter": clean(sub) if sub else None, "forms": [{k: v for k, v in clean(f).items() if k not in ("note", "by")} for f in forms],
                      "cv": talento.signed(me.p["cv"]) if me.p and me.p.get("cv") else None,
                      "talentRequests": talento.requests(me) if TALENT else []})


def delete_me(event):
    me = Me(event)
    if me.email in ADMIN_EMAILS:
        raise HttpError(409, "This account runs the platform, so it cannot be deleted here.", "fixed_admin")
    if any(r["status"] == "pending" for _, r in my_regs(me.uid)):
        raise HttpError(409, "You have a payment open. Try again in half an hour.", "pending")
    for e, r in my_regs(me.uid):
        if event_times(e)[1] > now():
            release(r)
            delete(r["PK"], f"WORK#{me.uid}")
        else:  # evento pasado: queda la asistencia, sin datos de la persona
            tx([("Delete", {"Key": {"PK": r["PK"], "SK": r["SK"]}}),
                ("Delete", {"Key": {"PK": f"TICKET#{r['ticket']}", "SK": "REF"}})])
    objs = s3.list_objects_v2(Bucket=MEDIA_BUCKET, Prefix=f"media/{me.uid}/").get("Contents", [])
    if objs:
        s3.delete_objects(Bucket=MEDIA_BUCKET, Delete={"Objects": [{"Key": o["Key"]} for o in objs]})
    for k in KINDS:
        for f in query(f"FORM#{k}", FilterExpression=Attr("email").eq(me.email)):
            delete(f["PK"], f["SK"])
    talento.forget(me.uid)
    for x in query("ROLELOG", FilterExpression=Attr("member").eq(me.uid)):
        delete(x["PK"], x["SK"])
    delete(f"SUB#{me.email}", "NEWS")
    delete(f"EMAIL#{me.email}", "USER")
    delete(f"USER#{me.uid}", "PROFILE")
    for u in cognito.list_users(UserPoolId=POOL, Filter=f'email = "{me.email}"')["Users"]:
        cognito.admin_delete_user(UserPoolId=POOL, Username=u["Username"])
    return resp(200, {"ok": True})


# ---------------- administración ----------------
def club_in(club):
    if club not in CLUBS:
        raise HttpError(404, "We cannot find that club.", "bad_club")
    return club


def shown(p):
    """Ficha para quien administra: sin lo que se prometió que nadie ve por nombre, y el teléfono solo con permiso."""
    out = card(p)
    for k in ("free", "points", "events", "cv", "talent", "partnersOk", "review"):
        out.pop(k, None)
    if not out.get("whatsappOk"):
        out.pop("phone", None)
    return out


def members(event, club):
    Me(event).need(club_in(club))
    return resp(200, {"members": [shown(p) for p in query(f"CLUB#{club}", gsi=True)]})


def people(event):
    """Todas las fichas, también las que no tienen club, como las de empresas."""
    Me(event).need_sea()
    args, out = {"FilterExpression": Attr("SK").eq("PROFILE")}, []
    while True:
        r = table.scan(**args)
        out += [{**shown(p), **({"role": "sea-admin", "fixed": True} if p["email"] in ADMIN_EMAILS else {})} for p in r["Items"]]
        if "LastEvaluatedKey" not in r:
            return resp(200, {"people": sorted(out, key=lambda x: x["name"].lower())})
        args["ExclusiveStartKey"] = r["LastEvaluatedKey"]


def talent(event):
    me = Me(event)
    talento.need_company(me)
    return resp(200, {"members": talento.cards(me, everyone())})


def everyone():
    return [p for c in CLUBS for p in query(f"CLUB#{c}", gsi=True)]


def talent_review(event):
    me = Me(event)
    me.need_sea()
    return resp(200, talento.to_review(me, everyone()))


def review_talent(event, mid):
    d = body_of(event)
    return resp(200, {"review": talento.review(Me(event), mid, d.get("status"), s(d, "note", 400))})


def review_company(event, cid):
    talento.review_company(Me(event), cid, body_of(event).get("status"), make_company, drop_company)
    return resp(200, {"ok": True})


def person(email):
    ref = get(f"EMAIL#{email}", "USER")
    return get(f"USER#{ref['uid']}", "PROFILE") if ref else None


def change_role(me, p, role, club="", company=""):
    """Único sitio que cambia roles: protege a los admins fijos y deja apuntado quién hizo cada cambio."""
    if p["email"] in ADMIN_EMAILS:
        raise HttpError(409, "This person always runs the platform. Their role cannot be changed here.", "fixed_admin")
    if p["id"] == me.uid and role != "sea-admin":
        raise HttpError(409, "You cannot take away your own access. Ask another SEA admin.", "is_you")
    v = {"role": role, "company": company}
    if club:
        v.update(club=club, GSI1PK=f"CLUB#{club}", GSI1SK=f"{p['name'].lower()}#{p['id']}")
    update(f"USER#{p['id']}", "PROFILE", v, "attribute_exists(PK)")
    log_role(me, p["id"], p.get("role", "member"), role, club or p.get("club", ""))


def log_role(me, uid, old, new, club=""):
    at = now_iso()
    table.put_item(Item={"PK": "ROLELOG", "SK": f"{at}#{secrets.token_hex(4)}", "at": at, "by": me.uid, "member": uid, "from": old,
                         "to": new, "club": club})


def make_company(me, email, company):
    """Da acceso a una empresa. Sin cuenta todavía, queda aprobada para cuando la cree: entonces devuelve False."""
    p = person(email)
    if not p:
        table.put_item(Item={"PK": f"EMAIL#{email}", "SK": "ROLE", "company": company})
        log_role(me, "", "", "company")
        return False
    if p.get("role") in ("club-admin", "sea-admin"):
        raise HttpError(409, "This person is an admin. Change their role first.", "is_admin")
    change_role(me, p, "company", company=company)
    return True


def drop_company(me, email):
    delete(f"EMAIL#{email}", "ROLE")
    p = person(email)
    if p and p.get("role") == "company":
        change_role(me, p, "member")


def save_talent(event, mid):
    talento.save(Me(event), mid, body_of(event).get("saved") is True)
    return resp(200, {"ok": True})


def talent_requests(event):
    return resp(200, {"requests": talento.requests(Me(event))})


def ask_talent(event, mid):
    d = body_of(event)
    return resp(200, {"request": talento.ask(Me(event), mid, s(d, "role", 80, need=True), s(d, "work", 60), s(d, "message", 1500, need=True))})


def answer_talent(event, rid):
    return resp(200, {"request": talento.answer(Me(event), rid, body_of(event).get("status"))})


def cv(event):
    """POST pide el enlace de subida; PUT confirma el archivo subido; DELETE lo borra."""
    me, m = Me(event), event["requestContext"]["http"]["method"]
    if m == "POST":
        return resp(200, talento.cv_start(me))
    if m == "PUT":
        d = body_of(event)
        return resp(200, {"cv": talento.cv_finish(me, s(d, "key", 200), s(d, "name", 200))})
    if m == "DELETE":
        talento.cv_delete(me)
        return resp(200, {"ok": True})
    return resp(200, talento.cv_url(me))


def sheet(event, club, reset=False):
    Me(event).need(club_in(club))
    c = get(f"CLUB#{club}", "META") or {}
    v = int(c.get("sheetVersion") or 0)
    if reset or not v:
        v += 1
        update(f"CLUB#{club}", "META", {"sheetVersion": v})
    url = link("sheet.csv", "sheet", club, v)
    return resp(200, {"url": url, "formula": f'=IMPORTDATA("{url}")', "newSheet": "https://sheets.new"})


def cell(v):
    """Evita que un texto escrito por un miembro se ejecute como fórmula en la hoja."""
    v = ", ".join(v) if isinstance(v, list) else "" if v is None else str(v)
    return "'" + v if v[:1] in "=+-@\t\r" and v else v


def sheet_csv(event):
    club, version = unsign("sheet", token_of(event))
    if int((get(f"CLUB#{club}", "META") or {}).get("sheetVersion") or 0) != version:
        raise HttpError(404, "This link is not valid any more.", "bad_link")
    cols = [("Name", "name"), ("Email", "email"), ("University", "university"), ("Degree", "degree"), ("Year", "year"),
            ("Interests", "interests"), ("Skills", "skills"), ("LinkedIn", "linkedin"), ("Joined", "createdAt")]
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([c for c, _ in cols])
    for p in query(f"CLUB#{club}", gsi=True):
        w.writerow([cell(p.get(k)) for _, k in cols])
    return resp(200, buf.getvalue(), "text/csv; charset=utf-8")


def norm(n):
    n = unicodedata.normalize("NFKD", str(n or "")).encode("ascii", "ignore").decode().lower()
    return " ".join(re.sub(r"[^a-z0-9 ]+", " ", n).split())


def admins_of(e):
    people = [get(f"USER#{i}", "PROFILE") for i in e.get("staff") or []]
    club = [p for p in query(f"CLUB#{e['club']}", gsi=True) if p.get("role") == "club-admin"]
    return [{"email": p["email"], "name": p["name"], "fixed": True} for p in club] + \
           [{"email": p["email"], "name": p["name"], "fixed": False} for p in people if p and p not in club]


def event_admin(event, eid):
    me, e = Me(event), the_event(eid)
    me.need_event(e)
    listed = set((get(f"EVENT#{eid}", "IMPORT") or {}).get("who") or [])
    works = {x["uid"]: x for x in query(f"EVENT#{eid}", "WORK#")}
    people = []
    for r in query(f"EVENT#{eid}", "REG#"):
        p = get(f"USER#{r['uid']}", "PROFILE") or {}
        x = {"ticketId": r["ticket"], "name": r["name"], "email": r["email"], "university": p.get("university", ""),
             "club": r["club"], "createdAt": r["at"], "status": "ok" if r["status"] == "used" else r["status"],
             "arrivedAt": r.get("usedAt", ""), "paidCents": r.get("paidCents", 0),
             "imported": r["email"] in listed or norm(r["name"]) in listed, "team": works.get(r["uid"], {}).get("team", "")}
        if p.get("whatsappOk") and p.get("phone") and me.runs(p["club"]):  # el teléfono, solo a quien lleva su club
            x["phone"] = p["phone"]
        people.append(x)
    subs = [{k: x.get(k, "") for k in ("team", "members", *WORK_LINKS, "text", "submittedAt")} for x in works.values()]
    return resp(200, {"event": event_out(e, True), "people": people, "submissions": subs, "admins": admins_of(e)})


def reg_of(eid, uid):
    r = get(f"EVENT#{eid}", f"REG#{uid}")
    if not r:
        raise HttpError(404, "That person is not signed up.", "no_ticket")
    return r


def arrive(r, here=True):
    """Marca o desmarca la llegada. Los puntos van con ella. Devuelve False si ya estaba así."""
    a, b = ("ok", "used") if here else ("used", "ok")
    try:
        table.update_item(Key={"PK": r["PK"], "SK": r["SK"]}, ConditionExpression="#s = :a",
                          UpdateExpression="SET #s = :b, usedAt = :t", ExpressionAttributeNames={"#s": "status"},
                          ExpressionAttributeValues={":a": a, ":b": b, ":t": now_iso() if here else ""})
    except ClientError as x:
        if x.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise
        return False
    if get(f"USER#{r['uid']}", "PROFILE"):
        table.update_item(Key={"PK": f"USER#{r['uid']}", "SK": "PROFILE"}, UpdateExpression="ADD points :p, attended :n",
                          ExpressionAttributeValues={":p": POINTS_PER_EVENT if here else -POINTS_PER_EVENT, ":n": 1 if here else -1})
    return True


def check_in(event):
    me, d = Me(event), body_of(event)
    code = (s(d, "ticketId", 40) or s(d, "qr", 80)).removeprefix("SEA:")
    e, r = ticket_ref(code)
    me.need_event(e)
    if d.get("eventId") and d["eventId"] != e["id"]:
        raise HttpError(409, f"This ticket is for another event: {e['title']}.", "other_event")
    if r["status"] == "pending":
        raise HttpError(409, "This ticket has not been paid.", "not_paid")
    if r["status"] == "waiting":
        raise HttpError(409, "This person is on the waiting list.", "waiting")
    changed = arrive(r, d.get("undo") is not True)
    return resp(200, {"ticketId": code, "name": r["name"], "title": e["title"], "already": not changed})


def ticket_ref(code):
    ref = get(f"TICKET#{code}", "REF") if re.fullmatch(r"[a-f0-9]{20}", code) else None
    if not ref:
        raise HttpError(404, "This QR code is not a SEA ticket.", "no_ticket")
    return the_event(ref["event"]), reg_of(ref["event"], ref["uid"])


def set_ticket(event, code):
    """Dar plaza a alguien en espera (ok) o quitarla (cancelled)."""
    e, r = ticket_ref(code)
    Me(event).need_event(e)
    to = body_of(event).get("status")
    if to == "cancelled":
        if r["status"] not in ("ok", "waiting") or r.get("payment"):
            raise HttpError(409, "Only a free ticket that has not been used can be removed.", "cannot_remove")
        release(r)
    elif to == "ok" and r["status"] == "waiting":
        try:
            tx([("Update", {"Key": {"PK": r["PK"], "SK": r["SK"]}, "UpdateExpression": "SET #s = :k",
                            "ConditionExpression": "#s = :w", "ExpressionAttributeNames": {"#s": "status"},
                            "ExpressionAttributeValues": {":k": "ok", ":w": "waiting"}}),
                ("Update", {"Key": {"PK": r["PK"], "SK": "META"}, "UpdateExpression": "ADD taken :o",
                            "ConditionExpression": "#c = :z OR taken < #c", "ExpressionAttributeNames": {"#c": "capacity"},
                            "ExpressionAttributeValues": {":o": 1, ":z": 0}})])
        except ClientError as x:
            if x.response["Error"]["Code"] != "TransactionCanceledException":
                raise
            raise HttpError(409, "There are no free places. Raise the number of places first.", "full")
        welcome(e, r, get(f"USER#{r['uid']}", "PROFILE") or {})
    elif to != "ok":
        raise HttpError(400, "Bad request")
    return resp(200, {"ok": True})


def set_event_admin(event, eid):
    e, d = the_event(eid), body_of(event)
    Me(event).need_event(e, owner=True)
    ref = get(f"EMAIL#{email_in(d)}", "USER")
    if not ref:
        raise HttpError(404, "That person needs to create an account first.", "no_user")
    ids = [i for i in e.get("staff") or [] if i != ref["uid"]] + ([ref["uid"]] if d.get("on") is True else [])
    if len(ids) > 40:
        raise HttpError(400, "That is too many people.", "too_many")
    return resp(200, {"admins": admins_of(update(f"EVENT#{eid}", "META", {"staff": ids}))})


def import_people(event, eid):
    """Lista pegada de Luma o Meetup: se guardan nombres y emails para cruzarlos con los inscritos."""
    Me(event).need_event(the_event(eid))
    text = body_of(event).get("text")
    if not isinstance(text, str) or not text.strip():
        raise HttpError(400, "Paste the list first.", "missing_text")
    rows_ = [r for r in csv.reader(io.StringIO(text), delimiter="\t" if "\t" in text.split("\n")[0] else ",") if any(c.strip() for c in r)]
    head = [c.strip().lower() for c in rows_[0]]
    col = next((i for i, h in enumerate(head) if h in ("name", "nombre", "full name", "nombre completo")), None)
    who, found = set(), 0
    for r in rows_[1:] if col is not None or "email" in head else rows_:
        mail = next((c.strip().lower() for c in r if EMAIL_RE.match(c.strip())), "")
        name = norm(r[col]) if col is not None and len(r) > col else norm(r[0]) if not EMAIL_RE.match(r[0].strip()) else ""
        found += bool(mail or name)
        who |= {x for x in (mail, name) if len(x) > 2}
    if len(who) > 4000:
        raise HttpError(400, "That list is too long.", "too_many")
    table.put_item(Item={"PK": f"EVENT#{eid}", "SK": "IMPORT", "who": sorted(who), "at": now_iso()})
    matched = sum(r["email"] in who or norm(r["name"]) in who for r in query(f"EVENT#{eid}", "REG#"))
    return resp(200, {"found": found, "matched": matched})


def audience(eid, to):
    keep = {"all": ("ok", "used"), "waiting": ("waiting",), "absent": ("ok",)}[to]
    return [r for r in query(f"EVENT#{eid}", "REG#") if r["status"] in keep]


def notify_event(event, eid):
    from core import SES_FROM
    me, e, d = Me(event), the_event(eid), body_of(event)
    me.need_event(e)
    to, subject, text = d.get("to"), s(d, "subject", 150, need=True), s(d, "text", 10000, need=True)
    if to not in ("all", "waiting", "absent"):
        raise HttpError(400, "Bad request")
    if not SES_FROM:
        raise HttpError(501, "Email is not switched on yet.", "email_off")
    if d.get("test") is not False:
        return resp(200, {"sent": int(correo.send(me.email, subject, text.split("\n\n")))})
    limit("notify:" + eid, 6, 86400)
    lam.invoke(FunctionName=JOBS_FUNCTION, InvocationType="Event", Payload=json.dumps(
        {"job": "event", "event": eid, "to": to, "subject": subject, "text": text, "reply": me.email}).encode())
    return resp(202, {"sent": len(audience(eid, to))})


WORK_LINKS = ("repo", "demo", "video", "slides")


def my_submission(event, eid):
    x = get(f"EVENT#{eid}", f"WORK#{Me(event).uid}")
    return resp(200, {"submission": x and {k: x[k] for k in ("team", "members", *WORK_LINKS, "text", "submittedAt")}})


def submit(event, eid):
    """Entrega de un participante en eventos con entregas (hackathons)."""
    me, e, d = Me(event), the_event(eid), body_of(event)
    r = reg_of(eid, me.uid)
    if not (e.get("modules") or {}).get("submissions") or r["status"] not in ("ok", "used"):
        raise HttpError(409, "You cannot send a project to this event.", "no_submissions")
    if e.get("deadline"):
        end = datetime.fromisoformat(e["deadline"])
        end = to_utc(e["deadline"][:10], e["deadline"][11:16]) if end.tzinfo is None else end
        if now() > end:
            raise HttpError(409, "The deadline has passed.", "late")
    names = d.get("members") if isinstance(d.get("members"), list) else []
    item = {"team": s(d, "team", 60, need=True), "text": s(d, "text", 3000), **{k: url_in(d, k) for k in WORK_LINKS},
            "members": [r["name"], *[x.strip()[:80] for x in names if isinstance(x, str) and x.strip()]][:6]}
    table.put_item(Item={"PK": f"EVENT#{eid}", "SK": f"WORK#{me.uid}", "uid": me.uid, "submittedAt": now_iso(), **item})
    return resp(200, item)


def my_managed(event):
    """Eventos que esta persona puede administrar."""
    me = Me(event)
    return resp(200, {"events": [event_out(e, True) for e in upcoming() if me.runs(e["club"]) or me.uid in (e.get("staff") or [])]})


def set_luma(event, club):
    Me(event).need(club_in(club))
    url = s(body_of(event), "url", 400)
    n = 0
    if url:
        url = calendario.check_luma_url(url)
        try:
            n = sync_luma(club, url)
        except (OSError, ValueError) as x:
            print("luma:", x)
            raise HttpError(502, "Luma did not return a calendar for that link.", "bad_luma")
    else:
        drop_luma(club, set())
    update(f"CLUB#{club}", "META", {"lumaIcs": url})
    return resp(200, {"ok": True, "events": n})


FORM_STATUS = {"contact": ("new", "done"), **{k: ("new", "accepted", "declined") for k in ("club", "team", "member")}}


def form_out(f):
    return {"status": "pending" if f["kind"] == "company" else "new", "note": "", "by": "", "answeredAt": "",
            **{k: v for k, v in f.items() if k not in ("PK", "SK", "expires")}, "id": f["SK"].split("#")[1]}


def forms(event):
    Me(event).need_sea()
    kind = (event.get("queryStringParameters") or {}).get("kind", "")
    return resp(200, {"forms": [form_out(f) for f in query(f"FORM#{kind}", ScanIndexForward=False)]})


def set_form(event, kind, fid):
    """Solo apunta el estado y la nota interna: no manda ningún email."""
    me, d = Me(event), body_of(event)
    me.need_sea()
    if kind not in FORM_STATUS or ("status" in d and d["status"] not in FORM_STATUS[kind]):
        raise HttpError(400, "Bad request")
    f = next((x for x in query(f"FORM#{kind}") if x["SK"].endswith(f"#{fid}")), None)
    if not f:
        raise HttpError(404, "We cannot find that request.", "no_form")
    v = {"by": (me.p or {}).get("name") or me.name or "SEA"}
    if "note" in d:
        v["note"] = s(d, "note", 1000)
    if "status" in d and d["status"] != f.get("status", "new"):
        v.update(status=d["status"], answeredAt="" if d["status"] == "new" else now_iso())
    return resp(200, {"form": form_out(update(f["PK"], f["SK"], v, "attribute_exists(PK)"))})


def set_role(event):
    me, d = Me(event), body_of(event)
    me.need_sea()
    email, role, club = email_in(d), d.get("role"), s(d, "club", 20)
    if role == "company":
        return resp(200, {"ok": True, "waiting": not make_company(me, email, s(d, "company", 100, need=True))})
    if role not in ("member", "club-admin", "sea-admin") or (club and club not in CLUBS):
        raise HttpError(400, "Bad request")
    if role == "club-admin" and not club:
        raise HttpError(400, "Choose the club this person runs.", "missing_club")
    p = person(email)
    if not p:
        raise HttpError(404, "That person needs to create an account first.", "no_user")
    change_role(me, p, role, club)
    return resp(200, {"ok": True})


def newsletter(event):
    from core import SES_FROM
    me, d = Me(event), body_of(event)
    me.need_sea()
    subject, text = s(d, "subject", 150, need=True), s(d, "text", 20000, need=True)
    if not SES_FROM:
        raise HttpError(501, "Email is not switched on yet.", "email_off")
    if d.get("test") is not False:  # por defecto, solo a quien lo escribe
        return resp(200, {"sent": int(correo.send(me.email, subject, text.split("\n\n"), unsubscribe=True))})
    n = sum(x["status"] == "confirmed" for x in query("SUBS", gsi=True))
    lam.invoke(FunctionName=JOBS_FUNCTION, InvocationType="Event",
               Payload=json.dumps({"job": "newsletter", "subject": subject, "text": text}).encode())
    return resp(202, {"sending": n})


# ---------------- contenido de la web, editable por SEA ----------------
CONTENT_KEYS = ("newsletter", "team", "texts")
VERSIONS = 20
LINK_NAME = re.compile(r"(url|href|link|src|photo|image|img|^pic)$", re.I)  # «topic» no es una foto
LINK_OK = re.compile(r"(https?://[^\s<>\"']+|mailto:[^\s<>\"']+|#[^\s<>\"']*|/(?![/\\\\])[^\s<>\"'\\\\]*|img/[\w@./-]+)?", re.I)


def check_content(x, name=""):
    """Los campos de enlace o foto solo llevan direcciones seguras, y ningún texto empieza por un esquema ejecutable."""
    if isinstance(x, dict):
        for k, v in x.items():
            check_content(v, k)
    elif isinstance(x, list):
        for v in x:
            check_content(v, name)
    elif isinstance(x, str):
        if re.match(r"(javascript|vbscript|data):", re.sub(r"[\x00-\x20]", "", x), re.I) or \
                (LINK_NAME.search(name) and not LINK_OK.fullmatch(x)):
            raise HttpError(400, f"This link is not valid: {x[:80]}", "bad_link")


def content_key(key):
    if key not in CONTENT_KEYS:
        raise HttpError(404, "Not found")
    return key


def content(event):
    return resp(200, {"content": {i["SK"]: {"data": json.loads(i["data"]), "version": i["version"], "updatedAt": i["updatedAt"]}
                                  for i in query("CONTENT")}}, headers={"cache-control": "public, max-age=30"})


def save_content(event, key):
    me = Me(event)
    me.need_sea()
    d = body_of(event, 2_000_000)  # el límite de verdad, abajo
    base = d.get("version")
    if content_key(key) and (type(base) is not int or base < 0 or not isinstance(d.get("data"), (dict, list))):
        raise HttpError(400, "Bad request")
    try:
        check_content(d["data"])
        text = json.dumps(d["data"], ensure_ascii=False, separators=(",", ":"))
        size = len(text.encode())
    except (RecursionError, UnicodeEncodeError):
        raise HttpError(400, "Bad request")
    if size > 300_000:
        raise HttpError(413, "That is too long.", "too_long")
    v = {"data": text, "version": base + 1, "updatedAt": now_iso(), "by": (me.p or {}).get("name") or me.name or "SEA"}
    now_there = {"ConditionExpression": "version = :v", "ExpressionAttributeValues": {":v": base}} if base else \
        {"ConditionExpression": "attribute_not_exists(PK)"}
    try:
        tx([("Put", {"Item": {"PK": "CONTENT", "SK": key, **v}, **now_there}),
            ("Put", {"Item": {"PK": f"CONTENT#{key}", "SK": f"V#{base + 1:06d}", **v}})])
    except ClientError as x:
        if "ConditionalCheckFailed" not in tx_reasons(x):
            raise
        raise HttpError(409, "Someone else has published changes since you opened this page. Reload to see them.", "stale")
    if base >= VERSIONS:
        delete(f"CONTENT#{key}", f"V#{base + 1 - VERSIONS:06d}")
    return resp(200, {"version": base + 1, "updatedAt": v["updatedAt"]})


def content_history(event, key):
    Me(event).need_sea()
    items = query(f"CONTENT#{content_key(key)}", "V#", ScanIndexForward=False)
    return resp(200, {"history": [{k: i[k] for k in ("version", "updatedAt", "by")} for i in items[:VERSIONS]]})


def content_version(event, key, version):
    Me(event).need_sea()
    i = get(f"CONTENT#{content_key(key)}", f"V#{int(version):06d}")
    if not i:
        raise HttpError(404, "That version is no longer kept.", "no_version")
    return resp(200, {"data": json.loads(i["data"])})


# ---------------- tareas de fondo ----------------
def drop_luma(club, keep):
    today = now().date().isoformat()
    for e in upcoming(club):
        if e.get("source") == "luma" and e["id"] not in keep and e["date"] >= today:
            delete(f"EVENT#{e['id']}", "META")


def sync_luma(club, url):
    today = now().date().isoformat()
    found = [e for e in calendario.fetch_luma(url) if e["date"] >= today][:200]
    for e in found:
        # El id lleva el club para que dos clubs con el mismo evento no se pisen
        e["id"] += "-" + club.lower().replace(" ", "")
        update(f"EVENT#{e['id']}", "META", {
            **e, "lumaUrl": e["lumaUrl"] or "https://luma.com", "club": club, "type": "Event", "open": True, "sample": False,
            "capacity": 0, "priceCents": 0, "taken": 0, "status": "open", "source": "luma", "GSI1PK": "EVENTS",
            "GSI1SK": f"{e['date']}#{e['from']}#{e['id']}"})
    drop_luma(club, {e["id"] for e in found})
    return len(found)


def remind():
    sent = 0
    for e in upcoming(past_days=1):
        if e.get("status") in ("draft", "cancelled") or not timedelta(0) < event_times(e)[0] - now() <= timedelta(hours=24):
            continue
        for r in query(f"EVENT#{e['id']}", "REG#"):
            p = get(f"USER#{r['uid']}", "PROFILE") or {}
            if r["status"] != "ok" or r.get("reminded") or not (p.get("notify") or {}).get("reminders", True):
                continue
            update(r["PK"], r["SK"], {"reminded": True}, "attribute_exists(PK)")  # antes de mandar: mejor ninguno que dos
            sent += correo.send(r["email"], f"See you soon at {e['title']}", [
                f"Hi {r['name'].split()[0]}, this is a reminder.", f"When: {when(e)}",
                f"Where: {e.get('place') or 'to be announced'}", "If you cannot come, cancel your place in your profile so someone else can."],
                button=("See my ticket", site() + "/profile/#profile-tickets"))
    return sent


def sweep():
    if not pagos.key():
        return
    for e in upcoming(past_days=1):
        if int(e.get("priceCents") or 0):
            for r in query(f"EVENT#{e['id']}", "REG#"):
                if r["status"] == "pending" and int(r["holdUntil"]) + 600 < time.time():
                    sweep_one(r)


def jobs(event, context):
    if event.get("job") == "newsletter":
        paras, n = event["text"].split("\n\n"), 0
        for x in query("SUBS", gsi=True):
            if x["status"] == "confirmed":
                n += correo.send(x["email"], event["subject"], paras, unsubscribe=True)
                time.sleep(0.1)
        print("newsletter enviada:", n)
        return
    if event.get("job") == "seed":  # eventos de ejemplo, solo si no hay ninguno
        for e in [] if query("EVENTS", gsi=True) else event["events"]:
            table.put_item(Item={"to": "", "text": "", "place": "", "lumaUrl": "", "status": "open", "capacity": 0, "priceCents": 0,
                                 **e, "taken": 0, "PK": f"EVENT#{e['id']}", "SK": "META", "GSI1PK": "EVENTS",
                                 "GSI1SK": f"{e['date']}#{e['from']}#{e['id']}"})
        return
    if event.get("job") == "event":
        paras, n = event["text"].split("\n\n"), 0
        for x in audience(event["event"], event["to"]):
            n += correo.send(x["email"], event["subject"], paras, reply_to=event["reply"])
            time.sleep(0.1)
        print("aviso enviado:", n)
        return
    # Cada hora. Un fallo en una parte no frena las demás
    for name, f in (("recordatorios", remind), ("reservas", sweep)):
        try:
            print(name, f())
        except Exception as x:
            print("ERROR", name, repr(x))
    for club in CLUBS:
        url = (get(f"CLUB#{club}", "META") or {}).get("lumaIcs")
        if url:
            try:
                print("luma", club, sync_luma(club, url))
            except Exception as x:
                print("ERROR luma", club, repr(x))


# ---------------- rutas ----------------
C, E, T = r"/clubs/([^/]+)", r"/events/([^/]+)", r"/me/tickets/([^/]+)"
ROUTES = [(m, re.compile("^/api" + p + "$"), f) for m, p, f in [
    ("GET", "/config", config), ("POST", "/forms", send_form), ("POST", "/newsletter", subscribe),
    ("GET", "/newsletter/confirm", confirm_sub), ("GET", "/newsletter/unsubscribe", unsub_page),
    ("POST", "/newsletter/unsubscribe", unsub), ("GET", "/events", events), ("GET", r"/calendar\.ics", public_ics),
    ("GET", r"/my\.ics", my_ics), ("GET", r"/sheet\.csv", sheet_csv), ("GET", r"/pass\.pkpass", apple_file),
    ("POST", "/stripe/webhook", stripe_webhook),
    ("GET", "/me", get_me), ("PUT", "/me", put_me), ("DELETE", "/me", delete_me), ("POST", "/me/setup", setup),
    ("POST", "/me/photo", photo), ("GET", "/me/export", export_me), ("GET", "/me/calendar", my_calendar),
    ("GET", "/me/tickets", tickets), ("DELETE", T, cancel), ("GET", T + "/wallet/(google|apple)", wallet_link),
    ("POST", "/me/payments", confirm_payment), ("POST", E + "/register", register),
    ("POST", "/events", save_event), ("PUT", E, save_event), ("DELETE", E, delete_event),
    ("GET", "/me/managed", my_managed), ("POST", "/checkin", check_in), ("GET", E + "/admin", event_admin),
    ("PUT", "/tickets/([^/]+)", set_ticket), ("POST", E + "/admins", set_event_admin),
    ("POST", E + "/import", import_people), ("POST", E + "/notify", notify_event), ("PUT", E + "/submission", submit),
    ("GET", E + "/submission", my_submission),
    ("GET", C + "/members", members), ("POST", C + "/export", sheet),
    ("DELETE", C + "/export", lambda e, c: sheet(e, c, True)), ("PUT", C + "/luma", set_luma),
    ("GET", "/content", content), ("POST", "/content/photo", content_photo), ("PUT", "/content/([a-z]+)", save_content),
    ("GET", "/content/([a-z]+)/history", content_history), ("GET", r"/content/([a-z]+)/history/(\d{1,6})", content_version),
    ("GET", "/talent", talent), ("PUT", "/talent/([^/]+)/saved", save_talent),
    ("GET", "/talent/review", talent_review), ("PUT", "/talent/([^/]+)/review", review_talent),
    ("PUT", "/talent/companies/([a-f0-9]+)", review_company),
    ("GET", "/talent/requests", talent_requests), ("POST", "/talent/([^/]+)/requests", ask_talent),
    ("PUT", "/talent/requests/([a-f0-9]+)", answer_talent),
    ("GET", "/talent/requests/([a-f0-9]+)/cv", lambda e, r: resp(200, talento.cv_url(Me(e), r))),
    *[(m, "/me/cv", cv) for m in ("GET", "POST", "PUT", "DELETE")], ("GET", "/admin/forms", forms),
    ("PUT", "/admin/forms/([a-z]+)/([a-f0-9]+)", set_form), ("GET", "/admin/people", people), ("POST", "/admin/roles", set_role),
    ("POST", "/admin/newsletter", newsletter)]]


def handler(event, context):
    from urllib.parse import unquote
    http = event["requestContext"]["http"]
    path = event.get("rawPath") or http["path"]
    try:
        for m, rx, f in ROUTES:
            hit = rx.match(path) if m == http["method"] else None
            if hit:
                return f(event, *[unquote(g) for g in hit.groups()])
        raise HttpError(404, "Not found")
    except HttpError as e:
        return resp(e.status, {"error": e.msg, "code": e.code, **e.extra})
    except Exception:
        import traceback
        traceback.print_exc()
        return resp(500, {"error": "Something went wrong on our side. Please try again.", "code": "server"})
