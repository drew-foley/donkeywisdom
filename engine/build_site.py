"""Build the static site from data/stories.json into _site/."""

from __future__ import annotations

import json
import shutil
from collections import defaultdict
from datetime import datetime
from email.utils import format_datetime
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "site_src"
OUT = ROOT / "_site"
SITE = {
    "name": "Donkey Wisdom",
    "url": "https://donkeywisdom.com",
    "tagline": "Real decisions. Real Democrats. Really?",
    "corrections_email": "corrections@donkeywisdom.com",
}
PER_PAGE = 30


def tag_slug(t: str) -> str:
    return t.lower().replace(" ", "-")


def main():
    stories = json.loads((ROOT / "data" / "stories.json").read_text()) if (ROOT / "data" / "stories.json").exists() else []
    for s in stories:
        s["dt"] = datetime.fromisoformat(s["published_at"])
        s["paragraphs"] = [p.strip() for p in s["summary"].split("\n") if p.strip()]

    env = Environment(loader=FileSystemLoader(SRC / "templates"), autoescape=select_autoescape())
    env.filters["tag_slug"] = tag_slug
    env.filters["date"] = lambda d: d.strftime("%b %-d, %Y")
    env.globals["site"] = SITE

    if OUT.exists():
        shutil.rmtree(OUT)
    shutil.copytree(SRC / "static", OUT / "static")
    (OUT / "CNAME").write_text("donkeywisdom.com\n")
    (OUT / ".nojekyll").write_text("")

    def render(tpl, path, **ctx):
        p = OUT / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(env.get_template(tpl).render(**ctx))

    tags = defaultdict(list)
    for s in stories:
        for t in s["tags"]:
            tags[t].append(s)
    all_tags = sorted(tags, key=lambda t: -len(tags[t]))

    # Front page + pagination
    pages = [stories[i:i + PER_PAGE] for i in range(0, len(stories), PER_PAGE)] or [[]]
    for n, chunk in enumerate(pages, 1):
        path = "index.html" if n == 1 else f"page/{n}/index.html"
        render("index.html", path, stories=chunk, page=n, pages=len(pages), tags=all_tags,
               title=None, heading=None)

    for s in stories:
        render("story.html", f"story/{s['slug']}/index.html", s=s, tags=all_tags,
               title=s["headline"])

    for t, ss in tags.items():
        render("index.html", f"tag/{tag_slug(t)}/index.html", stories=ss, page=1, pages=1,
               tags=all_tags, title=t, heading=f"Filed under: {t}")

    # Hall of Shame: officials ranked by total outrage
    board = defaultdict(lambda: {"count": 0, "outrage": 0, "stories": []})
    for s in stories:
        key = (s["official_name"], s["official_title"], s["state"])
        board[key]["count"] += 1
        board[key]["outrage"] += s["outrage_score"]
        board[key]["stories"].append(s)
    ranked = sorted(board.items(), key=lambda kv: (-kv[1]["outrage"], -kv[1]["count"]))[:50]
    render("hall.html", "hall-of-shame/index.html", ranked=ranked, tags=all_tags, title="Hall of Shame")
    render("about.html", "about/index.html", tags=all_tags, title="About")

    # RSS
    items = []
    for s in stories[:50]:
        items.append({**s, "rfc822": format_datetime(s["dt"])})
    render("feed.xml", "feed.xml", stories=items)

    print(f"Built {len(stories)} stories into {OUT}")


if __name__ == "__main__":
    main()
