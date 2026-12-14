"""Donkey Wisdom story engine.

1. Pull recent headlines from the RSS feeds in feeds.txt.
2. Triage: Claude picks the most promising candidates.
3. For each candidate: download the article, Claude writes a draft
   (summary + humorous headline), then an adversarial fact-checker
   (with web search) must pass it. One revision round is allowed.
4. Passing stories are appended to data/stories.json.

Usage:  python engine/run.py [--dry-run] [--max N]
Needs ANTHROPIC_API_KEY (or an `ant auth login` profile) in the environment.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import anthropic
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
# Server-side refusal fallback: if the model declines, the API reruns the
# request on a fallback model inside the same call.
FALLBACK_BETA = "server-side-fallback-2026-07-01"

client = anthropic.Anthropic()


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

def call_claude(*, system, messages, effort, schema=None, tools=None, max_tokens=16000):
    kwargs = dict(
        model=MODEL,
        max_tokens=max_tokens,
        system=system,
        messages=messages,
        output_config={"effort": effort},
    )
    if schema:
        kwargs["output_config"]["format"] = {"type": "json_schema", "schema": schema}
    if tools:
        kwargs["tools"] = tools
    if MODEL in ("claude-opus-5-5", "claude-fable-5-2", "claude-sonnet-5-5"):
        kwargs["betas"] = [FALLBACK_BETA]
        kwargs["fallbacks"] = "default"
        resp = client.beta.messages.create(**kwargs)
    else:
        resp = client.messages.create(**kwargs)

    # Resume server-tool turns that paused (web search loop limit).
    resumes = 0
    while resp.stop_reason == "pause_turn" and resumes < 5:
        resumes += 1
        kwargs["messages"] = kwargs["messages"] + [{"role": "assistant", "content": resp.content}]
        resp = (client.beta.messages.create(**kwargs) if "betas" in kwargs
                else client.messages.create(**kwargs))

    if resp.stop_reason == "refusal":
        raise RuntimeError("model declined the request")
    if resp.stop_reason == "max_tokens":
        raise RuntimeError("response hit max_tokens")
    if resp.stop_reason == "pause_turn":
        raise RuntimeError("turn still paused after 5 resumes")
    return resp


def text_of(resp) -> str:
    return "".join(b.text for b in resp.content if b.type == "text")


def parse_json_reply(text: str) -> dict:
    m = re.findall(r"```json\s*(\{.*?\})\s*```", text, re.S)
    raw = m[-1] if m else text[text.rfind("{"):]
    return json.loads(raw)


# ---------------------------------------------------------------- pipeline steps

def triage(items: list[dict], published: list[dict]) -> list[dict]:
    lines = [f"[{i}] {it['title']} — {it['source']}" + (f" | {it['blurb'][:160]}" if it["blurb"] else "")
             for i, it in enumerate(items)]
    recent = "\n".join(f"- {s['headline']} ({s['dek']})" for s in published[:60]) or "(none yet)"
    msg = (f"Already published (do not repeat these events):\n{recent}\n\n"
           f"Recent headlines:\n" + "\n".join(lines) +
           f"\n\nReturn up to {MAX_CANDIDATES} picks, best first.")
    resp = call_claude(system=prompts.TRIAGE_SYSTEM, effort="low", schema=prompts.TRIAGE_SCHEMA,
                       messages=[{"role": "user", "content": msg}])
    picks = json.loads(text_of(resp))["picks"]
    out = []
    for p in sorted(picks, key=lambda p: -p["score"]):
        if 0 <= p["index"] < len(items):
            out.append(items[p["index"]] | {"triage_why": p["why"]})
    return out[:MAX_CANDIDATES]


def fetch_article(url: str) -> tuple[str, str] | None:
    try:
        r = requests.get(url, headers={"User-Agent": UA}, timeout=25)
        r.raise_for_status()
    except requests.RequestException as e:
        log(f"    article fetch failed ({e.__class__.__name__})")
        return None
    text = trafilatura.extract(r.text, include_comments=False, include_tables=False) or ""
    final_url = r.url
    if len(text) < 600:
        log("    article text too short / paywalled")
        return None
    return text[:30000], final_url


def write_draft(article: str, cand: dict, revise_issues: list[str] | None = None,
                previous: dict | None = None) -> dict:
    messages = [{"role": "user", "content":
                 f"Source: {cand['source']}\nURL: {cand['link']}\nHeadline: {cand['title']}\n\n"
                 f"<article>\n{article}\n</article>"}]
    if revise_issues:
        messages += [
            {"role": "assistant", "content": json.dumps(previous)},
            {"role": "user", "content": prompts.REVISE_INSTRUCTIONS.format(
                issues="\n".join(f"- {i}" for i in revise_issues))},
        ]
    resp = call_claude(system=prompts.WRITER_SYSTEM, effort="medium",
                       schema=prompts.WRITER_SCHEMA, messages=messages)
    return json.loads(text_of(resp))


def fact_check(article: str, cand: dict, draft: dict) -> dict:
    payload = {k: draft[k] for k in ("official_name", "official_title", "party_evidence",
                                     "state", "headline", "dek", "summary", "key_claims")}
    msg = (f"Source: {cand['source']}\nURL: {cand['link']}\n"
           f"Today's date: {datetime.now(timezone.utc):%Y-%m-%d}\n\n"
           f"<article>\n{article}\n</article>\n\n"
           f"<draft>\n{json.dumps(payload, indent=2, ensure_ascii=False)}\n</draft>")
    tools = [{"type": "web_search_20260318", "name": "web_search", "max_uses": 4}]
    resp = call_claude(system=prompts.CHECKER_SYSTEM, effort="high", tools=tools,
                       messages=[{"role": "user", "content": msg}])
    try:
        result = parse_json_reply(text_of(resp))
        assert result.get("verdict") in ("pass", "fail")
    except Exception:
        # Fail closed: if we can't read the verdict, don't publish.
        return {"verdict": "fail", "issues": ["fact-checker verdict unreadable"]}
    return result


def process(cand: dict) -> dict | None:
    log(f"\n→ {cand['title']}  [{cand['source']}]")
    got = fetch_article(cand["link"])
    if not got:
        return None
    article, final_url = got

    draft = write_draft(article, cand)
    if not draft["qualifies"]:
        log(f"    writer rejected: {draft['reject_reason']}")
        return None
    if draft["outrage_score"] < MIN_OUTRAGE:
        log(f"    outrage {draft['outrage_score']} below threshold")
        return None

    for attempt in (1, 2):
        verdict = fact_check(article, cand, draft)
        if verdict["verdict"] == "pass":
            log(f"    ✓ fact-check passed: {draft['headline']}")
            break
        log(f"    ✗ fact-check failed (attempt {attempt}): {verdict['issues']}")
        if attempt == 2:
            return None
        draft = write_draft(article, cand, verdict["issues"], draft)
        if not draft["qualifies"]:
            log(f"    writer withdrew after revision: {draft['reject_reason']}")
            return None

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
        "source_url": final_url,
        "source_published": cand["published"],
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
        except anthropic.APIError as e:
            log(f"    API error: {e.__class__.__name__}: {e}")
            continue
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
