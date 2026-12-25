"""Encryption + masking for the two identifiers HR keeps: national ID and bank account.

Key: TC_HRM_PII_KEY when set (recommended: survives a secret-key rotation), else the
app's secret key. If the key changes, old values cannot be read back (`dec` returns
None and the UI says so) — set TC_HRM_PII_KEY on every environment that holds real data.
"""
import base64
import hashlib
import hmac
import os
from datetime import date


def _secret():
    from flask import current_app
    return (os.getenv("TC_HRM_PII_KEY") or "").strip() or str(current_app.secret_key)


def _fernet():
    from cryptography.fernet import Fernet
    key = hashlib.sha256(("hrm-pii:" + _secret()).encode()).digest()
    return Fernet(base64.urlsafe_b64encode(key))


_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "0123456789" * 2)


def clean(v):
    """No spaces, and Arabic digits as 0-9: the same number typed on two keyboards is one value."""
    return "".join(str(v or "").split()).translate(_DIGITS)


def nid_birth(v):
    """Birth date 'YYYY-MM-DD' inside an Egyptian national ID (digit 1 = century, 2-7 = YYMMDD).
    None: not a 14-digit ID (a passport); '': the digits hold no possible date. Never log the ID."""
    v = clean(v)
    if not (v.isdigit() and len(v) == 14):
        return None
    try:
        d = date(1700 + 100 * int(v[0]) + int(v[1:3]), int(v[3:5]), int(v[5:7]))
    except ValueError:
        return ""
    return d.isoformat() if v[0] in "23" and d <= date.today() else ""


def enc(v):
    v = clean(v)
    return ("f1:" + _fernet().encrypt(v.encode()).decode()) if v else None


def dec(v):
    if not v:
        return ""
    if not str(v).startswith("f1:"):
        return None
    try:
        return _fernet().decrypt(str(v)[3:].encode()).decode()
    except Exception:
        return None


def keyed_hash(v):
    """Stable lookup key (duplicate check) that does not reveal the value."""
    v = clean(v)
    return hmac.new(_secret().encode(), ("nid:" + v).encode(), hashlib.sha256).hexdigest() if v else None


def mask(v, show=False):
    """Plain value for hrm_sensitive_view holders, else bullets + last 4."""
    if v is None:
        return None              # unreadable (key changed)
    if not v or show:
        return v
    return "•" * max(len(v) - 4, 2) + v[-4:]
