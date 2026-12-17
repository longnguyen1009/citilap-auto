"""Run with uv run python tests/check_realtime_state.py. Chrome, local fixtures only."""
from pathlib import Path

from jinja2 import Environment, FileSystemLoader
from playwright.sync_api import sync_playwright

web = Path(__file__).resolve().parents[1] / "app/web"
env = Environment(loader=FileSystemLoader(web / "templates"), autoescape=True)
html = env.from_string("""
{% extends "base.html" %}
{% block content %}<input id="editor"><div data-realtime-region="overview">A</div>{% endblock %}
""").render(request={"url": {"path": "/"}}, stop_all=False, stop_version="1")


def main():
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome", headless=True)
        page = browser.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.route("**/*", lambda route: route.abort())
        page.set_content(html)
        page.evaluate("""() => {
          window.EventSource = class extends EventTarget {
            constructor() { super(); window.stream = this; }
            close() {}
          };
          window.state = {ok:true, signatures:{overview:"A"}, stop_all:false, stop_version:"1"};
          window.setInterval = (fn, ms) => { if (ms === 5000) window.poll = fn; };
          window.fetch = async url => {
            if (url === "/api/realtime/state?scope=overview") return Response.json(state);
            if (url !== location.href || window.offline) return new Response("", {status:503});
            return new Response('<div data-realtime-region="overview">'+state.signatures.overview+'</div>');
          };
        }""")
        page.add_script_tag(path=str(web / "static/app.js"))
        page.wait_for_function("document.querySelector('#global-rt-text').textContent === 'Worker tắt'")
        editor = page.locator("#editor")
        region = page.locator("[data-realtime-region]")
        editor.fill("draft")
        page.evaluate("async () => { state.signatures.overview='B'; await poll(); }")
        assert region.inner_text() == "A" and editor.input_value() == "draft"
        editor.blur()
        page.evaluate("poll()")
        assert region.inner_text() == "B"
        page.evaluate("async () => { state.signatures.overview='C'; window.offline=true; await poll(); }")
        assert region.inner_text() == "B"
        page.evaluate("async () => { window.offline=false; await poll(); }")
        assert region.inner_text() == "C"
        page.evaluate("""() => {
          state.signatures.overview = "D";
          stream.dispatchEvent(new MessageEvent("message", {data:JSON.stringify({type:"resync"})}));
        }""")
        page.wait_for_function("document.querySelector('[data-realtime-region]').textContent === 'D'")
        for stopped, version in [(True, "2"), (False, "3")]:
            page.locator('[data-open-dialog="stop-all-dialog"]').click()
            assert page.locator("#stop-all-dialog").is_visible()
            page.evaluate("""async ([stop_all, stop_version]) => {
                Object.assign(state, {stop_all, stop_version}); await poll();
            }""", [stopped, version])
            assert not page.locator("#stop-all-dialog").is_visible()
            assert page.locator('#stop-all-dialog [name="enabled"]').input_value() == str(not stopped).lower()
            assert page.locator('[name="stop_version"]').input_value() == version
            assert page.locator("#stop-all-state").inner_text() == ("STOP_ALL" if stopped else "Cho phép gửi")
            page.evaluate("async () => { state.ok=false; await poll(); }")
            assert page.locator("#stop-all-state").inner_text() == "Chưa xác minh"
            confirm = page.locator('#stop-all-dialog form[method="post"] button')
            assert confirm.is_disabled() == stopped
            page.evaluate("async () => { state.ok=true; await poll(); }")
            assert confirm.is_enabled()
        assert not errors, errors
        browser.close()
        print("PASS deferred refresh, retry and stale STOP_ALL confirmation")


if __name__ == "__main__":
    main()
