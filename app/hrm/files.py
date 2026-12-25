"""Files attached to an HR record (safety incident, ER evidence): PDF / PNG / JPEG up to 5 MB, the bytes
decide the type (same check as the expense receipts). Stored base64 beside the record."""
import base64

from app.hrm.comp.common import Err

MAX_FILES = 10              # per record: the files live in the database


def picked(upload):
    return bool(upload and upload.filename)


def read(upload):
    """((name, mime, size, base64 text), None) or (None, error key)."""
    from app.hrm.expenses.services import read_receipt
    try:
        name, mime, raw = read_receipt(upload)
    except Err as e:
        return None, e.code.replace("hrm.exp.err.", "hrm.file.err.")
    return (name, mime, len(raw), base64.b64encode(raw).decode("ascii")), None


def raw_of(r):
    return r["file_name"] or "file", r["content_type"], base64.b64decode(r["content_b64"])
