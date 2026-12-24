"""Entradas para Google Wallet (enlace firmado) y Apple Wallet (.pkpass)."""
import base64
import hashlib
import io
import json
import os
import re
import time
import zipfile

from core import site, event_times, param, to_madrid

ORANGE = "#FF4B2B"


def google_on():
    return bool(param("google_issuer") and param("google_sa"))


def apple_on():
    return all(param(p) for p in ("apple_cert", "apple_key", "apple_wwdr", "apple_pass_type", "apple_team"))


def _b64(b):
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def _iso(ev):
    def f(u):
        off = int((to_madrid(u) - u).total_seconds() // 3600)
        return to_madrid(u).strftime("%Y-%m-%dT%H:%M:%S") + f"+0{off}:00"
    return [f(x) for x in event_times(ev)]


def google_url(ev, name, ticket, qr):
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding
    sa, issuer = json.loads(param("google_sa")), param("google_issuer")
    safe = lambda s: re.sub(r"[^A-Za-z0-9_.-]", "_", s)
    # La clase lleva una huella de los datos: si el evento cambia, las entradas nuevas usan los nuevos
    a, b = _iso(ev)
    tr = lambda s: {"defaultValue": {"language": "en", "value": s}}
    cls = {"issuerName": "SEA", "reviewStatus": "UNDER_REVIEW", "eventName": tr(ev["title"]),
           "dateTime": {"start": a, "end": b}, "hexBackgroundColor": ORANGE}
    if ev.get("place"):
        cls["venue"] = {"name": tr(ev["place"]), "address": tr(ev["place"])}
    cls["id"] = f"{issuer}.{safe(ev['id'])}_{hashlib.sha256(json.dumps(cls).encode()).hexdigest()[:8]}"
    obj = {"id": f"{issuer}.{safe(ticket)}", "classId": cls["id"], "state": "ACTIVE", "ticketHolderName": name,
           "ticketNumber": ticket, "barcode": {"type": "QR_CODE", "value": qr}}
    claims = {"iss": sa["client_email"], "aud": "google", "typ": "savetowallet", "iat": int(time.time()),
              "origins": [site()], "payload": {"eventTicketClasses": [cls], "eventTicketObjects": [obj]}}
    head = {"alg": "RS256", "typ": "JWT", "kid": sa.get("private_key_id", "")}
    msg = ".".join(_b64(json.dumps(x, separators=(",", ":")).encode()) for x in (head, claims))
    k = serialization.load_pem_private_key(sa["private_key"].encode(), None)
    return f"https://pay.google.com/gp/v/save/{msg}." + _b64(k.sign(msg.encode(), padding.PKCS1v15(), hashes.SHA256()))


def apple_pass(ev, name, ticket, qr):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.serialization import pkcs7
    a, b = _iso(ev)
    doc = {"formatVersion": 1, "passTypeIdentifier": param("apple_pass_type"), "teamIdentifier": param("apple_team"),
           "serialNumber": ticket, "organizationName": "SEA", "description": ev["title"], "logoText": "SEA",
           "foregroundColor": "rgb(10,10,10)", "labelColor": "rgb(10,10,10)", "backgroundColor": "rgb(255,75,43)",
           "relevantDate": a, "expirationDate": b,
           "barcodes": [{"format": "PKBarcodeFormatQR", "message": qr, "messageEncoding": "iso-8859-1"}],
           "eventTicket": {
               "primaryFields": [{"key": "event", "label": "EVENT", "value": ev["title"]}],
               "secondaryFields": [{"key": "when", "label": "WHEN", "value": a, "dateStyle": "PKDateStyleMedium",
                                    "timeStyle": "PKDateStyleShort", "ignoresTimeZone": True}],
               "auxiliaryFields": [{"key": "where", "label": "WHERE", "value": ev.get("place") or "To be announced"},
                                   {"key": "name", "label": "NAME", "value": name}]}}
    files = {"pass.json": json.dumps(doc, ensure_ascii=False).encode()}
    here = os.path.dirname(__file__)
    for f in ("icon.png", "icon@2x.png"):
        with open(os.path.join(here, "pase", f), "rb") as fh:
            files[f] = fh.read()
    files["manifest.json"] = json.dumps({n: hashlib.sha1(d).hexdigest() for n, d in files.items()}).encode()
    cert = x509.load_pem_x509_certificate(param("apple_cert").encode())
    pk = serialization.load_pem_private_key(param("apple_key").encode(), None)
    wwdr = x509.load_pem_x509_certificate(param("apple_wwdr").encode())
    files["signature"] = (pkcs7.PKCS7SignatureBuilder().set_data(files["manifest.json"])
                          .add_signer(cert, pk, hashes.SHA256()).add_certificate(wwdr)
                          .sign(serialization.Encoding.DER, [pkcs7.PKCS7Options.DetachedSignature, pkcs7.PKCS7Options.Binary]))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for n, d in files.items():
            z.writestr(n, d)
    return buf.getvalue()
