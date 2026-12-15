"""
services/booking/upi.py
-----------------------
Deposits are paid by UPI straight to the business's own UPI id (no
payment gateway, no CENTRA fee, money never passes through CENTRA).

This file only BUILDS the payment request: the standard UPI deep link
(upi://pay?...) that opens PhonePe / Google Pay / CRED / any UPI app with
the payee, amount and note filled in, and a QR code of the same link for
people on a laptop. CENTRA cannot see whether the money arrived: the
customer taps "I've paid" (engine.claim_deposit) and the business confirms
in its dashboard after checking its UPI app (engine.owner_deposit_action).
"""
from __future__ import annotations

import re
from urllib.parse import quote

import segno

from app_platform.errors import bad_request

# name@handle: the part before @ is 2-256 of letters, digits, '.', '-', '_'; the bank handle is letters
# (e.g. okicici, ybl, paytm, axl). This is the format NPCI apps accept; it does not prove the id exists.
_UPI_RE = re.compile(r"^[A-Za-z0-9._\-]{2,256}@[A-Za-z][A-Za-z0-9]{1,63}$")
_REF_RE = re.compile(r"^[A-Za-z0-9]{6,35}$")


def clean_upi_id(value: str) -> str:
    v = (value or "").strip()
    if not _UPI_RE.match(v):
        raise bad_request("Enter a valid UPI ID, for example yourbusiness@okicici.", code="bad_upi_id")
    return v.lower()


def clean_upi_name(value: str) -> str:
    v = " ".join((value or "").split())
    if not 2 <= len(v) <= 100:
        raise bad_request("Enter the name your UPI ID is registered to.", code="bad_upi_name")
    return v


def clean_ref(value: str) -> str:
    """The UPI reference (UTR / transaction id) the customer copies from their app. Optional."""
    v = "".join((value or "").split())
    if not v:
        return ""
    if not _REF_RE.match(v):
        raise bad_request("The UPI reference should be the 12-digit number (or transaction ID) shown in your "
                          "UPI app. You can also leave it empty.", code="bad_upi_ref")
    return v


def pay_link(upi_id: str, payee: str, amount_paise: int, note: str) -> str:
    """Standard UPI intent link. Every value is percent-encoded so a name or note can't break the link."""
    amount = f"{amount_paise / 100:.2f}"
    parts = [("pa", upi_id), ("pn", payee), ("am", amount), ("cu", "INR"), ("tn", note[:50])]
    return "upi://pay?" + "&".join(f"{k}={quote(v, safe='@.')}" for k, v in parts)


def qr_data_uri(link: str) -> str:
    """SVG QR code of the link as a data: URI (the page's content policy allows data: images)."""
    return segno.make(link, error="m").svg_data_uri(scale=5, border=2)
