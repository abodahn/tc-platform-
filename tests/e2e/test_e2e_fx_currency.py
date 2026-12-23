"""A rate belongs to ONE currency: on every procurement form that asks for both,
changing the currency must not leave the old currency's rate in the box. (The
approval ladder routes on amount x rate, so a USD rate posted for a EUR request
is a wrong EGP value.)"""
import pytest

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import expect  # noqa: E402

from _helpers import ui_login  # noqa: E402

pytestmark = pytest.mark.e2e

VIEWS = pytest.mark.parametrize("lang,width", [("en", 1280), ("ar", 390)])
REQUESTER = {"username": "fx.e2e.requester", "id": 0}


def _sql(q, *a):
    from app.db import get_db
    conn = get_db()
    try:
        conn.execute(q, a)
        conn.commit()
    finally:
        conn.close()


@pytest.fixture(scope="module")
def prs(live_server):
    """gate = a USD request at 50.123456 back at the pricing gate, with a USD quote;
    imp = an import order carrying a USD charge."""
    from app.approvals import services as svc, imports as imp
    buyer = {"username": "admin", "role": "super_admin", "id": 1}

    def new(order_type):
        pid, _ = svc.create_pr({"title": "FX form", "department": "IT", "currency": "USD",
                                "order_type": order_type},
                               [{"item": "Bearing", "qty": 2, "unit_price": 0}],
                               REQUESTER, submit=False, priced=False)
        _sql("UPDATE pr_requests SET fx_rate=50.123456 WHERE id=?", pid)
        return pid

    gate, order = new("local"), new("import")
    ok, msg = svc.add_quote(gate, {"vendor": "Vendor A", "amount": 10, "currency": "USD",
                                   "fx_rate": 49.5, "payment_terms": "Cash", "vat_applies": "1"},
                            buyer, filename="q.pdf", content_type="application/pdf",
                            content_b64="JVBERi0xLjQ=")
    assert ok, msg
    _sql("UPDATE pr_requests SET status='pending' WHERE id=?", gate)
    _sql("UPDATE pr_requests SET status='po_issued', po_no='PO-FX-1' WHERE id=?", order)
    ok, msg = imp.add_charge(order, "PO-FX-1", {"kind": "freight", "amount": "10",
                                                "currency": "USD", "fx_rate": "48.123456"}, buyer)
    assert ok, msg
    yield {"gate": gate, "imp": order}
    _sql("UPDATE users SET lang_pref='en' WHERE username='admin'")   # as seeded: the session shares it


def _open(page, base, pid, lang, width):
    _sql("UPDATE users SET lang_pref=? WHERE username='admin'", lang)
    page.set_viewport_size({"width": width, "height": 844})
    ui_login(page, base)
    page.goto("%s/procurement/pr/%d" % (base, pid))
    page.evaluate("document.querySelectorAll('details').forEach(d => d.open = true)")


def _pick(form, code):
    """Choose a currency the way each control does it: through the searchable
    box when the select has one, else on the select itself."""
    sel = form.locator("select[name=currency]")
    if sel.is_visible():
        sel.select_option(code)
        return
    sel.evaluate("(s, v) => { s.value = v; ['input', 'change'].forEach(n =>"
                 " s.dispatchEvent(new Event(n, {bubbles: true}))); }", code)


def _check(form, own_rate):
    """`form` is on file in USD at `own_rate` (every digit of it: a re-save posts the box)."""
    fx = form.locator("input[name=fx_rate]")
    required = lambda: fx.evaluate("e => e.required && !e.disabled")   # noqa: E731
    expect(fx).to_have_value(own_rate)
    _pick(form, "EUR")
    expect(fx).to_have_value("")
    assert required()
    fx.fill("61.25")
    _pick(form, "EUR")                       # picking the same currency again is no change
    expect(fx).to_have_value("61.25")
    _pick(form, "TRY")
    expect(fx).to_have_value("")
    _pick(form, "EGP")
    assert not required()
    _pick(form, "USD")
    expect(fx).to_have_value(own_rate)


@VIEWS
def test_pricing_form(page, live_server, prs, lang, width):
    _open(page, live_server, prs["gate"], lang, width)
    expect(page.locator("html")).to_have_attribute("lang", lang)
    form = page.locator("form:has(#pfFx)")
    _check(form, "50.123456")
    _pick(form, "EUR")
    form.locator(".pf-price").fill("100")
    expect(page.locator("#pfEgp")).to_have_text("\u2014")      # no rate, no EGP figure
    page.fill("#pfFx", "60")
    form.locator(".pf-price").fill("101")                      # typing elsewhere keeps the rate
    expect(page.locator("#pfFx")).to_have_value("60")
    expect(page.locator("#pfEgp")).to_contain_text("EGP")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    # The browser's Back refills the form (EUR, 60) on a fresh page.
    page.goto(live_server + "/procurement/")
    page.go_back()
    expect(page.locator("#pfFx")).to_have_value("60")
    _pick(form, "USD")
    expect(page.locator("#pfFx")).to_have_value("50.123456")


@VIEWS
def test_quote_forms(page, live_server, prs, lang, width):
    _open(page, live_server, prs["gate"], lang, width)
    _check(page.locator("tr.qt-edit form[data-vat-form]"), "49.5")
    add = page.locator("#qtAdd form")
    fx = add.locator("input[name=fx_rate]")
    _pick(add, "USD")
    fx.fill("50")
    _pick(add, "EUR")
    expect(fx).to_have_value("")


@VIEWS
def test_landed_charge_forms(page, live_server, prs, lang, width):
    _open(page, live_server, prs["imp"], lang, width)
    _check(page.locator("form[action*='/charge']:has(input[name=fx_rate][value])"), "48.123456")
    add = page.locator("form[action*='/charge']:has(select[name=kind])")
    fx = add.locator("input[name=fx_rate]")
    _pick(add, "USD")
    fx.fill("50")
    _pick(add, "EUR")
    expect(fx).to_have_value("")
    assert fx.evaluate("e => e.required")
