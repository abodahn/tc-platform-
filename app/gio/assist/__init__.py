"""Garments IO · assist lane — ask the floor (AI or offline) and the daily insights."""

TILES = [
    {"lane": "assist", "key": "ask", "i18n": "gio.assist.tile.ask", "en": "Ask the floor",
     "desc_i18n": "gio.assist.tile.ask_desc",
     "desc_en": "Type a question in Arabic, English or Turkish — answered from live floor data.",
     "icon": "search", "endpoint": "gio.assist_ask", "perm": "gio_view", "group": "management", "primary": True},
    {"lane": "assist", "key": "insights", "i18n": "gio.assist.tile.insights", "en": "Daily insights",
     "desc_i18n": "gio.assist.tile.insights_desc",
     "desc_en": "What changed today: efficiency drops, rising defects, machines, orders at risk.",
     "icon": "sparkles", "endpoint": "gio.assist_insights", "perm": "gio_view", "group": "management",
     "primary": False},
]


def sweep(conn):
    """Hub alert sweep (every 2 min): pushes the day's top 3 insights once, after 10:00 Cairo."""
    from app.gio.assist.services import sweep as _sweep
    _sweep(conn)
