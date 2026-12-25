import pytest

pytest.importorskip("playwright.sync_api")

from _helpers import ui_login  # noqa: E402

pytestmark = pytest.mark.e2e


def test_enter_in_a_comment_does_not_approve(page, live_server):
    ui_login(page, live_server)
    page.goto(live_server + "/factory/approvals")
    raise_form = page.locator('form[action$="/factory/approvals/submit"], form:has(input[name=title])').first
    raise_form.locator("input[name=title]").fill("Enter key check")
    raise_form.locator("input[name=title]").press("Enter")          # an ordinary form still sends on Enter
    page.wait_for_load_state("load")
    form = page.locator('form:has(button[name=decision][value=approve])').first
    form.wait_for()
    posts = []
    page.on("request", lambda r: posts.append(r.url) if r.method == "POST" and "/decide" in r.url else None)
    form.locator("input[name=comment]").fill("still thinking")
    form.locator("input[name=comment]").press("Enter")
    page.wait_for_timeout(700)
    assert posts == [] and form.locator("input[name=comment]").input_value() == "still thinking"
    with page.expect_request("**/decide"):
        form.locator("button[value=approve]").click()
