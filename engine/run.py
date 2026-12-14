"""Donkey Wisdom story engine.

1. Pull recent headlines from the RSS feeds in feeds.txt.
2. Triage: Claude picks the most promising candidates.
3. For each candidate: download the article, Claude writes a draft
   (summary + humorous headline), then an adversarial fact-checker
   (with web search) must pass it. One revision round is allowed.
4. Passing stories are appended to data/stories.json.

Usage:  python engine/run.py [--dry-run] [--max N]
By default it runs the local Claude Code CLI (your Claude subscription).
Set DW_BACKEND=api to use ANTHROPIC_API_KEY instead.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import feedparser
import requests
import trafilatura

sys.path.insert(0, str(Path(__file__).parent))
import prompts  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
FEEDS_FILE = ROOT / "engine" / "feeds.txt"
STORIES_FILE = ROOT / "data" / "stories.json"
SEEN_FILE = ROOT / "data" / "seen.json"

MODEL = os.environ.get("DW_MODEL", "claude-opus-5-5")
MAX_AGE_HOURS = int(os.environ.get("DW_MAX_AGE_HOURS", "48"))
MAX_CANDIDATES = int(os.environ.get("DW_MAX_CANDIDATES", "6"))
MAX_PUBLISH = int(os.environ.get("DW_MAX_PUBLISH", "3"))
MIN_OUTRAGE = int(os.environ.get("DW_MIN_OUTRAGE", "6"))

UA = "Mozilla/5.0 (compatible; DonkeyWisdomBot/1.0; +https://donkeywisdom.com)"


def log(*a):
    print(*a, flush=True)


# ---------------------------------------------------------------- storage

def load_json(path: Path, default):
    if path.exists():
        return json.loads(path.read_text())
    return default


def save_json(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def url_key(url: str) -> str:
    url = url.split("?")[0].split("#")[0].rstrip("/").lower()
    return hashlib.sha1(url.encode()).hexdigest()[:16]


def slugify(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return s[:70].rstrip("-") or "story"


# ---------------------------------------------------------------- feeds

def read_feed_urls() -> list[str]:
    return [l.strip() for l in FEEDS_FILE.read_text().splitlines()
            if l.strip() and not l.startswith("#")]


def fetch_feed(url: str) -> list[dict]:
    try:
        r = requests.get(url, headers={"User-Agent": UA}, timeout=20)
        r.raise_for_status()
    except requests.RequestException as e:
        log(f"  feed failed: {url} ({e.__class__.__name__})")
        return []
    parsed = feedparser.parse(r.content)
    source = parsed.feed.get("title", url)
    cutoff = datetime.now(timezone.utc) - timedelta(hours=MAX_AGE_HOURS)
    items = []
    for e in parsed.entries:
        link = e.get("link")
        title = (e.get("title") or "").strip()
        if not link or not title:
            continue
        t = e.get("published_parsed") or e.get("updated_parsed")
        published = datetime(*t[:6], tzinfo=timezone.utc) if t else None
        if published and published < cutoff:
            continue
        summary = re.sub(r"<[^>]+>", " ", e.get("summary", ""))
        summary = re.sub(r"\s+", " ", summary).strip()[:300]
        items.append({
            "title": title, "link": link, "source": source,
            "published": published.isoformat() if published else None,
            "blurb": summary,
        })
    return items


def gather_headlines(seen: dict) -> list[dict]:
    urls = read_feed_urls()
    with ThreadPoolExecutor(12) as ex:
        results = list(ex.map(fetch_feed, urls))
    items, keys = [], set()
    for batch in results:
        for it in batch:
            k = url_key(it["link"])
            if k in seen or k in keys:
                continue
            keys.add(k)
            items.append(it)
    return items


# ---------------------------------------------------------------- Claude helpers
#
# Two backends:
#   claude-code (default): runs the local `claude` CLI (Claude Code) in print
#       mode, so it uses whatever Claude Code is logged in with on this
#       machine, e.g. your Claude subscription.
#   api: calls the Anthropic API directly (needs ANTHROPIC_API_KEY); use this
#       when running in GitHub Actions.

BACKEND = os.environ.get("DW_BACKEND", "claude-code")
CLAUDE_BIN = os.environ.get("DW_CLAUDE_BIN", shutil.which("claude") or "claude")
_client = None


def ask(*, system: str, user: str, schema: dict, effort: str, web_search: bool = False) -> dict:
    """Send one prompt to Claude and return the JSON object matching `schema`."""
    if BACKEND == "api":
        return _ask_api(system, user, schema, effort, web_search)
    return _ask_claude_code(system, user, schema, effort, web_search)


def _ask_claude_code(system, user, schema, effort, web_search) -> dict:
    tools = "WebSearch" if web_search else ""
    cmd = [CLAUDE_BIN, "-p",
           "--model", MODEL,
           "--effort", effort,
           "--system-prompt", system,
           "--json-schema", json.dumps(schema),
           "--output-format", "json",
           "--tools", tools,
           "--strict-mcp-config",
           "--no-session-persistence"]
    if web_search:
        cmd += ["--allowedTools", "WebSearch"]
    # Run from an empty temp dir so no project files / CLAUDE.md leak in.
    with tempfile.TemporaryDirectory() as tmp:
        proc = subprocess.run(cmd, input=user, capture_output=True, text=True,
                              cwd=tmp, timeout=900)
    try:
        out = json.loads(proc.stdout)
    except json.JSONDecodeError:
        raise RuntimeError(f"claude CLI failed: {(proc.stderr or proc.stdout)[-500:]}")
    if out.get("is_error") or out.get("subtype") != "success":
        raise RuntimeError(f"claude CLI error: {out.get('result') or out.get('subtype')}")
    data = out.get("structured_output")
    if not isinstance(data, dict):
        raise RuntimeError("claude CLI returned no structured output")
    return data


def _ask_api(system, user, schema, effort, web_search) -> dict:
    global _client
    import anthropic
    _client = _client or anthropic.Anthropic()
    kwargs = dict(model=MODEL, max_tokens=16000, system=system,
                  messages=[{"role": "user", "content": user}],
                  output_config={"effort": effort})
    if web_search:
        kwargs["tools"] = [{"type": "web_search_20260318", "name": "web_search", "max_uses": 4}]
        kwargs["messages"][0]["content"] += (
            "\n\nWhen finished, end your reply with a single JSON object in a ```json "
            "code block matching this schema:\n" + json.dumps(schema))
    else:
        kwargs["output_config"]["format"] = {"type": "json_schema", "schema": schema}
    if MODEL in ("claude-opus-5-5", "claude-fable-5-2", "claude-sonnet-5-5"):
        # Server-side refusal fallback: if the model declines, the API reruns
        # the request on a fallback model inside the same call.
        kwargs["betas"] = ["server-side-fallback-2026-07-01"]
        kwargs["fallbacks"] = "default"
        create = _client.beta.messages.create
    else:
        create = _client.messages.create
    try:
        resp = create(**kwargs)
        resumes = 0
        while resp.stop_reason == "pause_turn" and resumes < 5:
            resumes += 1
            kwargs["messages"] = kwargs["messages"] + [{"role": "assistant", "content": resp.content}]
            resp = create(**kwargs)
    except anthropic.APIError as e:
        raise RuntimeError(f"API error: {e.__class__.__name__}: {e}")
    if resp.stop_reason in ("refusal", "max_tokens", "pause_turn"):
        raise RuntimeError(f"API stop_reason={resp.stop_reason}")
    text = "".join(b.text for b in resp.content if b.type == "text")
    if web_search:
        m = re.findall(r"```json\s*(\{.*?\})\s*```", text, re.S)
        text = m[-1] if m else text[text.rfind("{"):]
    return json.loads(text)


# ---------------------------------------------------------------- pipeline steps

def triage(items: list[dict], published: list[dict]) -> list[dict]:
    lines = [f"[{i}] {it['title']} — {it['source']}" + (f" | {it['blurb'][:160]}" if it["blurb"] else "")
             for i, it in enumerate(items)]
    recent = "\n".join(f"- {s['headline']} ({s['dek']})" for s in published[:60]) or "(none yet)"
    msg = (f"Already published (do not repeat these events):\n{recent}\n\n"
           f"Recent headlines:\n" + "\n".join(lines) +
           f"\n\nReturn up to {MAX_CANDIDATES} picks, best first.")
    picks = ask(system=prompts.TRIAGE_SYSTEM, user=msg, effort="low",
                schema=prompts.TRIAGE_SCHEMA)["picks"]
    out = []
    for p in sorted(picks, key=lambda p: -p["score"]):
        if 0 <= p["index"] < len(items):
            out.append(items[p["index"]] | {"triage_why": p["why"]})
    return out[:MAX_CANDIDATES]


def fetch_article(url: str, quiet: bool = False) -> tuple[str, str] | None:
    try:
        r = requests.get(url, headers={"User-Agent": UA}, timeout=25)
        r.raise_for_status()
    except requests.RequestException as e:
        if not quiet:
            log(f"    article fetch failed ({e.__class__.__name__})")
        return None
    text = trafilatura.extract(r.text, include_comments=False, include_tables=False) or ""
    if len(text) < 600:
        if not quiet:
            log("    article text too short / paywalled")
        return None
    return text[:20000], r.url


def add_sources(sources: list[dict], found: list[dict], limit: int) -> int:
    """Download candidate source URLs and append readable ones. Returns count added."""
    have = {url_key(s["url"]) for s in sources}
    todo = [f for f in found if f.get("url", "").startswith("http") and url_key(f["url"]) not in have]
    with ThreadPoolExecutor(4) as ex:
        results = list(ex.map(lambda f: fetch_article(f["url"], quiet=True), todo[:limit + 2]))
    added = 0
    for f, got in zip(todo, results):
        if not got or added >= limit or url_key(got[1]) in have:
            continue
        have.add(url_key(got[1]))
        sources.append({"id": f"S{len(sources) + 1}", "outlet": f["outlet"], "title": f["title"],
                        "url": got[1], "text": got[0]})
        added += 1
    return added


def research(cand: dict, lead_text: str) -> list[dict]:
    """Optionally find other reports on the same event. Failure is fine."""
    msg = (f"Lead article: {cand['title']} ({cand['source']})\nURL: {cand['link']}\n"
           f"Today's date: {datetime.now(timezone.utc):%Y-%m-%d}\n\n"
           f"Excerpt:\n{lead_text[:3000]}")
    try:
        return ask(system=prompts.RESEARCH_SYSTEM, user=msg, effort="low",
                   schema=prompts.RESEARCH_SCHEMA, web_search=True)["sources"]
    except (RuntimeError, ValueError, KeyError) as e:
        log(f"    research skipped ({e})")
        return []


def render_sources(sources: list[dict]) -> str:
    return "\n\n".join(
        f'<source id="{s["id"]}" outlet="{s["outlet"]}" url="{s["url"]}">\n'
        f'Title: {s["title"]}\n\n{s["text"]}\n</source>' for s in sources)


def write_draft(sources: list[dict], revise_issues: list[str] | None = None,
                previous: dict | None = None) -> dict:
    msg = render_sources(sources)
    if revise_issues:
        msg += (f"\n\nYour previous draft:\n<draft>\n{json.dumps(previous, indent=2, ensure_ascii=False)}\n</draft>\n\n"
                + prompts.REVISE_INSTRUCTIONS.format(issues="\n".join(f"- {i}" for i in revise_issues)))
    return ask(system=prompts.WRITER_SYSTEM, user=msg, effort="medium", schema=prompts.WRITER_SCHEMA)


def fact_check(sources: list[dict], draft: dict) -> dict:
    payload = {k: draft[k] for k in ("official_name", "official_title", "party_evidence",
                                     "state", "headline", "dek", "summary", "key_claims")}
    msg = (f"Today's date: {datetime.now(timezone.utc):%Y-%m-%d}\n\n"
           f"{render_sources(sources)}\n\n"
           f"<draft>\n{json.dumps(payload, indent=2, ensure_ascii=False)}\n</draft>")
    try:
        result = ask(system=prompts.CHECKER_SYSTEM, user=msg, effort="high",
                     schema=prompts.CHECKER_SCHEMA, web_search=True)
        assert result.get("verdict") in ("pass", "fail")
    except (RuntimeError, AssertionError, ValueError) as e:
        # Fail closed: if we can't get a clear verdict, don't publish.
        return {"verdict": "fail", "issues": [f"fact-checker error: {e}"], "extra_sources": []}
    return result


MAX_REVISIONS = int(os.environ.get("DW_MAX_REVISIONS", "2"))
MAX_SOURCES = int(os.environ.get("DW_MAX_SOURCES", "5"))


def process(cand: dict) -> dict | None:
    log(f"\n→ {cand['title']}  [{cand['source']}]")
    got = fetch_article(cand["link"])
    if not got:
        return None
    sources = [{"id": "S1", "outlet": cand["source"], "title": cand["title"],
                "url": got[1], "text": got[0]}]

    n = add_sources(sources, research(cand, got[0]), MAX_SOURCES - 1)
    log(f"    sources: lead + {n} more")

    draft = write_draft(sources)
    if not draft["qualifies"]:
        log(f"    writer rejected: {draft['reject_reason']}")
        return None
    if draft["outrage_score"] < MIN_OUTRAGE:
        log(f"    outrage {draft['outrage_score']} below threshold")
        return None

    for attempt in range(1, MAX_REVISIONS + 2):
        verdict = fact_check(sources, draft)
        if verdict["verdict"] == "pass":
            log(f"    ✓ fact-check passed: {draft['headline']}")
            break
        log(f"    ✗ fact-check failed (attempt {attempt}): {verdict['issues']}")
        if attempt > MAX_REVISIONS:
            return None
        n = add_sources(sources, verdict.get("extra_sources", []), max(0, MAX_SOURCES + 2 - len(sources)))
        if n:
            log(f"    added {n} source(s) from the fact-checker")
        draft = write_draft(sources, verdict["issues"], draft)
        if not draft["qualifies"]:
            log(f"    writer withdrew after revision: {draft['reject_reason']}")
            return None

    used = set(draft.get("sources_used") or []) | {"S1"}
    cited = [{"outlet": s["outlet"], "title": s["title"], "url": s["url"]}
             for s in sources if s["id"] in used]
    now = datetime.now(timezone.utc)
    return {
        "id": url_key(cand["link"]),
        "slug": f"{now:%Y-%m-%d}-{slugify(draft['headline'])}",
        "headline": draft["headline"],
        "dek": draft["dek"],
        "summary": draft["summary"],
        "official_name": draft["official_name"],
        "official_title": draft["official_title"],
        "state": draft["state"].upper()[:2] if draft["state"] else "US",
        "tags": draft["tags"][:4],
        "outrage_score": max(1, min(10, draft["outrage_score"])),
        "source_name": cand["source"],
        "source_title": cand["title"],
        "source_url": sources[0]["url"],
        "source_published": cand["published"],
        "sources": cited,
        "published_at": now.isoformat(timespec="seconds"),
        "fact_check": "passed" if attempt == 1 else "passed after revision",
    }


# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="don't write data files")
    ap.add_argument("--max", type=int, default=MAX_PUBLISH, help="max stories to publish")
    args = ap.parse_args()

    stories = load_json(STORIES_FILE, [])
    seen = load_json(SEEN_FILE, {})

    items = gather_headlines(seen)
    log(f"Gathered {len(items)} new headlines from {len(read_feed_urls())} feeds")
    if not items:
        return

    cands = triage(items, stories)
    log(f"Triage picked {len(cands)} candidates")

    published = 0
    for cand in cands:
        seen[url_key(cand["link"])] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        try:
            story = process(cand)
        except RuntimeError as e:
            log(f"    skipped: {e}")
            continue
        if story:
            stories.insert(0, story)
            published += 1
            if published >= args.max:
                break

    # Forget seen URLs after 14 days so the file stays small.
    cutoff = (datetime.now(timezone.utc) - timedelta(days=14)).isoformat()
    seen = {k: v for k, v in seen.items() if v >= cutoff}

    log(f"\nPublished {published} new stories ({len(stories)} total)")
    if not args.dry_run:
        save_json(STORIES_FILE, stories)
        save_json(SEEN_FILE, seen)


if __name__ == "__main__":
    main()
