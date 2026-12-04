"""POST /api/ut — batch-translate visible user text into the reader's language."""
import time

from flask import Blueprint, jsonify, request

from app.auth import current_user, login_required
from app.db import get_db
from app.ut import core

bp = Blueprint("ut", __name__)

_RATE = {}           # username -> [window_start, calls]; per worker, good enough to stop abuse
_PER_MIN = 30


def _limited(username):
    now = time.time()
    w = _RATE.get(username)
    if not w or now - w[0] > 60:
        _RATE[username] = [now, 1]
        return False
    w[1] += 1
    return w[1] > _PER_MIN


@bp.route("/api/ut", methods=["POST"])
@login_required
def translate():
    data = request.get_json(silent=True) or {}
    lang = data.get("lang")
    texts = data.get("texts")
    if lang not in core.LANGS or not isinstance(texts, list) or len(texts) > core.MAX_BATCH:
        return jsonify({"ok": False, "error": "bad_request"}), 400
    texts = [t if isinstance(t, str) else "" for t in texts]
    if sum(len(t) for t in texts) > core.MAX_CHARS:
        return jsonify({"ok": False, "error": "too_long"}), 413
    if _limited(current_user()["username"]):
        return jsonify({"ok": False, "error": "slow_down"}), 429
    conn = get_db()
    try:
        out = core.translate_many(conn, texts, lang)
    finally:
        conn.close()
    return jsonify({"ok": True, "out": out})
