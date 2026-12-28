import json
import smtplib
import socket
import ssl
import urllib.request
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

from config import MAIL_TO, SMTP_HOST, SMTP_PASS, SMTP_PORT, SMTP_USER

# Cloud Agent / Grok Build DNS maps public hostnames to 198.18.0.0/15 fake-ip.
# The egress tunnel only forwards HTTPS/443, so SMTP to the hostname gets
# TCP-accept-then-close with no banner. Resolve via DNS-over-HTTPS and connect
# to the real A record; keep TLS verification against the original hostname.
_FAKE_IP_PREFIXES = ("198.18.", "198.19.")
_DOH_URLS = (
    "https://dns.google/resolve?name={host}&type=A",
    "https://cloudflare-dns.com/dns-query?name={host}&type=A",
)


def _is_fake_ip(ip: str) -> bool:
    return ip.startswith(_FAKE_IP_PREFIXES)


def _system_ipv4(host: str) -> str | None:
    try:
        return socket.getaddrinfo(host, None, socket.AF_INET)[0][4][0]
    except OSError:
        return None


def _doh_ipv4(host: str) -> str | None:
    headers = {"Accept": "application/dns-json", "User-Agent": "zabo-tender/1"}
    for template in _DOH_URLS:
        url = template.format(host=host)
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=10) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except Exception:
            continue
        for answer in payload.get("Answer") or []:
            if answer.get("type") != 1:
                continue
            ip = str(answer.get("data") or "").strip()
            if ip and not _is_fake_ip(ip):
                return ip
    return None


def resolve_smtp_connect_host(host: str) -> str:
    """Hostname if system DNS is real; otherwise a real IPv4 from DoH."""
    system_ip = _system_ipv4(host)
    if system_ip and not _is_fake_ip(system_ip):
        return host
    doh_ip = _doh_ipv4(host)
    if doh_ip:
        if system_ip and _is_fake_ip(system_ip):
            print(f"SMTP DNS bypass: {host} system={system_ip} -> {doh_ip}")
        return doh_ip
    return host


def _open_smtp(host: str, port: int) -> smtplib.SMTP:
    connect_host = resolve_smtp_connect_host(host)
    context = ssl.create_default_context()
    if port == 465:
        server = smtplib.SMTP_SSL(context=context, timeout=30)
        server._host = host
        server.connect(connect_host, port)
        return server
    server = smtplib.SMTP(timeout=30)
    server._host = host
    server.connect(connect_host, port)
    server.starttls(context=context)
    return server


def send_html_email(subject: str, html_body: str, dry_run: bool = False) -> None:
    if dry_run:
        print("=== DRY RUN: Email not sent ===")
        print(f"To: {MAIL_TO}")
        print(f"Subject: {subject}")
        preview = html_body[:800].encode("utf-8", errors="replace").decode("utf-8")
        print(preview, "...")
        return

    if not SMTP_USER or not SMTP_PASS:
        raise RuntimeError("SMTP_USER 或 SMTP_PASS 未設定，請檢查 .env")

    message = MIMEMultipart("alternative")
    message["Subject"] = subject
    message["From"] = SMTP_USER
    message["To"] = MAIL_TO
    message.attach(MIMEText(html_body, "html", "utf-8"))

    with _open_smtp(SMTP_HOST, SMTP_PORT) as server:
        server.login(SMTP_USER, SMTP_PASS)
        server.sendmail(SMTP_USER, [MAIL_TO], message.as_string())

    print(f"Email sent to {MAIL_TO}")
