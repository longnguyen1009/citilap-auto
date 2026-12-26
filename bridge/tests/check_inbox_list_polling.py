"""Run: uv run python tests/check_inbox_list_polling.py (local Chrome, no network)."""
from pathlib import Path

from playwright.sync_api import sync_playwright

APP_JS = Path(__file__).resolve().parents[1] / "app/web/static/app.js"
HTML = """<!doctype html><html><body>
<section id="pancake-inbox-root" data-selected-conv="A"
 data-handoff-filter="WAITING_HUMAN" data-csrf="qa">
 <details id="pk-channel-health"><summary></summary><div></div></details>
 <div id="pk-conv-list">
  <div data-pk-conv-item="A" data-conv-name="A"><button data-select-conv="A">A</button></div>
  <div data-pk-conv-item="B" data-conv-name="B"><button data-select-conv="B">B</button></div>
 </div>
 <span id="pk-total-conv-count">2</span>
 <div id="pk-load-more-convs-wrap"><button id="pk-load-more-convs-btn">More</button></div>
 <span id="pk-outside-filter" hidden></span>
 <div id="pk-live-messages"></div>
 <form id="pk-live-reply-form">
  <input type="hidden" id="pk-reply-media-ids" value="">
  <div id="pk-attached-media-tray" hidden></div>
  <textarea id="pk-live-reply-input"></textarea>
  <button id="pk-live-send-btn">Send</button>
 </form>
</section></body></html>"""
MOCKS = """() => {
  window.qaIntervals = [];
  window.qaItems = [{id: 'B', customer_name: 'B', handoff_state: 'WAITING_HUMAN'}];
  window.qaLiveHandler = null;
  window.setInterval = (fn, ms) => {qaIntervals.push({fn, ms}); return qaIntervals.length;};
  window.fetch = async (url) => {
    const u = String(url);
    if (u.startsWith('/api/inbox/live?')) {
      if (typeof window.qaLiveHandler === 'function') {
        return await window.qaLiveHandler(u);
      }
      return new Response(JSON.stringify({ok: true, has_more: false, conversations: qaItems}), {
        headers: {'Content-Type': 'application/json'},
      });
    }
    let data = {ok: true};
    if (u.endsWith('/messages')) {
      if (window.qaDenied) return new Response("", {status: 403});
      const id = u.split('/')[3];
      data = {ok: true, conversation: {id, handoff_state: 'HUMAN_ACTIVE'}, messages: []};
    } else if (u.endsWith('/crm-extras')) data = {ok: true, notes: [], tags: []};
    return new Response(JSON.stringify(data), {headers: {'Content-Type': 'application/json'}});
  };
}"""


POLL_FN_JS = (
    "(() => {"
    " const item = qaIntervals.find(i => i.ms === 2500);"
    " if (!item) throw new Error('pollInboxRealtime interval not registered');"
    " return item.fn;"
    " })()"
)


def main():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chrome", headless=True)
        page = browser.new_page()
        page.route("**/*", lambda route: route.abort())
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.set_content(HTML)
        page.evaluate(MOCKS)
        page.evaluate("""() => {
          window.EventSource = class extends EventTarget {
            constructor() { super(); window.inboxStream = this; }
            close() {}
          };
          window.emit = type => inboxStream.dispatchEvent(
            new MessageEvent("message", {data:JSON.stringify({type})})
          );
        }""")
        page.add_script_tag(path=str(APP_JS))
        page.wait_for_function("document.querySelector('#pk-live-reply-input').disabled === false")

        # Attach draft + media for A before filtered polling removes A from sidebar
        page.locator("#pk-live-reply-input").fill("draft A must survive")
        page.evaluate("window.__attachMediaToInbox({id: 'imgA', title: 'Anh A', url: '/api/media/files/imgA'})")

        # 1. Original repro: A removed from WAITING_HUMAN list, B remains, A draft & media & active conv survive
        page.evaluate(f"async () => await ({POLL_FN_JS})()")
        ids = page.locator("[data-pk-conv-item]").evaluate_all(
            "rows => rows.map(row => row.getAttribute('data-pk-conv-item'))"
        )
        assert ids == ["B"], f"Filtered polling retained absent conversation: {ids}"
        assert not page.locator("#pk-outside-filter").evaluate("el => el.hidden")
        assert page.locator("#pk-live-reply-input").input_value() == "draft A must survive"
        assert page.locator("#pk-reply-media-ids").input_value() == "imgA"
        assert page.locator("#pancake-inbox-root").get_attribute("data-selected-conv") == "A"
        assert page.locator("#pk-total-conv-count").text_content() == "1"

        # Losing access while pinned must block sending without discarding the draft.
        page.evaluate("window.qaDenied = true")
        page.evaluate(f"async () => await ({POLL_FN_JS})()")
        assert page.locator("#pk-live-send-btn").is_disabled()
        page.evaluate("window.qaDenied = false")
        page.evaluate(f"async () => await ({POLL_FN_JS})()")
        assert page.locator("#pk-live-send-btn").is_enabled()
        assert page.locator("#pk-live-reply-input").input_value() == "draft A must survive"
        assert page.locator("#pk-reply-media-ids").input_value() == "imgA"

        # 2. Empty filtered snapshot removes remaining rows, shows empty state, updates count to 0, preserves draft/media
        page.evaluate("qaItems = []")
        page.evaluate(f"async () => await ({POLL_FN_JS})()")
        assert page.locator("[data-pk-conv-item]").count() == 0, "Empty snapshot retained stale rows"
        assert page.locator(".pk-empty-list").count() == 1, "Empty snapshot missing empty placeholder"
        assert page.locator("#pk-total-conv-count").text_content() == "0"
        assert page.locator("#pk-live-reply-input").input_value() == "draft A must survive"
        assert page.locator("#pk-reply-media-ids").input_value() == "imgA"

        # 3. Recovery from empty state removes placeholder, renders new rows in exact order, updates count
        page.evaluate("""qaItems = [
          {id: 'C', customer_name: 'Khach C', handoff_state: 'WAITING_HUMAN'},
          {id: 'B', customer_name: 'Khach B', handoff_state: 'WAITING_HUMAN'}
        ]""")
        page.evaluate(f"async () => await ({POLL_FN_JS})()")
        assert page.locator(".pk-empty-list").count() == 0, "Empty placeholder not cleared on recovery"
        ids_rec = page.locator("[data-pk-conv-item]").evaluate_all(
            "rows => rows.map(row => row.getAttribute('data-pk-conv-item'))"
        )
        assert ids_rec == ["C", "B"], f"Expected recovery order ['C', 'B'], got {ids_rec}"
        assert page.locator("#pk-total-conv-count").text_content() == "2"
        assert page.locator("#pk-live-reply-input").input_value() == "draft A must survive"

        # 4. Error / malformed / network-failure responses preserve existing list ['C', 'B'] and count '2'
        bad_modes = [
            "() => new Response('err', {status: 503})",
            "() => Promise.reject(new TypeError('offline'))",
            "() => new Response('not-json{', {status: 200, headers: {'Content-Type': 'application/json'}})",
            "() => new Response(JSON.stringify({ok: false, conversations: []}), {status: 200, headers: {'Content-Type': 'application/json'}})",
            "() => new Response(JSON.stringify({ok: true}), {status: 200, headers: {'Content-Type': 'application/json'}})",
            "() => new Response(JSON.stringify({ok: true, conversations: [null]}), {status: 200, headers: {'Content-Type': 'application/json'}})",
            "() => new Response(JSON.stringify({ok: true, conversations: [{customer_name: 'missing id'}]}), {status: 200, headers: {'Content-Type': 'application/json'}})",
        ]
        for mode_js in bad_modes:
            page.evaluate(f"() => {{ window.qaLiveHandler = {mode_js}; }}")
            page.evaluate(f"async () => await ({POLL_FN_JS})()")
            cur_ids = page.locator("[data-pk-conv-item]").evaluate_all(
                "rows => rows.map(row => row.getAttribute('data-pk-conv-item'))"
            )
            assert cur_ids == ["C", "B"], f"Bad response clobbered list: {cur_ids}"
            assert page.locator("#pk-total-conv-count").text_content() == "2"

        # 5. Overlapping polls: older slow poll must NOT overwrite newer resolved snapshot
        page.evaluate("""() => {
          window.qaDeferred = [];
          window.qaLiveHandler = () => new Promise(resolve => window.qaDeferred.push(resolve));
        }""")
        page.evaluate(f"""async () => {{
          const poll = {POLL_FN_JS};
          const p1 = poll();
          const p2 = poll();
          // Resolve poll 2 first (newer)
          qaDeferred[1](new Response(JSON.stringify({{
            ok: true, conversations: [{{id: 'NEW_2', customer_name: 'New 2', handoff_state: 'WAITING_HUMAN'}}]
          }}), {{headers: {{'Content-Type': 'application/json'}}}}));
          await p2;
          // Resolve poll 1 later (older stale)
          qaDeferred[0](new Response(JSON.stringify({{
            ok: true, conversations: [{{id: 'OLD_1', customer_name: 'Old 1', handoff_state: 'WAITING_HUMAN'}}]
          }}), {{headers: {{'Content-Type': 'application/json'}}}}));
          await p1;
        }}""")
        overlap_ids = page.locator("[data-pk-conv-item]").evaluate_all(
            "rows => rows.map(row => row.getAttribute('data-pk-conv-item'))"
        )
        assert overlap_ids == ["NEW_2"], f"Stale overlapping poll overwrote newer snapshot: {overlap_ids}"
        assert page.locator("#pk-total-conv-count").text_content() == "1"

        # 6. Clicking a recovered/newly rendered row switches active conversation cleanly
        page.evaluate("() => { window.qaLiveHandler = null; }")
        page.locator("[data-select-conv='NEW_2']").click()
        page.wait_for_function("document.querySelector('#pancake-inbox-root').getAttribute('data-selected-conv') === 'NEW_2'")
        assert page.locator("#pk-outside-filter").evaluate("el => el.hidden")
        assert page.locator("#pk-live-reply-input").input_value() == ""
        assert page.locator("#pk-reply-media-ids").input_value() == ""

        # 7. Healthy stream uses one fallback every four ticks. Disconnect restores fast polling.
        page.evaluate("""() => {
          window.reads = 0;
          window.qaLiveHandler = () => {
            reads++;
            return Response.json({ok:true, conversations:[{id:"NEW_2"}]});
          };
          emit("connected");
        }""")
        page.wait_for_function("reads === 1")
        page.evaluate(f"async () => {{ for (let i=0; i<3; i++) await ({POLL_FN_JS})(); }}")
        assert page.evaluate("reads") == 1
        page.evaluate(f"async () => await ({POLL_FN_JS})()")
        assert page.evaluate("reads") == 2
        page.evaluate("inboxStream.dispatchEvent(new Event('error'))")
        page.evaluate(f"async () => await ({POLL_FN_JS})()")
        assert page.evaluate("reads") == 3
        page.evaluate("for (let i=0; i<100; i++) emit('resync')")
        page.wait_for_function("reads === 4")
        assert page.locator("#pancake-inbox-root").get_attribute("data-selected-conv") == "NEW_2"

        # Coalesce notifications that arrive during a slow refresh, then run one trailing read.
        page.evaluate("""() => {
          window.qaDeferred = [];
          window.qaLiveHandler = () => new Promise(resolve => window.qaDeferred.push(resolve));
          emit("resync");
        }""")
        page.wait_for_function("qaDeferred.length === 1")
        page.evaluate("for (let i=0; i<100; i++) emit('resync')")
        page.wait_for_timeout(120)
        assert page.evaluate("qaDeferred.length") == 1
        page.evaluate("qaDeferred[0](Response.json({ok:true, conversations:qaItems}))")
        page.wait_for_function("qaDeferred.length === 2")
        page.evaluate("""qaDeferred[1](Response.json({ok:true, conversations:qaItems, channel_health:[
          {kind:'meta',label:'<b>Page</b>',state:'ERROR',age:15,duration_ms:200},
          {kind:'zalo',label:'Shop',state:'OK',age:1,duration_ms:12}
        ]}))""")
        page.wait_for_function("document.querySelector('#pk-channel-health summary').textContent.includes('1/2')")
        assert page.locator("#pk-channel-health b").count() == 0
        assert "Lỗi quét" in page.locator("#pk-channel-health").text_content()
        # A delayed tie, a delivery patch, then a burst split over two pages.
        page.evaluate("""() => {
          window.qaLiveHandler = () => Response.json({ok:true, conversations:[{id:"NEW_2"}]});
          const fallback = window.fetch;
          const msg = id => ({id, created_at:"2026-12-17T10:00:00+00:00", content_text:id,
            sender_origin:"HUMAN_CHATWOOT", delivery_status:"queued"});
          window.pages = [];
          window.fetch = (url, opts) => {
            if (!url.startsWith("/api/chat/NEW_2/messages")) return fallback(url, opts);
            const key = new URL(url, "http://localhost").searchParams.get("after") || "";
            pages.push(key);
            const data = {
              "": {messages:[msg("b")], latest_cursor:"first"},
              first: {messages:[msg("a"),msg("b"),msg("c")], latest_cursor:"second",
                delivery_updates:{b:{delivery_status:"sent", delivery_error:null}},
                has_more:true, next_cursor:"second"},
              second: {messages:[msg("d")], latest_cursor:"third"},
              third: {messages:[msg("e")], latest_cursor:"last"},
            }[key];
            return Promise.resolve(Response.json({ok:true, conversation:{id:"NEW_2"}, delta:!!key, ...data}));
          };
        }""")
        page.evaluate(f"async () => {{ await ({POLL_FN_JS})(); await ({POLL_FN_JS})(); }}")
        assert page.evaluate("pages") == ["", "first", "second"]
        bubbles = page.locator("#pk-live-messages [data-msg-id]")
        assert bubbles.evaluate_all("els => els.map(e => e.dataset.msgId)") == ["a", "b", "c", "d"]
        assert "Đã gửi" in bubbles.nth(1).get_attribute("title")
        page.evaluate("""window.firstBubble = document.querySelector('[data-msg-id="a"]')""")
        page.evaluate(f"async () => await ({POLL_FN_JS})()")
        assert bubbles.count() == 5 and page.evaluate("firstBubble.isConnected")
        # The Web list can pass 300 without dropping the previous page on failure.
        page.evaluate("""() => {
          window.qaLiveHandler = url => {
            const p = new URL(url, "http://localhost").searchParams;
            const start = p.has("cursor") ? 300 : 0;
            if (start && (p.get("cursor") !== "next300" || window.failTail))
              return new Response("offline", {status:503});
            const count = Math.min(321 - start, Number(p.get("limit") || 60));
            return Response.json({ok:true, conversations:Array.from({length:count}, (_,i)=>({id:"row"+(start+i)})),
              has_more:start + count < 321, next_cursor:"next300"});
          };
        }""")
        page.evaluate(f"async () => await ({POLL_FN_JS})()")
        for expected in (120, 180, 240, 300, 321):
            page.locator("#pk-load-more-convs-btn").click(timeout=3000)
            page.wait_for_function("n => document.querySelectorAll('[data-pk-conv-item]').length === n",
                                   arg=expected, timeout=3000)
        page.evaluate("window.failTail=true")
        page.evaluate(f"async () => await ({POLL_FN_JS})()")
        assert page.locator("[data-pk-conv-item]").count() == 321
        assert page.locator("[data-pk-conv-item]").last.get_attribute("data-pk-conv-item") == "row320"
        # A filter change invalidates an in-flight tail even before the replacement resolves.
        page.evaluate("""() => {
          window.qaLiveHandler = url => {
            const params = new URL(url, "http://localhost").searchParams;
            if (params.has("cursor")) return new Promise(resolve => {window.finishOld = resolve;});
            if (params.get("account_id") === "other")
              return new Promise(resolve => {window.finishNew = resolve;});
            return Response.json({ok:true, conversations:[{id:"stale"}], has_more:true, next_cursor:"old"});
          };
        }""")
        page.evaluate(f"() => {{window.oldPage = ({POLL_FN_JS})();}}")
        page.wait_for_function("typeof finishOld === 'function'", timeout=3000)
        page.evaluate(f"""() => {{
          document.querySelector("#pancake-inbox-root").dataset.accountFilter = "other";
          window.newPage = ({POLL_FN_JS})();
        }}""")
        page.evaluate("async () => {finishOld(Response.json({ok:true, conversations:[]})); await oldPage;}")
        assert page.locator("[data-pk-conv-item='stale']").count() == 0
        page.evaluate("""async () => {
          finishNew(Response.json({ok:true, conversations:[{id:"other_row"}]}));
          await newPage;
        }""")
        assert page.locator("[data-pk-conv-item]").count() == 1
        assert page.locator("[data-pk-conv-item='other_row']").count() == 1
        assert not errors, errors
        browser.close()
        print("PASS filtered polling removes absent rows, handles empty/recovery, preserves draft, ignores bad/stale polls")


if __name__ == "__main__":
    main()
