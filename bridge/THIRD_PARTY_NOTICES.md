# Third-Party Notices

This project incorporates and adapts open-source components under their respective licenses.

---

## Javis OS

- **Source:** https://github.com/blogminhquy/javis-os
- **License:** MIT License
- **Copyright:** Copyright (c) 2026 Nguyễn Minh Quý (blogminhquy)
- **Adapted components:**
  - Second Brain Markdown Vault architecture (`memory/`, `sources/`, `wiki/`, `skills/`, `agents/`, `Javis/learn-log/`)
  - Git-versioned brain safety layer (`bridge/app/brain/git_brain.py` — `BrainLock`, text-only allowlist `.gitignore`, selective commits, 1-tap `revert_last_learn`)
  - Wikilink Knowledge Graph builder (`bridge/app/brain/graph_builder.py` — code-block stripping, mtime/size incremental cache, ETag, categories)
  - Skills router & description validator (`bridge/app/brain/skills.py`)
  - Safe Self-Learning Engine, INGEST pipeline, and Curator Wiki LINT (`bridge/app/brain/learner.py` — secret scanner, prompt-injection defanging, provenance anti-self-poisoning, trusted Python promoter)
  - Customer Profile distilled memory (`bridge/app/brain/customer_profiles.py`)
  - 2D Canvas Nebula Force-Graph visualization (`bridge/app/web/static/brain_graph.js`) and vendored `force-graph` (`bridge/app/web/static/vendor/force-graph-1.51.4.min.js`)
  - Fernet encrypted connector secrets (`bridge/app/connectors/secrets_store.py`)
  - Meta Pages, Messenger OAuth/Webhook/Health & Read-Only Meta Ads Graph API engine (`bridge/app/connectors/meta_graph.py`)
  - Zalo Agent MCP (`javis-zalo`) multi-account QR login, safe CLI runner, Windows process tree cleanup & Inbox sync (`bridge/app/connectors/zalo_mcp.py`)
  - Pancake Hội thoại (`pages.fm` Public API v1/v2) connector hub architecture, readonly-by-default permission gate & Inbox/KB bridge (`bridge/app/connectors/pancake_chat.py`)

```text
MIT License

Copyright (c) 2026 Nguyễn Minh Quý (blogminhquy)

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## ctdozlite v0.1.8

https://github.com/ctdoteam1110/ctdozlite/tree/v0.1.8

Desktop theme and workspace adapted for the CitiLap web client.

MIT License

Copyright (c) 2026 ctdoteam1110 / thanhdo1110

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
