"""Correo con SES. Sin remitente configurado no se manda nada y la web lo sabe (features.email)."""
from html import escape

from botocore.exceptions import ClientError

from core import NOTIFY_EMAIL, SES_FROM, site, ses, sign


def page(title, paras, button=None, foot=""):
    """HTML sencillo con el estilo de la web: blanco, naranja y rejilla fina."""
    body = "".join(f'<p style="margin:0 0 16px;font-size:16px;line-height:1.55">{escape(p)}</p>' for p in paras)
    if button:
        body += (f'<p style="margin:24px 0"><a href="{escape(button[1])}" style="display:inline-block;background:#FF4B2B;'
                 f'color:#0A0A0A;font-weight:700;text-decoration:none;padding:14px 22px">{escape(button[0])}</a></p>')
    return (f'<div style="background:#fff;padding:32px 16px;font-family:Archivo,Arial,sans-serif;color:#0A0A0A">'
            f'<div style="max-width:520px;margin:0 auto"><div style="height:6px;background:#FF4B2B"></div>'
            f'<h1 style="font-size:26px;line-height:1.2;margin:28px 0 18px">{escape(title)}</h1>{body}'
            f'<p style="margin:32px 0 0;padding-top:16px;border-top:1px solid #ddd;font-size:13px;line-height:1.5;color:#555">'
            f'SEA, Spanish Entrepreneurship Association{foot}</p></div></div>')


def send(to, subject, paras, button=None, unsubscribe=False, reply_to=None):
    if not SES_FROM:
        print("email sin configurar:", subject)
        return False
    foot, headers = "", []
    if unsubscribe:
        url = f"{site()}/api/newsletter/unsubscribe?t={sign('unsub', to)}"
        foot = f'<br><a href="{url}" style="color:#555">Unsubscribe</a>'
        headers = [{"Name": "List-Unsubscribe", "Value": f"<{url}>"},
                   {"Name": "List-Unsubscribe-Post", "Value": "List-Unsubscribe=One-Click"}]
    text = "\n\n".join([subject, *paras, *([f"{button[0]}: {button[1]}"] if button else [])])
    if unsubscribe:
        text += f"\n\nUnsubscribe: {url}"
    simple = {"Subject": {"Data": subject, "Charset": "UTF-8"},
              "Body": {"Html": {"Data": page(subject, paras, button, foot), "Charset": "UTF-8"},
                       "Text": {"Data": text, "Charset": "UTF-8"}}}
    if headers:
        simple["Headers"] = headers
    args = dict(FromEmailAddress=f"SEA <{SES_FROM}>", Destination={"ToAddresses": [to]}, Content={"Simple": simple})
    if reply_to:
        args["ReplyToAddresses"] = [reply_to]
    try:
        ses.send_email(**args)
        return True
    except ClientError as e:
        # En modo de prueba de SES solo llegan a direcciones verificadas: la acción de la persona no debe fallar por eso
        print("ses:", e.response["Error"]["Code"], e.response["Error"]["Message"][:120])
        return False


def notify_team(subject, paras, reply_to=None):
    if NOTIFY_EMAIL:
        send(NOTIFY_EMAIL, subject, paras, reply_to=reply_to)
