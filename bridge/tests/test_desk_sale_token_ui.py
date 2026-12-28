"""Exercise only synthetic token controls, with all browser requests intercepted."""
from pathlib import Path

from playwright.sync_api import sync_playwright


def test_sale_reveal_copy_and_hide():
    source = (Path(__file__).parents[1] / "app/web/static/app.js").read_text("utf8")
    html = """
    <section id="desk-team">
      <form data-reveal-token method="post" action="/api/settings/desk-sessions/fake/reveal">
        <input type="hidden" name="csrf_token" value="fake">
        <button type="submit" disabled>Xem token</button>
        <div data-token-panel hidden><input type="text" readonly>
          <button type="button" data-copy-token>Copy</button>
          <button type="button" data-hide-token>Hide</button>
        </div>
        <small role="status"></small>
      </form>
    </section>
    """
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome", headless=True)
        page = browser.new_page(service_workers="block")
        calls = []
        pending = []

        def route_local(route):
            req = route.request
            if req.url == "https://fixture.invalid/":
                route.fulfill(content_type="text/html", body=html)
            elif req.url == "https://fixture.invalid/api/settings/desk-sessions/fake/reveal":
                calls.append((req.method, "csrf_token" in req.post_data))
                if len(calls) == 5:
                    pending.append(route)
                else:
                    route.fulfill(json={"token": "ctk_synthetic"})
            else:
                route.abort()

        page.route("**/*", route_local)
        page.goto("https://fixture.invalid/")
        page.clock.install()
        page.evaluate("""Object.defineProperty(navigator, 'clipboard', {
            value: {writeText: async value => {window.copied = value;}}
        })""")
        page.add_script_tag(content=source)
        page.set_default_timeout(3000)
        field = page.locator('input[type="text"]')
        for manual in (True, False):
            page.click('button[type="submit"]')
            field.wait_for(state="visible")
            assert field.input_value() == "ctk_synthetic"
            page.click("[data-copy-token]")
            assert page.evaluate("window.copied") == "ctk_synthetic"
            if manual:
                page.click("[data-hide-token]")
            else:
                page.clock.fast_forward(31000)
            assert field.is_hidden() and not field.input_value()
        def switch_tabs():
            page.evaluate("""() => {
                Object.defineProperty(document, 'hidden', {value: true, configurable: true});
                document.dispatchEvent(new Event('visibilitychange'));
                delete document.hidden;
                document.dispatchEvent(new Event('visibilitychange'));
            }""")

        for event in ("visibilitychange", "pagehide"):
            page.click('button[type="submit"]')
            field.wait_for(state="visible")
            if event == "visibilitychange":
                switch_tabs()
            else:
                page.evaluate("window.dispatchEvent(new Event('pagehide'))")
            assert field.is_hidden() and not field.input_value()
        with page.expect_request("**/fake/reveal"):
            page.click('button[type="submit"]')
        switch_tabs()
        pending.pop().fulfill(json={"token": "ctk_delayed"})
        page.wait_for_selector('button[type="submit"]:enabled')
        assert field.is_hidden() and not field.input_value()
        assert calls == [("POST", True)] * 5
        browser.close()
