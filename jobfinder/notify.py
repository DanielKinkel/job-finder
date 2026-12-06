"""Sends the daily email with new strong matches over SMTP (settings come from GitHub secrets)."""
import html
import os
import smtplib
import ssl
from email.message import EmailMessage


def send(hits):
    host = os.environ.get("SMTP_HOST")
    user = os.environ.get("SMTP_USER")
    password = os.environ.get("SMTP_PASSWORD")
    to = [a.strip() for a in os.environ.get("MAIL_TO", "").split(",") if a.strip()]
    if not (host and user and password and to):
        print("Email settings missing: not sending")
        return
    port = int(os.environ.get("SMTP_PORT", "587"))
    dash = os.environ.get("DASHBOARD_URL", "")

    def item(h):
        track = "Public health" if h.get("track") == "ph" else "Transitional"
        return (f'<tr><td style="font:700 22px sans-serif;padding:10px 12px;vertical-align:top;color:#00804f">{h["score"]}</td>'
                f'<td style="padding:10px 0;font:15px/1.45 sans-serif"><a href="{html.escape(h["url"])}" style="color:#0b0b0b;font-weight:700">'
                f'{html.escape(h["title"])}</a><br><span style="color:#555">{html.escape(h["employer"])} · {html.escape(h.get("location", ""))} · {track}</span>'
                f'<br>{html.escape(h.get("reason", ""))}</td></tr>')

    body = (f'<p style="font:15px sans-serif">{len(hits)} new promising job{"s" if len(hits) != 1 else ""} today:</p>'
            f'<table style="border-collapse:collapse">{"".join(item(h) for h in hits)}</table>'
            + (f'<p style="font:15px sans-serif"><a href="{html.escape(dash)}">Open the dashboard</a></p>' if dash else ""))
    text = "\n\n".join(f'{h["score"]}  {h["title"]} – {h["employer"]}\n{h.get("reason", "")}\n{h["url"]}' for h in hits)

    msg = EmailMessage()
    msg["Subject"] = f"Job finder: {len(hits)} new match{'es' if len(hits) != 1 else ''} (top: {hits[0]['score']})"
    msg["From"] = os.environ.get("MAIL_FROM", user)
    msg["To"] = ", ".join(to)
    msg.set_content(text + (f"\n\nDashboard: {dash}" if dash else ""))
    msg.add_alternative(body, subtype="html")

    if port == 465:
        with smtplib.SMTP_SSL(host, port, context=ssl.create_default_context(), timeout=30) as s:
            s.login(user, password)
            s.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=30) as s:
            s.starttls(context=ssl.create_default_context())
            s.login(user, password)
            s.send_message(msg)
    print(f"Email sent to {len(to)} recipient(s) with {len(hits)} matches")
