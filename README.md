# Venture News Agent

Every Tuesday at 9:00 AM Eastern, this agent posts a short Slack digest of news about Northeastern
ventures: funding, investors, awards, launches, SEC filings, and more. Each story appears once,
with links, and nothing is repeated from earlier weeks.

## How it works (plain English)

- **Every day (overnight)**, GitHub runs the agent on its own computers (free). It searches about
  one seventh of the ventures, so each venture is searched once a week. It waits **30 seconds between
  every search or page visit**, to be polite to the websites. What it finds is saved to the Google Sheet.
- **Every Tuesday at 9:00 AM Eastern**, it gathers the week's finds, removes repeats, ranks them, and
  posts one message to Slack.
- **Where it looks:**
  - Northeastern Global News and The Huntington News (it reads every new article in full)
  - Google News (one search per venture per week)
  - SEC filings: "Form D" is what startups file when they raise money (checked daily for every venture)
  - Tavily web search (each venture once every 4 weeks, to stay within the free plan)
  - TechCrunch and WBUR news feeds
- **Claude** reads each article and writes the one-line summary. It uses your Claude Code sign-in,
  not a paid API.
- **Is it really about the venture?** Many names are everyday words (for example "Bloom" or "Glimmer"). A story is only
  kept if it names the venture **and** a founder, the website, or Northeastern. Claude then double-checks
  against the venture's description. Borderline items go to the **Needs Review** tab, not to Slack.

## Where things live

| What | Where |
| --- | --- |
| List of ventures | Google Sheet, **Ventures** tab |
| Stories found this week | Google Sheet, **Candidates** tab |
| Everything already posted | Google Sheet, **History** tab |
| Items held back from Slack | Google Sheet, **Needs Review** tab |
| One line per run (counts, errors) | Google Sheet, **Run Log** tab |
| Settings (timing, weights, sources) | `config.yaml` in this folder and on GitHub |
| Keys and passwords | `.env` on your computer (never uploaded), plus **GitHub Secrets** |
| The schedule | GitHub, **Actions** tab |

The code on GitHub is public. Your venture list, the news found, and your keys are **not**: they live
in your private Google Sheet and in GitHub Secrets, which nobody else can see.

## Everyday tasks

### Add, remove, or edit a venture
Open the Google Sheet and go to the **Ventures** tab.
- **Add:** type a new row. You need at least `venture_name` and `founders`. Separate several founders
  with a semicolon, for example `Jane Doe; John Smith`. Set `active` to `yes`.
- **Pause a venture without deleting it:** change `active` to `no`.
- **Remove:** delete the row.

The next daily run picks up the change automatically.

**Have a whole new spreadsheet of ventures?** Put the file in the project folder on your computer,
then, in Terminal, go into that folder and run:
```
.venv/bin/python -m agent.main import-ventures
```
It only *adds* ventures that are not in the tab yet. It never changes or deletes rows that are already there.

### Run it by hand
1. On GitHub, open the repository and click the **Actions** tab.
2. Click **Weekly Slack digest** on the left.
3. Click **Run workflow** (on the right), pick where to send it, and click the green **Run workflow** button:
   - `dry-run`: does everything but posts nothing
   - `test-channel`: posts to your private test channel. This doesn't count as the real post, so
     Tuesday's real digest still includes everything.
   - `marketing-channel`: the real post. It is recorded, so those stories won't be posted again.

**Daily news search** can be run the same way. Tick "Search ALL ventures now" to run a Google News
search for every venture at once, instead of today's share. That takes about 5 hours because of
the 30-second spacing.

### Change the posting time or day
- **Time (any time from 7 AM to 1 PM Eastern on Tuesday):** edit `config.yaml` → `digest:` →
  `post_time_eastern`, for example `"08:00"`. That's all. GitHub checks every hour on Tuesday
  morning and posts at the first check after that time. Because of this, a post can arrive
  up to an hour (sometimes more, when GitHub is busy) after the time you set; with `"09:00"` it
  usually lands between 9:00 and 9:30.
- **A different day, or a time outside 7 AM–1 PM:** the schedule in `.github/workflows/digest.yml`
  must change too. Ask Claude Code: *"change the digest to Wednesday at 9 AM and update the GitHub
  schedule to match."*

### Change how sources are ranked, or block a site
Edit `config.yaml`:
- `source_weights` sets how much each kind of source counts. Higher numbers are shown first.
- `sources:` lists which websites belong to each kind. Add a campus organization's website under
  `northeastern`, or add a site under `blocked` to ignore it completely.
- `seconds_between_searches` is the politeness spacing (currently 30).

After editing on your computer, upload the change. In Claude Code, say: *"commit and push my config change."*

## If something breaks

1. **Check the Run Log tab** in the Google Sheet. The `errors` column says what went wrong, in short form.
2. **Check GitHub:** open the **Actions** tab. A red ✗ means a run failed. Click it to see which step failed.
3. If a run fails completely, the agent posts a short warning in your **test** Slack channel (never the
   marketing channel).
4. **Common causes:**
   - **Google Sheet errors:** the Sheet was un-shared from the robot account, or was deleted.
     Share it again with the robot's email address as **Editor**.
   - **Claude errors:** the Claude sign-in token expired or was turned off. Make a new one with
     `claude setup-token` and replace the `CLAUDE_CODE_OAUTH_TOKEN` secret on GitHub. Until you do,
     the digest still goes out, with plainer summaries.
   - **Tavily errors:** the free monthly searches ran out. It resets each month; nothing else breaks.
   - **Slack errors:** the webhook was removed in Slack. Create a new one and update the secret.
5. **Runs stopped completely?** GitHub pauses schedules in public projects that have had no
   changes for 60 days. The daily run tries to prevent this. If the **Actions** tab shows a yellow
   banner saying a workflow "is disabled", click that workflow and then **Enable workflow**.
6. Open Claude Code in this folder and say: *"Read README.md and the latest Run Log errors, and help me fix it."*

## Costs

| Piece | Cost |
| --- | --- |
| GitHub (public repository, scheduled runs) | Free |
| Google Sheets and Google Cloud service account | Free |
| Google News feed, SEC EDGAR, Northeastern and news feeds | Free |
| Tavily web search | Free plan (1,000 searches/month; this uses about 600) |
| Claude | Uses your Northeastern Claude Code seat; no separate bill |
| Slack incoming webhook | Free |

## For whoever maintains this later

- `agent/main.py` runs everything: `collect` (daily), `digest` (Tuesday), `check`, and `import-ventures`.
  Add `--local --dry-run` to test without the Sheet or Slack.
- `agent/polite_http.py`: every outside request goes through here (spacing, retries, robots.txt).
- `agent/search_news.py`: site feeds, Google News, Tavily. `agent/search_sec.py`: Form D via the
  SEC daily index.
- `agent/extract.py`: Claude Code headless (`claude -p`) with a JSON schema, plus a rule-based fallback.
- `agent/score_dedupe.py`: scoring, same-event merging, history checks. `agent/slack_post.py`: the message.
- Tests: `.venv/bin/python -m pytest -q`. They also run on GitHub on every push.
- Public-repo safety: in GitHub Actions the code prints counts only, never venture names or headlines.
