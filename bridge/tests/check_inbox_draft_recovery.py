"""Run: uv run python tests/check_inbox_draft_recovery.py (isolated Chrome, no network)."""
import json

from check_inbox_list_polling import APP_JS, HTML, MOCKS
from playwright.sync_api import sync_playwright

SEND_MOCK_HOOK = """() => {
  window.qaSendCount = 0;
  window.qaSendHandler = null;
  const origFetch = window.fetch;
  window.fetch = async (url, opts) => {
    const u = String(url);
    if (u.endsWith('/human-reply')) {
      window.qaSendCount += 1;
      if (typeof window.qaSendHandler === 'function') {
        return await window.qaSendHandler(u, opts);
      }
      return new Response(JSON.stringify({ok: true, delivery_status: 'sent'}), {
        headers: {'Content-Type': 'application/json'},
      });
    }
    return await origFetch(url, opts);
  };
}"""


def main():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chrome", headless=True)
        page = browser.new_page()
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        document = HTML.replace(
            "</body>",
            f"<script>({MOCKS})();({SEND_MOCK_HOOK})();</script><script src='/app.js'></script></body>",
        )

        def route(request_route):
            if request_route.request.url == "http://inbox.test/app.js":
                request_route.fulfill(content_type="text/javascript", body=APP_JS.read_text(encoding="utf-8"))
            elif request_route.request.url == "http://inbox.test/":
                request_route.fulfill(content_type="text/html", body=document)
            else:
                request_route.abort()

        page.route("**/*", route)

        # 1. Original repro: same-tab reload restores unsent text + selected media without auto-sending
        page.goto("http://inbox.test/")
        page.wait_for_function("document.querySelector('#pk-live-reply-input').disabled === false")
        page.locator("#pk-live-reply-input").fill("Unsaved customer reply after refresh")
        page.evaluate(
            "window.__attachMediaToInbox({id: 'imgA', title: 'QA image', url: '/api/media/files/imgA', secretToken: 'must_not_persist'})"
        )
        raw_stored = page.evaluate("window.sessionStorage.getItem('citilap_inbox_drafts_v1')")
        assert raw_stored is not None
        parsed_stored = json.loads(raw_stored)
        assert "secretToken" not in raw_stored and "must_not_persist" not in raw_stored
        assert parsed_stored["drafts"]["A"]["media"] == [
            {"id": "imgA", "title": "QA image", "url": "/api/media/files/imgA"}
        ]

        page.reload()
        page.wait_for_function("document.querySelector('#pk-live-reply-input').disabled === false")
        assert page.locator("#pk-live-reply-input").input_value() == "Unsaved customer reply after refresh", (
            "Refreshing Inbox lost unsent reply"
        )
        assert page.locator("#pk-reply-media-ids").input_value() == "imgA", "Refreshing Inbox lost selected media"
        assert page.evaluate("window.qaSendCount") == 0, "Reload must never auto-send restored draft"

        # 2. Per-customer isolation (no cross-customer bleed on switch or reload)
        page.locator("[data-select-conv='B']").click()
        page.wait_for_function(
            "document.querySelector('#pancake-inbox-root').getAttribute('data-selected-conv') === 'B'"
            " && document.querySelector('#pk-live-reply-input').disabled === false"
        )
        assert page.locator("#pk-live-reply-input").input_value() == "", "Draft A bled into B"
        assert page.locator("#pk-reply-media-ids").input_value() == "", "Media A bled into B"
        page.locator("#pk-live-reply-input").fill("Draft for B only")

        # Reload (defaults back to A): A keeps A's draft, switching to B restores B's draft
        page.reload()
        page.wait_for_function("document.querySelector('#pk-live-reply-input').disabled === false")
        assert page.locator("#pk-live-reply-input").input_value() == "Unsaved customer reply after refresh"
        assert page.locator("#pk-reply-media-ids").input_value() == "imgA"
        page.locator("[data-select-conv='B']").click()
        page.wait_for_function(
            "document.querySelector('#pancake-inbox-root').getAttribute('data-selected-conv') === 'B'"
            " && document.querySelector('#pk-live-reply-input').disabled === false"
        )
        assert page.locator("#pk-live-reply-input").input_value() == "Draft for B only"

        # 3. Failed send preserves persisted draft across reload
        page.evaluate(
            "() => { window.qaSendHandler = () => new Response(JSON.stringify({detail: 'missing image'}), {status: 422, headers: {'Content-Type': 'application/json'}}); }"
        )
        page.locator("#pk-live-send-btn").click()
        page.wait_for_function("window.qaSendCount === 1 && !document.querySelector('#pk-live-send-btn').disabled")
        assert page.locator("#pk-live-reply-input").input_value() == "Draft for B only"
        page.reload()
        page.wait_for_function("document.querySelector('#pk-live-reply-input').disabled === false")
        page.locator("[data-select-conv='B']").click()
        page.wait_for_function(
            "document.querySelector('#pancake-inbox-root').getAttribute('data-selected-conv') === 'B'"
            " && document.querySelector('#pk-live-reply-input').disabled === false"
        )
        assert page.locator("#pk-live-reply-input").input_value() == "Draft for B only"

        # 4. Out-of-order acknowledged send of A while viewing B prunes A persistently without affecting B
        page.locator("[data-select-conv='A']").click()
        page.wait_for_function(
            "document.querySelector('#pancake-inbox-root').getAttribute('data-selected-conv') === 'A'"
            " && document.querySelector('#pk-live-reply-input').disabled === false"
        )
        page.evaluate("""() => {
          window.qaSendHandler = () => new Promise(resolve => { window.qaResolveSendA = resolve; });
        }""")
        page.locator("#pk-live-send-btn").click()
        page.wait_for_function("typeof window.qaResolveSendA === 'function'")
        page.locator("[data-select-conv='B']").click()
        page.wait_for_function(
            "document.querySelector('#pancake-inbox-root').getAttribute('data-selected-conv') === 'B'"
            " && document.querySelector('#pk-live-reply-input').disabled === false"
        )
        page.evaluate("""() => {
          window.qaResolveSendA(new Response(JSON.stringify({ok: true, delivery_status: 'sent'}), {
            headers: {'Content-Type': 'application/json'},
          }));
        }""")
        page.wait_for_function("""() => {
          const raw = window.sessionStorage.getItem('citilap_inbox_drafts_v1');
          const parsed = raw ? JSON.parse(raw) : {drafts: {}};
          return !parsed.drafts.A && parsed.drafts.B && parsed.drafts.B.text === 'Draft for B only';
        }""")
        # Reload -> A must NOT resurrect sent draft; B still has its unsent draft
        page.reload()
        page.wait_for_function("document.querySelector('#pk-live-reply-input').disabled === false")
        assert page.locator("#pk-live-reply-input").input_value() == "", "Sent draft A resurrected after reload"
        assert page.locator("#pk-reply-media-ids").input_value() == "", "Sent media A resurrected after reload"
        page.locator("[data-select-conv='B']").click()
        page.wait_for_function(
            "document.querySelector('#pancake-inbox-root').getAttribute('data-selected-conv') === 'B'"
            " && document.querySelector('#pk-live-reply-input').disabled === false"
        )
        assert page.locator("#pk-live-reply-input").input_value() == "Draft for B only"

        # 5. Clearing text and removing attachments deletes empty draft so reload does not resurrect it
        page.locator("#pk-live-reply-input").fill("")
        assert page.evaluate("window.sessionStorage.getItem('citilap_inbox_drafts_v1')") is None
        page.reload()
        page.wait_for_function("document.querySelector('#pk-live-reply-input').disabled === false")
        page.locator("[data-select-conv='B']").click()
        page.wait_for_function(
            "document.querySelector('#pancake-inbox-root').getAttribute('data-selected-conv') === 'B'"
            " && document.querySelector('#pk-live-reply-input').disabled === false"
        )
        assert page.locator("#pk-live-reply-input").input_value() == ""

        # 6. Corrupt JSON & unsafe stored media URLs do not break composer
        page.evaluate("window.sessionStorage.setItem('citilap_inbox_drafts_v1', '{corrupt-json')")
        page.reload()
        page.wait_for_function("document.querySelector('#pk-live-reply-input').disabled === false")
        assert page.locator("#pk-live-reply-input").input_value() == ""
        assert page.evaluate("window.sessionStorage.getItem('citilap_inbox_drafts_v1')") is None

        unsafe_payload = json.dumps({
            "v": 1,
            "drafts": {
                "A": {
                    "text": "Safe text",
                    "media": [
                        {"id": "bad1", "title": "XSS", "url": "javascript:alert(1)"},
                        {"id": "bad2", "title": "Bytes", "url": "data:image/png;base64,AAAA"},
                        {"id": "good1", "title": "Good", "url": "/api/media/files/good1"},
                    ],
                }
            },
        })
        page.evaluate("p => window.sessionStorage.setItem('citilap_inbox_drafts_v1', p)", unsafe_payload)
        page.reload()
        page.wait_for_function("document.querySelector('#pk-live-reply-input').disabled === false")
        assert page.locator("#pk-live-reply-input").input_value() == "Safe text"
        assert page.locator("#pk-reply-media-ids").input_value() == "good1"

        # 7. Unavailable / throwing sessionStorage gracefully falls back to in-memory switching
        blocked_page = browser.new_page()
        blocked_errors = []
        blocked_page.on("pageerror", lambda err: blocked_errors.append(str(err)))
        blocked_page.add_init_script("""(() => {
          Object.defineProperty(window, 'sessionStorage', {
            get() { throw new DOMException('Blocked', 'SecurityError'); },
          });
        })();""")
        blocked_page.route("**/*", route)
        blocked_page.goto("http://inbox.test/")
        blocked_page.wait_for_function("document.querySelector('#pk-live-reply-input').disabled === false")
        blocked_page.locator("#pk-live-reply-input").fill("In-memory draft A")
        blocked_page.locator("[data-select-conv='B']").click()
        blocked_page.wait_for_function(
            "document.querySelector('#pancake-inbox-root').getAttribute('data-selected-conv') === 'B'"
            " && document.querySelector('#pk-live-reply-input').disabled === false"
        )
        assert blocked_page.locator("#pk-live-reply-input").input_value() == ""
        blocked_page.locator("[data-select-conv='A']").click()
        blocked_page.wait_for_function(
            "document.querySelector('#pancake-inbox-root').getAttribute('data-selected-conv') === 'A'"
            " && document.querySelector('#pk-live-reply-input').disabled === false"
        )
        assert blocked_page.locator("#pk-live-reply-input").input_value() == "In-memory draft A"
        assert not blocked_errors, blocked_errors

        # Keep complete accepted text; persistence must never silently cut a long draft.
        long_draft = "L" * 9001
        page.locator("#pk-live-reply-input").fill(long_draft)
        page.reload()
        page.wait_for_function("document.querySelector('#pk-live-reply-input').disabled === false")
        assert page.locator("#pk-live-reply-input").input_value() == long_draft, "Reload silently truncated draft"

        assert not errors, errors
        browser.close()
        print("PASS draft recovery restores text/media, isolates convs, prunes sent, handles corrupt/blocked storage")


if __name__ == "__main__":
    main()
