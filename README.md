# Donkey Wisdom

Automated political-humor news site for **donkeywisdom.com**.

## How it works

Every 8 hours a GitHub Action (`.github/workflows/update.yml`):

1. Pulls recent headlines from the RSS feeds in `engine/feeds.txt`.
2. **Triage:** Claude picks the strongest candidates and skips duplicates of earlier stories.
3. **Writer:** reads each full article and writes a summary, a humorous headline and an outrage score.
4. **Fact-checker:** an adversarial reviewer checks every claim against the article and confirms the official's party and office with web search. A failed story gets one revision. If it fails again, it isn't published.
5. Saves passing stories to `data/stories.json`, rebuilds the static site and deploys it to GitHub Pages.

## Settings

Set these as GitHub Actions variables, or as env vars when running locally:

| Var | Default | Meaning |
|---|---|---|
| `DW_MODEL` | `claude-opus-5-5` | Claude model |
| `DW_MAX_PUBLISH` | 3 | Max new stories per run |
| `DW_MAX_CANDIDATES` | 6 | Max articles examined per run |
| `DW_MIN_OUTRAGE` | 6 | Minimum outrage score (1-10) to publish |
| `DW_MAX_AGE_HOURS` | 48 | Ignore headlines older than this |

You can change the schedule in the `cron:` line of the workflow.

## Where the AI runs

- **On this machine (default):** `scripts/local_run.sh` uses the local Claude Code login (your Claude subscription), pushes new stories to GitHub, and GitHub rebuilds the site. The machine has to be on for it to run.
- **In GitHub Actions:** add an `ANTHROPIC_API_KEY` repo secret and the scheduled workflow generates stories itself (`DW_BACKEND=api`).

## Run locally

```bash
uv venv .venv && uv pip install --python .venv/bin/python -r requirements.txt
ANTHROPIC_API_KEY=... .venv/bin/python engine/run.py --dry-run
.venv/bin/python engine/build_site.py   # output goes to _site/
```

## Removing a story

Delete its entry from `data/stories.json` and push. The site rebuilds automatically.
