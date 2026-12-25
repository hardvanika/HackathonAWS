"""Portal de talento: CV en un cubo privado, tarjetas recortadas para empresas y peticiones de contacto.

  REQ#<id>            / META        petición de una empresa      GSI1: REQTO#<miembro> / fecha#id
  REQFROM#<empresa>   / fecha#id    índice de las enviadas
  SAVED#<empresa>     / <miembro>   guardados                    GSI1: SAVEDOF#<miembro> / empresa
"""
import re
import secrets

import correo
from core import CV_BUCKET, TALENT, HttpError, delete, get, limit, now_iso, query, s3, site, table, tx, update

MAX_CV = 5_000_000
WORDS = {"start": 60, "where": 80, "built": 600}
LISTS = ("work", "tools", "langs")
REVIEWED = ("talent", "skills", "headline", "name", "degree")


def need_on():
    if not TALENT:
        raise HttpError(501, "Talent opens soon.", "talent_off")


def need_company(me):
    need_on()
    if me.role != "company" or not me.p:
        raise HttpError(403, "You do not have access to this.", "forbidden")


def short(name):
    """Carla Iglesias Pérez -> Carla I."""
    a = name.split()
    return a[0] + (f" {a[1][0].upper()}." if len(a) > 1 else "") if a else ""


def clean(d, text, url):
    """Parte de talento de la ficha, con solo los campos conocidos."""
    if not isinstance(d, dict):
        raise HttpError(400, "Bad request")
    out = {k: text(d, k, n) for k, n in WORDS.items()}
    for k in LISTS:
        v = d.get(k) if isinstance(d.get(k), list) else []
        out[k] = list(dict.fromkeys(x.strip()[:60] for x in v if isinstance(x, str) and x.strip()))[:20]
    return {**out, "url": url(d, "url")}


def status(p):
    return (p.get("review") or {}).get("status", "pending")


def visible(p):
    """Lo que ven las empresas: con CV, con permiso del miembro y con el visto bueno de SEA."""
    return bool(p and p.get("partnersOk") and p.get("cv") and status(p) == "approved")


def review_after(p, v):
    """Revisión que queda al guardar los cambios v en la ficha p; None si no cambia."""
    r = p.get("review")
    if v.get("partnersOk") and (not r or r["status"] != "approved"):
        return {"status": "pending", "note": ""}
    if r and r["status"] == "approved" and any(k in v and v[k] != p.get(k, type(v[k])()) for k in REVIEWED):
        return {**r, "edited": True}
    return None


# ---------------- CV ----------------
def cv_start(me):
    need_on()
    me.profile()
    limit("cv:" + me.uid, 10, 3600)
    key = f"tmp/{me.uid}/{secrets.token_hex(12)}"
    return s3.generate_presigned_post(CV_BUCKET, key, Fields={"Content-Type": "application/pdf"}, ExpiresIn=300, Conditions=[
        {"Content-Type": "application/pdf"}, ["content-length-range", 1, MAX_CV]])


def cv_finish(me, key, name):
    """Comprueba lo subido y lo pasa a su sitio definitivo, al que el enlace de subida ya no llega."""
    need_on()
    old = me.profile().get("cv")
    if not re.fullmatch(rf"tmp/{re.escape(me.uid)}/[a-f0-9]{{24}}", key):
        raise HttpError(400, "Please upload the CV again.", "bad_cv")
    try:
        data = s3.get_object(Bucket=CV_BUCKET, Key=key)["Body"].read(MAX_CV + 1)
    except s3.exceptions.NoSuchKey:
        raise HttpError(400, "Please upload the CV again.", "bad_cv")
    s3.delete_object(Bucket=CV_BUCKET, Key=key)
    if len(data) > MAX_CV or b"%PDF-" not in data[:1024]:
        raise HttpError(400, "Use a PDF of up to 5 MB.", "bad_cv")
    final = f"cv/{me.uid}/{secrets.token_hex(12)}.pdf"
    s3.put_object(Bucket=CV_BUCKET, Key=final, Body=data, ContentType="application/pdf")
    name = re.sub(r"[^\w .()-]", "", name)[-100:].strip() or "cv.pdf"
    # Los PDF comprimidos por dentro no dejan contar las páginas así: entonces, None
    cv = {"name": name, "size": len(data), "pages": len(re.findall(rb"/Type\s*/Page(?![a-zA-Z])", data)) or None,
          "at": now_iso()[:10], "key": final}
    update(f"USER#{me.uid}", "PROFILE", {"cv": cv}, "attribute_exists(PK)")
    if old:
        s3.delete_object(Bucket=CV_BUCKET, Key=old["key"])
    return public_cv(cv)


def public_cv(cv):
    return {k: cv.get(k) for k in ("name", "size", "pages", "at")} if cv else None


def cv_delete(me):
    cv = me.profile().get("cv")
    update(f"USER#{me.uid}", "PROFILE", {"cv": None, "partnersOk": False, "review": None}, "attribute_exists(PK)")
    for r in received(me.uid):
        if r["status"] in ("waiting", "accepted"):
            update(r["PK"], "META", {"status": "closed"})
    if cv:
        s3.delete_object(Bucket=CV_BUCKET, Key=cv["key"])


def signed(cv):
    return s3.generate_presigned_url("get_object", ExpiresIn=300, Params={
        "Bucket": CV_BUCKET, "Key": cv["key"], "ResponseContentType": "application/pdf",
        "ResponseContentDisposition": 'inline; filename="cv.pdf"'})


def cv_url(me, rid=None):
    need_on()
    if not rid:
        cv = me.profile().get("cv")
    else:
        need_company(me)
        r = get(f"REQ#{rid}", "META")
        p = get(f"USER#{r['member']}", "PROFILE") if r and r["company"] == me.uid and r["status"] == "accepted" else None
        cv = p["cv"] if visible(p) else None
        if cv:
            table.update_item(Key={"PK": f"REQ#{rid}", "SK": "META"}, UpdateExpression="SET lastOpen = :t ADD opens :o",
                              ExpressionAttributeValues={":t": now_iso(), ":o": 1})
    if not cv:
        raise HttpError(404, "This CV is not available.", "no_cv")
    return {"url": signed(cv)}


# ---------------- tarjetas ----------------
def cards(me, everyone):
    need_company(me)
    saved = {x["SK"] for x in query(f"SAVED#{me.uid}")}
    return [{**face(p), "name": short(p["name"]), "saved": p["id"] in saved} for p in everyone if visible(p)]


def face(p):
    return {"id": p["id"], "name": p["name"], "talent": p.get("talent") or {}, "events": p.get("attended", 0),
            "skills": p.get("skills") or [], **{k: p.get(k) or "" for k in ("headline", "university", "degree", "year")}}


def member(mid):
    p = get(f"USER#{mid}", "PROFILE")
    if not visible(p):
        raise HttpError(404, "This person is not in Talent any more.", "no_member")
    return p


def save(me, mid, on):
    need_company(me)
    if on:
        member(mid)
        table.put_item(Item={"PK": f"SAVED#{me.uid}", "SK": mid, "GSI1PK": f"SAVEDOF#{mid}", "GSI1SK": me.uid})
    else:
        delete(f"SAVED#{me.uid}", mid)


# ---------------- peticiones ----------------
def received(uid):
    return query(f"REQTO#{uid}", gsi=True, ScanIndexForward=False)


def sent(uid):
    found = [get(f"REQ#{x['req']}", "META") for x in query(f"REQFROM#{uid}", ScanIndexForward=False)]
    return [r for r in found if r]


def out(r, mine):
    """mine: la ve el miembro que la recibió. La empresa solo ve nombre completo y email si está aceptada."""
    c, p = get(f"USER#{r['company']}", "PROFILE") or {}, get(f"USER#{r['member']}", "PROFILE") or {}
    yes = r["status"] == "accepted"
    if yes and not mine and not visible(p):  # el miembro ha escondido su ficha: la empresa pierde el acceso en ese momento
        yes, r = False, {**r, "status": "closed"}
    x = {"id": r["id"], "company": c.get("company") or r["companyName"], "person": r["member"], "contact": c.get("name", ""),
         "at": r["at"][:10], **{k: r[k] for k in ("role", "work", "message", "status")}}
    if mine:
        return {**x, "name": p.get("name", ""), "email": c.get("email", "") if yes else ""}
    return {**x, "name": p.get("name", "") if yes else short(p.get("name", "")),
            "email": p.get("email", "") if yes else ""}


def requests(me):
    need_on()
    company = me.role == "company"
    return [out(r, not company) for r in (sent(me.uid) if company else received(me.uid))]


def ask(me, mid, role, work, message):
    need_company(me)
    p = member(mid)
    same = lambda a, b: " ".join(a.lower().split()) == " ".join(b.lower().split())
    for r in sent(me.uid):
        if r["member"] == mid and r["status"] in ("waiting", "accepted"):
            raise HttpError(409, "You have already written to this person.", "already")
        if r["member"] == mid and r["status"] == "declined" and same(r["role"], role):
            raise HttpError(409, "This person has already said no to this role.", "declined")
    limit("ask:" + me.uid, 20, 86400)
    rid, at = secrets.token_hex(8), now_iso()
    r = {"PK": f"REQ#{rid}", "SK": "META", "GSI1PK": f"REQTO#{mid}", "GSI1SK": f"{at}#{rid}", "id": rid, "company": me.uid,
         "companyName": me.p.get("company", ""), "member": mid, "role": role, "work": work, "message": message, "at": at,
         "status": "waiting"}
    tx([("Put", {"Item": r}), ("Put", {"Item": {"PK": f"REQFROM#{me.uid}", "SK": f"{at}#{rid}", "req": rid}})])
    correo.send(p["email"], f"{r['companyName'] or 'A company'} wants to talk to you", [
        f"Hi {p['name'].split()[0]},", f"Role: {role}", message, "They cannot see your surname, your email or your CV unless you say yes."],
        button=("See the request", site() + "/talent/"))
    return out(r, False)


def answer(me, rid, to):
    need_on()
    r = get(f"REQ#{rid}", "META")
    if not r or r["member"] != me.uid:
        raise HttpError(404, "We cannot find that request.", "no_request")
    if to not in {"waiting": ("accepted", "declined", "closed"), "accepted": ("closed",)}.get(r["status"], ()):
        raise HttpError(409, "This request has already been answered.", "answered")
    if to == "accepted" and not visible(me.p):
        raise HttpError(409, "Your card has to be out before you can accept.", "not_visible")
    table.update_item(Key={"PK": r["PK"], "SK": "META"}, UpdateExpression="SET #s = :n, answeredAt = :t", ConditionExpression="#s = :o",
                      ExpressionAttributeNames={"#s": "status"},
                      ExpressionAttributeValues={":n": to, ":o": r["status"], ":t": now_iso()})
    c = get(f"USER#{r['company']}", "PROFILE")
    if c and to != "closed":
        who = me.p["name"] if to == "accepted" else short(me.p["name"])
        correo.send(c["email"], f"{who} said {'yes' if to == 'accepted' else 'no'}", [
            f"Role: {r['role']}", "You can now see their CV and their email." if to == "accepted" else "Thanks for writing to them."],
            button=("Open Talent", site() + "/talent/"))
    return out({**r, "status": to}, True)


# ---------------- revisión de SEA ----------------
def companies():
    """Una por email: la solicitud aprobada si la hay; si no, la última."""
    found = {}
    for f in query("FORM#company", ScanIndexForward=False):
        f["status"] = f.get("status", "pending")
        if f["email"] not in found or (f["status"] == "approved" and found[f["email"]]["status"] != "approved"):
            found[f["email"]] = f
    return list(found.values())


def company_id(f):
    return f["SK"].split("#")[1]


def to_review(me, everyone):
    need_on()
    me.need_sea()
    return {"people": [{**face(p), "review": {"note": "", "edited": False, **(p.get("review") or {}), "status": status(p)}}
                       for p in everyone if p.get("partnersOk") and p.get("cv")],
            "companies": [{"id": company_id(f), "at": f["at"][:10], "status": f["status"],
                           **{k: f.get(k, "") for k in ("company", "name", "email", "message")}} for f in companies()]}


def review(me, mid, to, note):
    need_on()
    me.need_sea()
    p = get(f"USER#{mid}", "PROFILE")
    if not p or not p.get("partnersOk") or not p.get("cv"):
        raise HttpError(404, "This person is not in Talent any more.", "no_member")
    if to not in ("approved", "changes") or (to == "changes" and not note):
        raise HttpError(400, "Write what should change.", "bad_review")
    again = to == status(p) == "approved"  # solo se vuelve a mirar tras un cambio: no hace falta otro correo
    r = {"status": to, "note": note if to == "changes" else "", "by": me.uid, "at": now_iso()}
    update(f"USER#{mid}", "PROFILE", {"review": r}, "attribute_exists(PK)")
    if not again:
        correo.send(p["email"], "Your talent card is out" if to == "approved" else "Your talent card needs a change", [
            f"Hi {p['name'].split()[0]},", "Companies approved by SEA can find you now. Your CV and email go only to the ones you accept."
            if to == "approved" else note], button=("Open my card", site() + "/talent/#cv"))
    return {"status": to, "note": r["note"]}


def review_company(me, cid, to, grant, revoke):
    need_on()
    me.need_sea()
    f = next((x for x in companies() if company_id(x) == cid), None)
    if not f or to not in ("approved", "declined"):
        raise HttpError(404, "We cannot find that company.", "no_company")
    if f["status"] == to:
        return
    if to == "approved":
        grant(me, f["email"], f.get("company") or f["name"])
    else:
        revoke(me, f["email"])
    # La aprobada no caduca: si no, desaparecería de la lista con el acceso puesto
    table.update_item(Key={"PK": f["PK"], "SK": f["SK"]}, ExpressionAttributeNames={"#s": "status"},
                      UpdateExpression="SET #s = :s" + (" REMOVE expires" if to == "approved" else ""), ExpressionAttributeValues={":s": to})
    if to == "approved":
        correo.send(f["email"], "You can search for talent at SEA", [
            f"Hi {f['name'].split()[0]},", "Your company has access to SEA Talent.",
            "Log in with this email address. If you do not have an account yet, create one with it."],
            button=("Open Talent", site() + "/talent/#search"))


def forget(uid):
    """Al borrar una cuenta: CV, guardados y peticiones, en los dos sentidos."""
    for r in received(uid) + sent(uid):
        delete(r["PK"], "META")
        delete(f"REQFROM#{r['company']}", f"{r['at']}#{r['id']}")
    for x in query(f"SAVED#{uid}") + query(f"SAVEDOF#{uid}", gsi=True):
        delete(x["PK"], x["SK"])
    for prefix in (f"cv/{uid}/", f"tmp/{uid}/"):
        for o in s3.list_objects_v2(Bucket=CV_BUCKET, Prefix=prefix).get("Contents", []):
            s3.delete_object(Bucket=CV_BUCKET, Key=o["Key"])
