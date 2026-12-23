"""A double tap on a slow phone must not book twice: every POST form in the
warehouse, shipping, cut room, wash and trace pages carries data-once, and the
app.js handler behind it frees the form again after the browser's Back button."""
import re
import shutil
import subprocess
from pathlib import Path

import pytest

APP = Path(__file__).resolve().parents[1] / "app"
FOLDERS = ("warehouse", "shipping", "cutroom", "wash", "trace")
POST_FORM = re.compile(r"""<form\b(?=[^>]*\bmethod\s*=\s*["']?post\b)[^>]*>""", re.I)


@pytest.mark.parametrize("folder", FOLDERS)
def test_every_post_form_is_sent_once(folder):
    forms = [(p.name, m.group(0)) for p in sorted((APP / "templates" / folder).rglob("*.html"))
             for m in POST_FORM.finditer(p.read_text(encoding="utf-8"))]
    assert forms, "no POST form found in %s: has the folder moved?" % folder
    assert [f for f in forms if not re.search(r"\sdata-once(?=[\s>=])", f[1])] == []


# Runs the real handler from app.js with a stub window, document and form.
_JS = r"""
const assert = require('assert');
const all = require('fs').readFileSync(process.argv[1], 'utf8');
const src = all.slice(all.indexOf('One submit per form ([data-once])'));
const L = {}, on = (t, f) => { (L[t] = L[t] || []).push(f); };
const form = (once) => { const a = once ? { 'data-once': '' } : {}; return { dataset: {}, a,
  hasAttribute: (n) => n in a, setAttribute: (n, v) => { a[n] = v; }, removeAttribute: (n) => { delete a[n]; } }; };
const f = form(true), plain = form(false);
const doc = { addEventListener: on,
  querySelectorAll: (s) => { assert.equal(s, 'form[data-sent]'); return [f, plain].filter((x) => x.dataset.sent); } };
new Function('window', 'document', '//' + src)({ addEventListener: on }, doc);
const send = (target, cancelled) => { const e = { target, defaultPrevented: !!cancelled,
  preventDefault() { this.defaultPrevented = true; } }; L.submit.forEach((h) => h(e)); return !e.defaultPrevented; };
const show = (persisted) => (L.pageshow || []).forEach((h) => h({ persisted }));
send(f, true);                                       // cancelled by a dialog or fetch: not locked
assert.equal(send(f), true, 'first tap goes');
assert.equal(send(f), false, 'second tap is stopped');
show(false);
assert.equal(send(f), false, 'an ordinary page load does not unlock');
show(true);
assert.equal('aria-busy' in f.a, false, 'no longer busy after Back');
assert.equal(send(f), true, 'after Back the form works again');
assert.equal(send(f), false, 'and is again sent once');
assert.equal(send(plain) && send(plain), true, 'forms without data-once are untouched');
"""


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_second_tap_stopped_and_back_button_frees_the_form():
    r = subprocess.run(["node", "-e", _JS, str(APP / "static" / "js" / "app.js")],
                       capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr
