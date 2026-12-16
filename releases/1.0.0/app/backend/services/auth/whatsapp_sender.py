"""
services/auth/whatsapp_sender.py
--------------------------------
The only code that talks to WhatsApp. Sends one-time codes through Meta's
WhatsApp Cloud API using an approved AUTHENTICATION message template.

Configuration (Render environment, never in code):
  WHATSAPP_TOKEN            permanent access token of the Meta system user
  WHATSAPP_PHONE_NUMBER_ID  id of the WhatsApp Business number that sends
  WHATSAPP_TEMPLATE_NAME    the approved authentication template's name
  WHATSAPP_TEMPLATE_LANG    its language code (default "en")
  WHATSAPP_REVIEW_TEMPLATE_NAME  approved template for the after-visit rating link (optional)

Modes
- Configured: real messages via https://graph.facebook.com.
- Not configured, development/test: the message is kept in DEV_SENT (and
  shared/data/dev-outbox/) so codes can be read while testing.
- Not configured, production: refused with a clear error, unless
  TEST_OTP_CODE is set (then nothing is sent; the fixed code works).

NOT VERIFIED against Meta's live docs from this codebase (their site was
unreachable when this was written): the request body below follows the
documented shape for authentication templates with a copy-code button
(body parameter + url button parameter, both the code). Confirm with a
real send before relying on it; a mismatch shows up as a logged
"whatsapp.send_failed" with Meta's status code.

The code itself is never logged.
"""
from __future__ import annotations

import httpx

from app_platform.config import DATA_DIR, get_settings
from app_platform.errors import AppError
from app_platform.logger import get_logger, mask_phone
from dbhandlers.database import utcnow

log = get_logger("whatsapp")
GRAPH = "https://graph.facebook.com/v21.0"
# Development/test only: the last messages "sent" without a WhatsApp account (tests read codes here).
DEV_SENT: list[dict] = []


class WhatsAppError(AppError):
    def __init__(self, message: str = "We couldn't send the WhatsApp code right now. Please try again in a minute."):
        super().__init__(502, "whatsapp_failed", message)


def configured() -> bool:
    s = get_settings()
    return bool(s.whatsapp_token and s.whatsapp_phone_number_id and s.whatsapp_template_name)


def send_otp(phone_e164: str, code: str) -> bool:
    """phone_e164 like +919876543210. Returns True if a message was sent (or kept, in development)."""
    s = get_settings()
    if not configured():
        if s.is_production:
            if s.test_otp_code:
                log.info("whatsapp skipped (not configured, TEST_OTP_CODE set) to=%s", mask_phone(phone_e164),
                         extra={"event": "whatsapp.skipped"})
                return False
            log.error("whatsapp not configured; cannot send code to=%s", mask_phone(phone_e164),
                      extra={"event": "whatsapp.not_configured"})
            raise WhatsAppError("Phone verification by WhatsApp isn't available yet. Please contact support.")
        outbox = DATA_DIR / "dev-outbox"
        outbox.mkdir(parents=True, exist_ok=True)
        (outbox / f"wa-{utcnow().strftime('%Y%m%dT%H%M%S%f')}.txt").write_text(
            f"WhatsApp to: {phone_e164}\nYour CENTRA code is {code}\n", encoding="utf-8")
        DEV_SENT.append({"to": phone_e164, "code": code})
        del DEV_SENT[:-50]
        return True
    payload = {
        "messaging_product": "whatsapp", "to": phone_e164.lstrip("+"), "type": "template",
        "template": {
            "name": s.whatsapp_template_name, "language": {"code": s.whatsapp_template_lang or "en"},
            "components": [
                {"type": "body", "parameters": [{"type": "text", "text": code}]},
                {"type": "button", "sub_type": "url", "index": "0", "parameters": [{"type": "text", "text": code}]},
            ],
        },
    }
    try:
        r = httpx.post(f"{GRAPH}/{s.whatsapp_phone_number_id}/messages", json=payload, timeout=15,
                       headers={"Authorization": f"Bearer {s.whatsapp_token}"})
    except httpx.HTTPError as exc:
        log.error("whatsapp network error %s to=%s", type(exc).__name__, mask_phone(phone_e164),
                  extra={"event": "whatsapp.send_failed", "reason": type(exc).__name__})
        if s.test_otp_code:
            return False
        raise WhatsAppError() from exc
    if r.status_code >= 300:
        try:
            err = r.json().get("error", {})
        except ValueError:
            err = {}
        log.error("whatsapp send failed status=%s meta_code=%s to=%s", r.status_code, err.get("code"),
                  mask_phone(phone_e164), extra={"event": "whatsapp.send_failed", "status": r.status_code,
                                                 "meta_code": err.get("code"), "meta_message": str(err.get("message", ""))[:200]})
        if s.test_otp_code:
            return False
        raise WhatsAppError()
    log.info("whatsapp code sent to=%s", mask_phone(phone_e164), extra={"event": "otp.sent", "channel": "whatsapp"})
    return True


def codes_deliverable() -> bool:
    """True when a WhatsApp code can actually reach someone: WhatsApp is configured, or this is local
    development with console email (codes then land in the dev outbox / DEV_SENT for testing)."""
    s = get_settings()
    return configured() or (not s.is_production and s.email_backend == "console")


def send_review_request(phone_e164: str, business_name: str, token: str) -> bool:
    """Sends the private rating link after a visit. Never raises: returns True only if Meta accepted it.

    Needs an approved template named by WHATSAPP_REVIEW_TEMPLATE_NAME with one body variable
    ({{1}} = business name) and a URL button whose URL ends in /review?t={{1}} (the token).
    Without it nothing is sent (in development the message is kept in DEV_SENT for tests).
    The token is never logged."""
    s = get_settings()
    if not (configured() and s.whatsapp_review_template_name):
        if not s.is_production:
            DEV_SENT.append({"to": phone_e164, "review_token": token, "business": business_name})
            del DEV_SENT[:-50]
        log.info("whatsapp review request skipped (not configured) to=%s", mask_phone(phone_e164),
                 extra={"event": "whatsapp.review_skipped"})
        return False
    payload = {
        "messaging_product": "whatsapp", "to": phone_e164.lstrip("+"), "type": "template",
        "template": {
            "name": s.whatsapp_review_template_name, "language": {"code": s.whatsapp_template_lang or "en"},
            "components": [
                {"type": "body", "parameters": [{"type": "text", "text": business_name[:60]}]},
                {"type": "button", "sub_type": "url", "index": "0", "parameters": [{"type": "text", "text": token}]},
            ],
        },
    }
    try:
        r = httpx.post(f"{GRAPH}/{s.whatsapp_phone_number_id}/messages", json=payload, timeout=15,
                       headers={"Authorization": f"Bearer {s.whatsapp_token}"})
    except httpx.HTTPError as exc:
        log.error("whatsapp review request network error %s to=%s", type(exc).__name__, mask_phone(phone_e164),
                  extra={"event": "whatsapp.send_failed", "kind": "review", "reason": type(exc).__name__})
        return False
    if r.status_code >= 300:
        try:
            err = r.json().get("error", {})
        except ValueError:
            err = {}
        log.error("whatsapp review request failed status=%s meta_code=%s to=%s", r.status_code, err.get("code"),
                  mask_phone(phone_e164), extra={"event": "whatsapp.send_failed", "kind": "review",
                                                 "status": r.status_code, "meta_code": err.get("code"),
                                                 "meta_message": str(err.get("message", ""))[:200]})
        return False
    log.info("whatsapp review request sent to=%s", mask_phone(phone_e164), extra={"event": "review.whatsapp_sent"})
    return True
