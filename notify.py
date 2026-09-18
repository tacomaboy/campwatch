"""campsite notify — dispatch notifications to console, toast, ntfy, Discord, and email.

Standard-library only.  Targets Windows 11 / Python 3.11.
Public functions never raise; every error is captured as a failure status string.
"""

from __future__ import annotations

import ctypes
import json
import os
import platform
import smtplib
import subprocess
import tempfile
import urllib.error
import urllib.request
from email.message import EmailMessage


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _fmt_status(name: str, ok: bool, detail: str = "") -> str:
    """Return a human-readable status line, e.g. 'toast: failed (timeout)'."""
    base = f"{name}: {'ok' if ok else 'failed'}"
    if detail:
        base += f" ({detail})"
    return base


def _ps_xml_escape(text: str) -> str:
    """Escape *text* for safe embedding inside XML *and* a PowerShell single-quoted string.

    Order: XML special chars first, then PowerShell single-quote doubling.
    """
    text = text.replace("&", "&amp;")
    text = text.replace("<", "&lt;")
    text = text.replace(">", "&gt;")
    text = text.replace('"', "&quot;")
    # PowerShell single-quoted literal: double any remaining single quotes
    text = text.replace("'", "''")
    return text


def _ascii_safe(text: str) -> str:
    """Return an ASCII-only version of *text* (replace unencodable chars with '?')."""
    return text.encode("ascii", errors="replace").decode("ascii")


# ---------------------------------------------------------------------------
# channel implementations  (each returns a status string, never raises)
# ---------------------------------------------------------------------------

def _do_console(subject: str, body: str, link: str) -> str:
    """Print a readable block to stdout."""
    try:
        bar = "=" * 50
        print(bar)
        print(f"  {subject}")
        print(bar)
        print(f"  {body}")
        if link:
            print(f"  -> {link}")
        print(bar)
        return _fmt_status("console", True)
    except Exception as exc:  # pragma: no cover
        return _fmt_status("console", False, repr(exc))


def _do_toast(subject: str, body: str, link: str) -> str:
    """Send a Windows desktop toast via PowerShell WinRT; fall back to MessageBox."""
    if platform.system() != "Windows":
        return "toast: skipped (not windows)"

    # Toasts are collapsed to a short summary - the full detail goes to the
    # console/ntfy/email channels, which have no length limit.
    summary = body.strip().replace("\r", "")
    if len(summary) > 220:
        summary = summary[:217].rstrip() + "..."
    if link:
        summary = f"{summary}\n{link}"

    escaped_subject = _ps_xml_escape(subject)
    escaped_body = _ps_xml_escape(summary)

    # Windows 11 only displays a toast for a *registered* AppUserModelID. An
    # invented id (e.g. 'Python.Notify') makes Show() succeed silently while
    # nothing ever appears on screen, so borrow PowerShell's own registered id.
    aumid = r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe"

    ps_script = (
        "Add-Type -AssemblyName System.Runtime.WindowsRuntime\n"
        "$null = [Windows.UI.Notifications.ToastNotificationManager, "
        "Windows.UI.Notifications, ContentType = WindowsRuntime]\n"
        "$null = [Windows.Data.Xml.Dom.XmlDocument, "
        "Windows.Data.Xml.Dom, ContentType = WindowsRuntime]\n"
        "$xml = New-Object Windows.Data.Xml.Dom.XmlDocument\n"
        f"$xml.LoadXml('<toast><visual><binding template=\"ToastText02\">"
        f"<text id=\"1\">{escaped_subject}</text>"
        f"<text id=\"2\">{escaped_body}</text>"
        f"</binding></visual></toast>')\n"
        "$toast = New-Object Windows.UI.Notifications.ToastNotification $xml\n"
        f"[Windows.UI.Notifications.ToastNotificationManager]"
        f"::CreateToastNotifier('{aumid}').Show($toast)\n"
    )

    tmp_path: str | None = None
    try:
        # Write the PowerShell script to a temp file
        fd, tmp_path = tempfile.mkstemp(suffix=".ps1", prefix="notify_")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(ps_script)

        CREATE_NO_WINDOW = 0x08000000
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
             "-File", tmp_path],
            timeout=25,
            creationflags=CREATE_NO_WINDOW,
            capture_output=True,
        )
        if proc.returncode == 0:
            return _fmt_status("toast", True)
        # Non-zero return → fall through to MessageBox below
        detail = proc.stderr.decode(errors="replace").strip()[:200] or f"exit {proc.returncode}"
        return _messagebox_fallback(subject, body, detail)
    except subprocess.TimeoutExpired:
        return _messagebox_fallback(subject, body, "timeout")
    except Exception as exc:
        return _messagebox_fallback(subject, body, repr(exc))
    finally:
        # Always clean up the temp file
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _messagebox_fallback(subject: str, body: str, detail: str) -> str:
    """Last-resort: show a Win32 MessageBox.  Returns a failure status string."""
    try:
        MB_ICONEXCLAMATION = 0x00000030
        msg = f"{body}\n\n({detail})" if detail else body
        ctypes.windll.user32.MessageBoxW(0, msg, subject, MB_ICONEXCLAMATION)
        # The message box *was* shown, so the user got the info, but the
        # toast channel itself failed.
        return _fmt_status("toast", False, f"fallback msgbox ({detail})")
    except Exception:
        return _fmt_status("toast", False, detail)


def _do_ntfy(subject: str, body: str, link: str, topic: str) -> str:
    """POST to ntfy.sh."""
    url = f"https://ntfy.sh/{topic}"
    headers = {
        "Title": _ascii_safe(subject),
        "Click": link,
        "Tags": "tent",
        "Content-Type": "text/plain; charset=utf-8",
    }
    data = body.encode("utf-8")
    try:
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=15) as resp:
            resp.read()
        return _fmt_status("ntfy", True)
    except urllib.error.HTTPError as exc:
        return _fmt_status("ntfy", False, f"HTTP {exc.code}")
    except urllib.error.URLError as exc:
        return _fmt_status("ntfy", False, str(exc.reason))
    except Exception as exc:
        return _fmt_status("ntfy", False, repr(exc))


def _do_discord(subject: str, body: str, link: str, webhook: str) -> str:
    """POST a JSON payload to a Discord webhook."""
    content = f"**{subject}**\n{body}\n{link}"[:1900]
    payload = json.dumps({"content": content}).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    try:
        req = urllib.request.Request(webhook, data=payload, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=15) as resp:
            resp.read()
        return _fmt_status("discord", True)
    except urllib.error.HTTPError as exc:
        return _fmt_status("discord", False, f"HTTP {exc.code}")
    except urllib.error.URLError as exc:
        return _fmt_status("discord", False, str(exc.reason))
    except Exception as exc:
        return _fmt_status("discord", False, repr(exc))


def _do_email(subject: str, body: str, link: str, ecfg: dict) -> str:
    """Send via SMTP (STARTTLS when configured)."""
    host = ecfg.get("smtp_host", "")
    port = int(ecfg.get("smtp_port", 587))
    username = ecfg.get("username", "")
    password = ecfg.get("password", "")
    from_addr = ecfg.get("from", "") or username
    to_addr = ecfg.get("to", "")
    use_tls = ecfg.get("use_tls", True)

    if not (host and username and to_addr):
        return _fmt_status("email", False, "incomplete config")

    try:
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = from_addr
        msg["To"] = to_addr
        msg.set_content(f"{body}\n\n{link}" if link else body)

        with smtplib.SMTP(host, port, timeout=30) as server:
            server.ehlo()
            if use_tls:
                server.starttls()
                server.ehlo()
            server.login(username, password)
            server.send_message(msg)

        return _fmt_status("email", True)
    except smtplib.SMTPException as exc:
        return _fmt_status("email", False, str(exc))
    except Exception as exc:
        return _fmt_status("email", False, repr(exc))


# ---------------------------------------------------------------------------
# public API
# ---------------------------------------------------------------------------

def send(subject: str, body: str, link: str, cfg: dict) -> list[str]:
    """Dispatch a notification to every enabled channel.

    Returns a list of status strings, e.g.
        ['console: ok', 'toast: ok', 'ntfy: failed (timeout)']

    This function **never** raises — every per-channel error is captured
    into the corresponding status string.
    """
    results: list[str] = []

    # --- console ---
    if cfg.get("console"):
        results.append(_do_console(subject, body, link))

    # --- toast (Windows only) ---
    if cfg.get("toast"):
        results.append(_do_toast(subject, body, link))

    # --- ntfy ---
    ntfy_topic = cfg.get("ntfy_topic", "")
    if ntfy_topic:
        results.append(_do_ntfy(subject, body, link, ntfy_topic))

    # --- discord ---
    discord_webhook = cfg.get("discord_webhook", "")
    if discord_webhook:
        results.append(_do_discord(subject, body, link, discord_webhook))

    # --- email ---
    email_cfg = cfg.get("email", {})
    if email_cfg.get("smtp_host") and email_cfg.get("username") and email_cfg.get("to"):
        results.append(_do_email(subject, body, link, email_cfg))

    return results


# ---------------------------------------------------------------------------
# self-test
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    sample_cfg: dict = {
        "console": True,
        "toast": True,
        "ntfy_topic": "",
        "discord_webhook": "",
        "email": {
            "smtp_host": "",
            "smtp_port": 587,
            "username": "",
            "password": "",
            "from": "",
            "to": "",
            "use_tls": True,
        },
    }

    print("Campsite notify — self-test (console + toast)\n")
    statuses = send(
        subject="Tent #3 — wind warning",
        body="Gusts expected 40 km/h after 19:00.  Stake guylines and secure gear.",
        link="https://campsite.example/track/3",
        cfg=sample_cfg,
    )

    print("\nStatuses:")
    for s in statuses:
        print(f"  {s}")
