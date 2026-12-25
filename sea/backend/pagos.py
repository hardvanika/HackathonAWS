"""Stripe por su API REST. Solo admite claves de prueba salvo que el stack se despliegue con RealPayments=true."""
import hashlib
import hmac
import json
import time
import urllib.error
import urllib.request
from urllib.parse import quote, urlencode

from core import REAL_PAYMENTS, site, HttpError, param


def key():
    k = param("stripe_key")
    return k if k.startswith(("sk_test_", "rk_test_")) or (REAL_PAYMENTS and k.startswith(("sk_live_", "rk_live_"))) else ""


def call(method, path, data=None, idem=None):
    k = key()
    if not k:
        raise HttpError(501, "Payments are not switched on yet.", "payments_off")
    h = {"Authorization": f"Bearer {k}", "Content-Type": "application/x-www-form-urlencoded"}
    if idem:
        h["Idempotency-Key"] = idem
    req = urllib.request.Request("https://api.stripe.com/v1/" + path, method=method, headers=h,
                                 data=urlencode(data).encode() if data else None)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        print("stripe:", e.code, e.read(400))
        raise HttpError(502, "The payment page could not be opened. Please try again.", "payment_error")
    except urllib.error.URLError as e:
        print("stripe:", e)
        raise HttpError(502, "The payment page could not be opened. Please try again.", "payment_error")


def checkout(ev, email, uid, ticket, expires):
    return call("POST", "checkout/sessions", {
        "mode": "payment", "payment_method_types[0]": "card", "customer_email": email, "expires_at": expires,
        "line_items[0][quantity]": 1, "line_items[0][price_data][currency]": "eur",
        "line_items[0][price_data][unit_amount]": int(ev["priceCents"]),
        "line_items[0][price_data][product_data][name]": ev["title"],
        "client_reference_id": ticket, "metadata[event]": ev["id"], "metadata[uid]": uid, "metadata[ticket]": ticket,
        "success_url": site() + "/profile/?paid={CHECKOUT_SESSION_ID}", "cancel_url": site() + "/#calendar",
    }, idem=f"sea-{ticket}")


def session(sid):
    return call("GET", "checkout/sessions/" + quote(str(sid)[:200], safe=""))


def verify_webhook(raw, header):
    wh = param("stripe_webhook")
    parts = [p.split("=", 1) for p in (header or "").split(",") if "=" in p]
    t = next((v for k, v in parts if k == "t"), "")
    if not wh or not t.isdigit() or abs(time.time() - int(t)) > 300:
        raise HttpError(400, "Bad signature")
    good = hmac.new(wh.encode(), f"{t}.".encode() + raw, hashlib.sha256).hexdigest()
    if not any(k == "v1" and hmac.compare_digest(good.encode(), v.encode()) for k, v in parts):
        raise HttpError(400, "Bad signature")
    return json.loads(raw)
