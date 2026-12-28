"""
title: Attached Files Cleanup
id: attached_files_cleanup
author: A. Martin
author_url: https://github.com/amartinr
git_url: https://github.com/amartinr/open-webui-extensions.git
description: Request filter that collapses and deduplicates <attached_files> blocks WITHIN each user message (per turn), keeping historical messages byte-stable for prefix caching. Dedups image tags by UUID and by stored content hash (meta["file_hash"]), normalizes image tags to id + absolute file URL, and leaves non-image tags untouched. Global always-on, fail-open, deterministic; runs on every provider call before the pipe (priority 10).
required_open_webui_version: 0.13.5
version: 1.0.0
licence: MIT
"""

import logging
import re
import time
from typing import Optional

from pydantic import BaseModel, Field

log = logging.getLogger(__name__)

# Per-slot throttle for _rate_limited_warning: {slot key: last emission}.
_RATE_LIMITED_WARN_LAST: dict[str, float] = {}
_RATE_LIMITED_WARN_INTERVAL = 300.0


def _rate_limited_warning(key: str, level: str, msg: str, *args) -> bool:
    """Emit a log line at most once per 5 minutes, PER WARNING SLOT."""
    now = time.monotonic()
    last = _RATE_LIMITED_WARN_LAST.get(key, 0.0)
    if now - last < _RATE_LIMITED_WARN_INTERVAL:
        return False
    _RATE_LIMITED_WARN_LAST[key] = now
    if level == "critical":
        log.critical(msg, *args)
    elif level == "warning":
        log.warning(msg, *args)
    else:
        log.info(msg, *args)
    return True


# --------------------------------------------------------------------------
# Attached-files cleanup (cache-safe)
# --------------------------------------------------------------------------
#
# Open WebUI injects <attached_files> blocks in two places:
#   - the image_filter inlet prepends ONE block to the LAST user message
#     with the CURRENT turn's images only (since filter v2.12.0; before
#     that it was the union of all conversation images, re-announced
#     every turn);
#   - the core's add_file_context() prepends one block per stored user
#     message that has files (that message's own files, relative URLs).
#
# So the payload can carry several per-message core blocks plus the
# filter's current-turn block, with the same file tagged in more than
# one place. This cleanup collapses duplicate tags WITHIN each user
# message — a simple UUID match (the same upload is tagged by both the
# core and the filter in the current turn; the file UUID is unique) plus
# a content-hash match (two *different* UUIDs with identical bytes
# collapse too) — and re-emits image tags in our canonical format (id +
# absolute URL). Multiple blocks in one message collapse into one.
#
# The dedup scope is PER USER MESSAGE (one message = one turn), never
# across messages: a file deliberately re-uploaded in a later turn gets
# a NEW block in that turn and stays visible to the agent — it is NOT
# deduplicated away. Historical per-message blocks stay byte-stable
# between turns (the cleanup is a deterministic pure function of each
# message + the stored history), so the cached prefix extends through
# the whole history and nothing is re-presented from history.
#
# Fail-open by design: the request hook wraps the call in try/except and
# returns the payload unchanged on error.

_BLOCK_RE = re.compile(r"<attached_files>(.*?)</attached_files>", re.DOTALL)
_FILE_TAG_RE = re.compile(r"<file\b([^>]*?)/?>")
_ATTR_RE = re.compile(r'([\w:.-]+)="([^"]*)"')
_FILES_URL_RE = re.compile(r"/api/v1/files/([^/]+)/content")
_PLACEHOLDER = "(base64 stripped)"


def _parse_file_tags(text: str) -> list[dict]:
    """Parse all `<file .../>` tags inside `<attached_files>` blocks in `text`.

    Returns a list of tag dicts: `{"raw": str, "attrs": [(name, value), ...]}`
    with attribute order preserved. Blocks that contain no `<file>` tag are
    ignored (defensive: user text that literally contains `<attached_files>`
    is left untouched).
    """
    tags = []
    for block in _BLOCK_RE.finditer(text or ""):
        for raw in _FILE_TAG_RE.findall(block.group(1)):
            attrs = [(m.group(1), m.group(2)) for m in _ATTR_RE.finditer(raw)]
            if not attrs:
                continue
            tags.append({"raw": f"<file{raw}>", "attrs": attrs})
    return tags


def _count_blocks_with_file_tags(text: str) -> int:
    """Number of `<attached_files>` blocks in `text` that contain a `<file>` tag.

    Blocks without any `<file>` tag are ignored by the parser (defensive),
    so they are not counted as collapsible blocks.
    """
    count = 0
    for block in _BLOCK_RE.finditer(text or ""):
        if _FILE_TAG_RE.search(block.group(1)):
            count += 1
    return count


def _is_image_attrs(attrs) -> bool:
    """True when the tag describes an image (by `type` or `content_type`).

    Accepts either the raw attrs list `[(name, value), ...]` or a dict.
    """
    if isinstance(attrs, list):
        attrs = dict(attrs)
    if attrs.get("type") == "image":
        return True
    return (attrs.get("content_type") or "").lower().startswith("image/")


def _extract_uuid(tag: dict) -> str:
    """Extract the file UUID from a parsed `<file>` tag.

    The UUID can appear as the `id` attribute, as a bare-UUID `url` (this
    deployment's raw upload form: `<file type="file" url="{uuid}" .../>`),
    or inside a `/api/v1/files/{uuid}/content` URL (relative or absolute).
    Returns "" when the tag carries no UUID (external URLs, `data:` URIs,
    placeholder tags).
    """
    attrs = dict(tag["attrs"])
    url = attrs.get("url", "") or ""
    if url and url != _PLACEHOLDER:
        m = _FILES_URL_RE.search(url)
        if m:
            return m.group(1)
        if "/" not in url and ":" not in url:
            return url  # bare UUID (raw upload form)
    file_id = attrs.get("id", "") or ""
    if file_id and file_id != _PLACEHOLDER:
        return file_id
    return ""


def _canonical_type(attrs: dict) -> str:
    """Normalize the tag's `type` attribute: images are always `image`."""
    ct = (attrs.get("content_type") or "").lower()
    if attrs.get("type") == "image" or ct.startswith("image/"):
        return "image"
    return attrs.get("type") or "file"


def _file_dedup_key(tag: dict) -> str:
    """Canonical key for a parsed `<file>` tag.

    Only IMAGE tags take part in the cleanup; non-image tags return "" so
    they are always kept and never participate in dedup. The file UUID is
    unique, so dedup is a simple UUID match: the same image collapses
    across the filter's absolute form, the core's relative form, and this
    deployment's bare-UUID raw form. External image URLs (no UUID) key by
    the full URL. Placeholder tags (`(base64 stripped)`) return "" — they
    are never deduplicated either.
    """
    attrs = dict(tag["attrs"])
    if not _is_image_attrs(attrs):
        return ""  # non-image tags: never deduplicated, never seen-marked
    uuid = _extract_uuid(tag)
    if uuid:
        return f"id:{uuid}"
    url = attrs.get("url", "") or ""
    if url and url != _PLACEHOLDER:
        return f"url:{url}"
    return ""


def _normalize_tag(tag: dict, base_url: str) -> str:
    """Re-emit a tag in the canonical pipe format.

    Only IMAGE tags are re-emitted in our canonical format — `type="image"`,
    `id="{uuid}"`, and an absolute `/api/v1/files/{uuid}/content` URL
    (relative when no base URL is available) — plus `content_type` and
    `name` when present. The same image therefore renders identically
    regardless of which source produced it, keeping the builtin `view_file`
    tool (uses `id`) and external URL loaders (ComfyUI) working.

    Non-image tags (PDFs, documents, external URLs, `data:` URIs,
    placeholders) are re-emitted **unchanged**, with relative URLs prefixed
    when a base URL exists (attribute order preserved, deterministic).
    """
    attrs = tag["attrs"]
    if _is_image_attrs(attrs):
        uuid = _extract_uuid(tag)
        if uuid:
            attrs_dict = dict(attrs)
            parts = [f'type="{_canonical_type(attrs_dict)}"', f'id="{uuid}"']
            rel = f"/api/v1/files/{uuid}/content"
            parts.append(f'url="{base_url + rel if base_url else rel}"')
            for name in ("content_type", "name"):
                value = attrs_dict.get(name)
                if value:
                    parts.append(f'{name}="{value}"')
            return "<file " + " ".join(parts) + "/>"

    out = []
    for name, value in attrs:
        if name == "url" and value.startswith("/") and base_url:
            value = f"{base_url}{value}"
        out.append(f'{name}="{value}"')
    return "<file " + " ".join(out) + "/>"


def _build_block(tags: list[dict], base_url: str) -> str:
    """Build a single `<attached_files>` block (core's exact format).

    Image tags are re-emitted in our canonical format; non-image tags are
    re-emitted unchanged (preserving their original relative URL)."""
    if not tags:
        return ""
    lines = [_normalize_tag(t, base_url) for t in tags]
    return "<attached_files>\n" + "\n".join(lines) + "\n</attached_files>\n\n"


def _dedupe_tags(
    tags: list[dict], seen: set[str], hash_lookup: dict[str, str] | None = None
) -> list[dict]:
    """Keep tags whose canonical key has not been seen before.

    The `seen` set is scoped by the caller to ONE user message (per-turn
    dedup): it collapses the filter's current-turn block with the core's
    block of the same message, and never removes a deliberate re-upload
    from a later turn.

    Placeholder tags (key "") are always kept and never added to `seen`.
    Each dropped duplicate is logged at info level for debuggability.

    `hash_lookup` maps a file UUID to its stored sha256
    (`meta["file_hash"]`) — a content-level dedup backstop.
    """
    kept = []
    for tag in tags:
        key = _file_dedup_key(tag)
        if key:
            if key in seen:
                log.info(
                    "attached_files: dropping duplicate tag %s "
                    "(already tagged earlier in this request)",
                    key,
                )
                continue
            seen.add(key)
            if key.startswith("id:") and hash_lookup:
                digest = hash_lookup.get(key[3:])
                if digest:
                    hkey = f"hash:{digest}"
                    if hkey in seen:
                        log.info(
                            "attached_files: dropping tag %s — same content as "
                            "an earlier tag (sha256=%s...)",
                            key,
                            digest[:12],
                        )
                        continue
                    seen.add(hkey)
        kept.append(tag)
    return kept


def _collect_image_uuids(messages: list) -> list[str]:
    """Collect the file UUIDs of every image tag in every `<attached_files>`
    block (deduplicated), so the filter can resolve their content hashes
    before the cleanup runs. Non-image tags are skipped — they never take
    part in the cleanup."""
    uuids: list[str] = []
    seen: set[str] = set()
    for message in messages:
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        content = message.get("content")
        parts = (
            [{"type": "text", "text": content}]
            if isinstance(content, str)
            else (
                [p for p in content if isinstance(p, dict) and p.get("type") == "text"]
                if isinstance(content, list)
                else []
            )
        )
        for part in parts:
            for tag in _parse_file_tags(part.get("text", "")):
                if not _is_image_attrs(tag["attrs"]):
                    continue
                uuid = _extract_uuid(tag)
                if uuid and uuid not in seen:
                    seen.add(uuid)
                    uuids.append(uuid)
    return uuids


async def _resolve_content_hashes(uuids: list[str]) -> dict[str, str]:
    """Resolve file UUIDs to their stored sha256 (`meta["file_hash"]`).

    Best-effort and fail-open: any lookup error skips that UUID (the
    cleanup then falls back to UUID-only dedup). Only image UUIDs reach
    this point, and each UUID resolves once per request."""
    resolved: dict[str, str] = {}
    for uuid in uuids:
        try:
            from open_webui.models.files import Files

            fobj = await Files.get_file_by_id(uuid)
            digest = (getattr(fobj, "meta", None) or {}).get("file_hash")
            if digest:
                resolved[uuid] = digest
        except Exception:
            continue
    return resolved


async def _get_public_base_url(request) -> str:
    """Return the public base URL of this Open WebUI instance.

    Prefers the admin-configured "WebUI URL" setting (webui.url),
    falling back to the request's base URL when unset. Mirrors
    image_filter so normalized file URLs stay consistent. Returns ""
    when neither is available (relative URLs are then left as-is).
    """
    try:
        from open_webui.models.config import Config

        webui_url = await Config.get("webui.url")
        if webui_url:
            return str(webui_url).rstrip("/")
    except Exception as exc:
        log.warning("Failed to read webui.url config: %s", exc)

    base = getattr(request, "base_url", None) if request is not None else None
    return str(base).rstrip("/") if base else ""


def _cleanup_attached_files(
    messages: list, base_url: str = "", hash_lookup: dict[str, str] | None = None
) -> dict:
    """Collapse and deduplicate `<attached_files>` blocks WITHIN each user message.

    Pure function of the payload (deterministic → cache-safe). Dedup is
    scoped PER USER MESSAGE (one message = one turn): the same upload
    tagged by both the core's `add_file_context()` and the image_filter in
    the current turn collapses to one tag, and two different UUIDs with
    identical content (`hash_lookup`) collapse too. Files are NEVER
    deduplicated across messages — a deliberate re-upload in a later turn
    keeps its own block in that turn and stays visible to the agent.
    Multiple blocks in one message collapse into one; relative URLs are
    normalized to absolute when `base_url` is available. Mutates `messages`
    in place. Fail-open by design: callers wrap in try/except and forward
    unchanged.

    Returns a stats dict (for logging):
    `{"user_messages", "blocks_found", "blocks_kept", "tags_kept",
    "tags_dropped", "image_tags_kept"}`.
    """
    stats = {
        "user_messages": 0,
        "blocks_found": 0,
        "blocks_kept": 0,
        "tags_kept": 0,
        "tags_dropped": 0,
        "image_tags_kept": 0,
    }

    for message in messages:
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        stats["user_messages"] += 1

        # Dedup scope: THIS message only. One user message = one turn; a
        # file re-uploaded in a later turn must stay visible in its own
        # block. The image_filter only announces the current turn, so the
        # core's per-message blocks are the only historical source and are
        # already stable — a fresh `seen` per message keeps that stability.
        seen: set[str] = set()

        content = message.get("content")
        if isinstance(content, str):
            blocks_found = _count_blocks_with_file_tags(content)
            tags = _parse_file_tags(content)
            if not tags:
                continue
            kept = _dedupe_tags(tags, seen, hash_lookup)
            dropped = len(tags) - len(kept)
            stats["blocks_found"] += blocks_found
            stats["tags_kept"] += len(kept)
            stats["tags_dropped"] += dropped
            stats["image_tags_kept"] += sum(
                1 for t in kept if _is_image_attrs(t["attrs"])
            )

            cleaned = re.sub(r"^\n+", "", _BLOCK_RE.sub("", content))
            block = _build_block(kept, base_url)
            if block:
                message["content"] = block + cleaned
            elif cleaned:
                message["content"] = cleaned
            else:
                message["content"] = [{"type": "text", "text": ""}]
            blocks_kept = 1 if block else 0
            stats["blocks_kept"] += blocks_kept
            log.info(
                "attached_files: user message %d/%d — found %d block(s), "
                "%d tag(s); kept %d (%d dropped as duplicates); "
                "collapsed to %d block(s)",
                stats["user_messages"],
                len(messages),
                blocks_found,
                len(tags),
                len(kept),
                dropped,
                blocks_kept,
            )

        elif isinstance(content, list):
            tags = []
            for part in content:
                if isinstance(part, dict) and part.get("type") == "text":
                    tags.extend(_parse_file_tags(part.get("text", "")))
            if not tags:
                continue
            blocks_found = sum(
                _count_blocks_with_file_tags(part.get("text", ""))
                for part in content
                if isinstance(part, dict) and part.get("type") == "text"
            )
            kept = _dedupe_tags(tags, seen, hash_lookup)
            dropped = len(tags) - len(kept)
            stats["blocks_found"] += blocks_found
            stats["tags_kept"] += len(kept)
            stats["tags_dropped"] += dropped
            stats["image_tags_kept"] += sum(
                1 for t in kept if _is_image_attrs(t["attrs"])
            )

            new_content = []
            for part in content:
                if isinstance(part, dict) and part.get("type") == "text":
                    cleaned = re.sub(
                        r"^\n+", "", _BLOCK_RE.sub("", part.get("text", ""))
                    )
                    if cleaned:
                        new_content.append({**part, "text": cleaned})
                else:
                    new_content.append(part)

            block = _build_block(kept, base_url)
            if block:
                new_content.insert(0, {"type": "text", "text": block})
            message["content"] = (
                new_content if new_content else [{"type": "text", "text": ""}]
            )
            blocks_kept = 1 if block else 0
            stats["blocks_kept"] += blocks_kept
            log.info(
                "attached_files: user message %d/%d — found %d block(s), "
                "%d tag(s); kept %d (%d dropped as duplicates); "
                "collapsed to %d block(s)",
                stats["user_messages"],
                len(messages),
                blocks_found,
                len(tags),
                len(kept),
                dropped,
                blocks_kept,
            )

    log.info(
        "attached_files: cleanup done — %d user message(s) scanned, "
        "blocks %d → %d, image tag(s) kept %d, duplicate(s) dropped %d "
        "(base_url=%s)",
        stats["user_messages"],
        stats["blocks_found"],
        stats["blocks_kept"],
        stats["image_tags_kept"],
        stats["tags_dropped"],
        base_url or "none",
    )
    return stats


class Filter:
    class Valves(BaseModel):
        priority: int = Field(
            default=10,
            description=(
                "Request-hook execution order (lower runs first). Default 10 "
                "runs before reasoning replay (20) and tool call guard (30)."
            ),
        )
        model_pattern: str = Field(
            default="agent_loop_guard",
            description=(
                "Secondary case-insensitive substring matched against the "
                "resolved pipe model id. The filter only runs for pipe models "
                "whose resolved id contains this pattern. Empty matches every "
                "pipe model. Default: 'agent_loop_guard'."
            ),
        )
        ATTACHED_FILES_CLEANUP: bool = Field(
            default=True,
            description=(
                "Collapse and deduplicate <attached_files> blocks WITHIN each "
                "user message (per-turn): the core's add_file_context() block "
                "and the image_filter's current-turn block for the same upload "
                "collapse to one tag. Re-uploads in later turns keep their own "
                "block (never deduplicated away), and historical messages stay "
                "byte-stable between turns, so the prefix cache is preserved. "
                "Set to False to forward payloads unchanged."
            ),
        )

    def __init__(self):
        self.valves = self.Valves()

    async def request(
        self,
        body: dict,
        __request__=None,
        __model__: Optional[dict] = None,
    ) -> dict:
        model = __model__ if isinstance(__model__, dict) else {}
        if not model.get("pipe"):
            return body
        info = model.get("info")
        resolved_model_id = (
            (info.get("base_model_id") if isinstance(info, dict) else None)
            or body.get("model", "")
            or ""
        )
        pattern = (getattr(self.valves, "model_pattern", "") or "").strip().lower()
        if pattern and pattern not in str(resolved_model_id).lower():
            return body
        if not getattr(self.valves, "ATTACHED_FILES_CLEANUP", True):
            return body

        try:
            messages = body.get("messages")
            if not isinstance(messages, list):
                return body
            base_url = (
                await _get_public_base_url(__request__)
                if __request__ is not None
                else ""
            )
            # Content-hash backstop: two different UUIDs with identical bytes
            # collapse even when the image_filter's this-turn reuse failed.
            # Fail-open: any resolution error degrades to UUID-only dedup.
            hash_lookup = await _resolve_content_hashes(
                _collect_image_uuids(messages)
            )
            _cleanup_attached_files(messages, base_url, hash_lookup=hash_lookup)
        except Exception as exc:
            _rate_limited_warning(
                "attached_files_cleanup_fail_open",
                "warning",
                "attached_files_cleanup: cleanup failed (fail-open): %s",
                exc,
            )
        return body
