# open-webui-extensions

Collection of filters, pipes, tools, and adapters for [Open WebUI](https://docs.openwebui.com/).

## Components

### Pipes

| Component | Version | Purpose |
|---|---|---|
| [Agent Loop Guard](pipes/agent_loop_guard/) | 3.0.0 | Manifold + gateway transport (model discovery, templated headers/auth, proxy, SSE filtering). Request transformations are provided by global request filters. |

### Filters

| Component | Version | Purpose |
|---|---|---|
| [Attached Files Cleanup](filters/attached_files_cleanup/) | 1.0.0 | Request filter: collapses/deduplicates `<attached_files>` per user message (UUID + content hash) and normalizes image tags; cache-safe, fail-open. |
| [DeepSeek Reasoning Replay](filters/deepseek_reasoning/) | 1.0.0 | Request filter: forces `reasoning_content` on tool-call continuations, replays real reasoning text, evidence-based watchdog. |
| [DeepSeek Reasoning Effort Selector](filters/deepseek_reasoning/) | 1.3.2 | Per-model `reasoning_effort` control for DeepSeek models. |
| [Tool Call Guard](filters/tool_call_guard/) | 1.0.0 | Request filter: loop/runaway detection, guard result replacement, notifications/status, `TOOL_BLOCKLIST`, per-user limits, system-prompt budget tokens. |
| [Image to File Storage](filters/image_filter/) | 2.12.3 | Persists pasted images as files and injects `<attached_files>` blocks. |
| [RAG mode selector](filters/rag_mode_selector/) | 1.0.0 | Toggles RAG context injection per request (`rag_default_off` / `rag_enable`). |

### Tools

| Component | Version | Purpose |
|---|---|---|
| [Open WebUI Meta-Tool](tools/owui_meta/) | 0.25.0 | Queries Open WebUI's internal API for the requesting user's own data (chats, files, prompts, tools, models, knowledge); token-authenticated, allowlisted, read-only except user-authorized file deletion. |
| [BOE Legal](tools/boe_legal/) | 1.7.0 | Answers questions about Spanish basic legislation in force from the BOE consolidated legislation; returns the matching articles (not whole laws) with citations, from a local per-article index; resolves unindexed norms by title and reads single articles without the full bundle. |
| [Smart Fetch URL](tools/smart_fetch_url/) | 0.12.2 | Fetches URLs with TLS fingerprinting and content extraction. |
| [YouTube Search](tools/youtube_search/) | 1.4.0 | Searches videos, channels, and playlists via the YouTube API. |

### Adapters

| Component | Purpose |
|---|---|
| [HF Reranker](adapters/hf-reranker/) | Proxy translating Open WebUI rerank requests into Hugging Face Inference API calls. |

## Deployment

Open WebUI loads functions from the database (Admin → Functions), not from
this repository. Copy the component source into the editor and save; restart
the service if `stream()` changed.

## Compatibility

The reasoning handling (now in the
[DeepSeek Reasoning Replay filter](filters/deepseek_reasoning/)) is
validated against this stack:

| Layer | Version | Notes |
|---|---|---|
| Open WebUI | 0.13.5 | Request filters run on every provider call; `get_reasoning_format()` returns `None` for pipe models → history replay needs the monkey patch (`REPLAY_REASONING_TEXT` valve) |
| LiteLLM | current | OpenAI-compatible responses: native `reasoning_content` in stream and history; warns when the field is missing on tool-call continuations |
| DeepSeek | v4 flash/pro | Requires `reasoning_content` replayed on tool-call continuations (HTTP 400 if missing) |

The DeepSeek `reasoning_content` forcing is the provider contract, not a
gateway quirk — LiteLLM emits its own warning ("DeepSeek thinking mode")
when a tool-call continuation replays an assistant without it. A/B probes
live in `probes/litellm/` (placeholder vs real reasoning replay, thinking
`disabled` behavior, and the reasoning-replay verdict).

The [DeepSeek reasoning filters](filters/deepseek_reasoning/) were audited
separately against Open WebUI **0.13.5** and behave identically to 0.11.1 on
the filter path. See
[`filters/deepseek_reasoning/COMPATIBILITY.md`](filters/deepseek_reasoning/COMPATIBILITY.md);
the reproducible probe is in [`probes/owui_filters/`](probes/owui_filters/).

## Development

```bash
OWUI_BACKEND=/work/open-webui/backend python3 -m pytest filters/ pipes/agent_loop_guard/tests/ -q
```

## License

MIT — see [LICENSE](./LICENSE).
