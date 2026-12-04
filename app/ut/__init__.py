"""User-text translation: free text people type (comments, reasons, notes, chat)
shows in each READER's system language — Arabic, English or Turkish.

Templates wrap such text with {{ value|ut }}. A translation already in the cache
is rendered straight into the page (no flicker); anything new is fetched by
static/js/ut.js in one batch and cached for every later reader. The original is
always one tap away. The new-request form's own content is deliberately NOT
wrapped (owner 2026-12-04): item names and specs must stay exactly as typed.
"""
from app.ut.routes import bp  # noqa: F401
