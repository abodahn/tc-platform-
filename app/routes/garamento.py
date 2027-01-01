"""
TC Platform — Garamento assistant routes.

  POST /garamento/chat             -> conversational reply (any logged-in user)
  POST /garamento/market-research  -> live approximate price for a PR line item
  GET  /garamento/hello            -> greeting + whether the assistant is enabled

All state-changing calls are CSRF-protected (the browser sends X-CSRF-Token,
handled globally in app/csrf.py).
"""
import threading
from functools import wraps

from flask import Blueprint, request, jsonify

from app.auth import login_required, permission_required, current_user
from app.services import garamento as g

bp = Blueprint("garamento", __name__, url_prefix="/garamento")

# An AI call holds one of the server's 8 threads for up to 85 s. Three at a time leave
# the rest to the pages; a fourth is told to try again, never queued.
# shortcut: counted per process, render.yaml runs one worker; move it to a table for more.
_AI_SLOTS = threading.BoundedSemaphore(3)


def ai_call(view):
    """An AI route: one of the shared slots, then the user's hourly limit for this tool
    (none for price research)."""
    @wraps(view)
    def run():
        from app.services import garamento_tools as gt
        if not g.is_enabled():
            return view()                    # answers "offline" without any model call
        user = current_user() or {}

        def not_now(error):
            lang = (request.get_json(silent=True) or {}).get("lang") or user.get("lang_pref")
            text = gt.text("ask.reply." + error, lang)
            return jsonify(ok=False, error=error, message=text, reply=text)

        if not _AI_SLOTS.acquire(blocking=False):
            return not_now("busy")
        try:
            # g.chat counts its own messages; a buyer may price a request of 100 lines one by one
            if view.__name__ not in ("chat", "market_research", "market_research_bulk") and not gt.rate_ok("%s:%s" % (view.__name__, user.get("username"))):
                return not_now("limit")
            g.end_read_tx()
            return view()
        finally:
            _AI_SLOTS.release()
    return run


@bp.get("/hello")
@login_required
def hello():
    from app.services import garamento_tools as gt
    return jsonify({"enabled": g.is_enabled(), "greeting": g.greeting(),
                    "ask_chips": gt.chips(current_user()) if g.is_enabled() and gt.available(current_user()) else []})


@bp.post("/chat")
@login_required
@ai_call
def chat():
    data = request.get_json(silent=True) or {}
    history = data.get("messages") or []
    if not isinstance(history, list):
        history = []
    user = current_user()
    lang = data.get("lang") if data.get("lang") in ("en", "ar", "tr") else (user or {}).get("lang_pref")
    result = g.chat(history, user=user, lang=lang or "en")
    return jsonify(result)


@bp.post("/market-research")
@permission_required("proc_purchasing", "proc_price_search")
@ai_call
def market_research():
    data = request.get_json(silent=True) or {}
    result = g.market_research(
        item=data.get("item", ""),
        description=data.get("description", ""),
        unit=data.get("unit", ""),
        qty=data.get("qty", 1),
        currency=data.get("currency", "EGP"),
        area=data.get("area", ""),
        radius_km=data.get("radius_km"),
        lang=data.get("lang", "en"),
    )
    status = 200 if result.get("ok") else (503 if result.get("offline") else 200)
    return jsonify(result), status


@bp.post("/market-research-bulk")
@permission_required("proc_purchasing", "proc_price_search")
@ai_call
def market_research_bulk():
    data = request.get_json(silent=True) or {}
    items = data.get("items") or []
    if not isinstance(items, list):
        items = []
    result = g.market_research_bulk(items, currency=data.get("currency", "EGP"),
                                    area=data.get("area", ""),
                                    radius_km=data.get("radius_km"),
                                    lang=data.get("lang", "en"))
    status = 200 if result.get("ok") else (503 if result.get("offline") else 200)
    return jsonify(result), status


@bp.post("/polish")
@login_required
@ai_call
def polish():
    data = request.get_json(silent=True) or {}
    result = g.polish(text=data.get("text", ""), kind=data.get("kind", "generic"))
    status = 200 if result.get("ok") else (503 if result.get("offline") else 200)
    return jsonify(result), status


@bp.post("/draft-pr")
@permission_required("proc_create")
@ai_call
def draft_pr():
    from app.approvals import constants as C
    from app.approvals import services as psvc
    data = request.get_json(silent=True) or {}
    departments = psvc.list_departments()
    g.end_read_tx()
    result = g.draft_pr(
        text=data.get("text", ""),
        departments=departments,
        units=C.UNITS,
        currency=data.get("currency", "EGP"),
    )
    status = 200 if result.get("ok") else (503 if result.get("offline") else 200)
    return jsonify(result), status


@bp.post("/triage")
@permission_required("maint_ticket_create")
@ai_call
def triage():
    data = request.get_json(silent=True) or {}
    result = g.triage_ticket(
        description=data.get("description", ""),
        machine=data.get("machine", ""),
        criticality=data.get("criticality", "medium"),
    )
    status = 200 if result.get("ok") else (503 if result.get("offline") else 200)
    return jsonify(result), status
