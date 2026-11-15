# Daily Brief Bot

A **task-oriented dialogue system** that lives in Discord. Tell it what you need in plain language
("meeting tomorrow at 3pm", "todo: finish the report", "what's on next week?") and it updates
Google Calendar / Google Tasks for you. It holds multi-turn conversations: it asks follow-up
questions for missing details, lets you correct it mid-task ("make it 10:30"), and resolves
references to earlier results ("delete the second one"). Every morning it posts a briefing that
combines today's calendar, open tasks, and unread Gmail.

Built and run as a 24/7 background service on macOS.

## Features

| You say (natural language) | The bot does |
|---|---|
| A sentence with a time — *"meeting tomorrow at 3pm"* | Creates a Google Calendar event |
| A to-do with no time — *"todo: prepare slides"* | Creates a Google Task |
| A question — *"what do I have next week?"* | Queries the calendar for that date range |
| A delete request — *"cancel the dentist appointment"* | Finds matching events and asks you to confirm by number before deleting |
| An incomplete request — *"set up a meeting"* | Asks for the missing day / time, then confirms before writing |
| A correction — *"no, make it 10:30"* | Updates the pending event and re-confirms |
| A reference — *"delete the second one"*, *"delete it"* | Resolves against the last query result or the event just created |
| Several requests at once — *"meeting at 3, gym at 5"* | Handles them one after another |
| *(scheduled, 8:00 daily)* | Morning brief: today's events + tasks + unread mail |
| *(scheduled, Mondays)* | Weekly overview, Monday through Sunday |
| *"matcha stock"* | Live product availability from a Cloudflare-protected shop page (optional monitor) |

## Architecture

The conversational side follows the classic task-oriented dialogue pipeline:

```
Discord message
      │
      ▼
bot.py ─► NLU ─────────────► DST + Policy ─────────► Execution ──────────► NLG
          claude_nlp.py      dialogue.py             bot._run_action       message_builder.py
          Groq LLM reads     updates per-channel     Google Calendar /     formatted Discord
          state + history    DialogueState, picks    Tasks / Gmail APIs    replies
          → {act, intent,    the next action: ask /  (OAuth 2.0)
             slots, ...}     confirm / execute

matcha_monitor.py ──► Playwright headless Chromium ──► BeautifulSoup parser
scheduler.py (APScheduler) ──► daily / weekly briefs, periodic stock checks
launchd ──► keeps the process alive, restarts on crash
```

For each message the NLU returns a dialogue act (`new_request`, `inform`, `affirm`, `deny`,
`cancel`, `select`, `other`), an intent, the slots it heard, a reference index for "the second one",
and any further requests in the same sentence. The policy then decides, from the tracked state,
whether to ask for a missing slot, confirm, or execute.

| Module | Responsibility |
|---|---|
| `bot.py` | Discord event handling, per-channel locking, request queue, action execution, failure alerting |
| `claude_nlp.py` | NLU: prompted LLM call over the current state and recent history, returning strict JSON |
| `dialogue.py` | Dialogue state tracking and policy as pure functions (no I/O), so it is fully unit-testable |
| `date_expr.py` | Rule-based resolution of date phrases ("Friday", "next Wednesday", "11/20") |
| `google_services.py` | Calendar / Tasks / Gmail wrappers, credential refresh |
| `scheduler.py` | Cron and interval jobs in the user's local timezone |
| `matcha_monitor.py` | Headless-browser scraper with state diffing to detect restocks |
| `message_builder.py` | All user-facing message formatting |
| `config.py` | Environment-based configuration |

## Engineering notes

- **LLM for understanding, rules for decisions.** The LLM only interprets language; whether to ask,
  confirm, or execute is decided by a deterministic policy. Behaviour stays predictable and testable,
  and a misread can't delete an event on its own.
- **Never trust raw LLM output.** Every slot is normalized (`3pm` → `15:00`, `10/26` → ISO date);
  values that can't be parsed are treated as missing and asked again rather than crashing at
  execution time. Generic titles ("todo", "event") count as missing too.
- **Dates are computed, not generated.** The LLM kept getting weekday arithmetic wrong ("Friday"
  resolved to a Wednesday) even with a calendar table in the prompt. It now copies the user's phrase
  verbatim and `date_expr.py` resolves it.
- **Risk-proportional confirmation.** A complete one-sentence request executes immediately; a request
  assembled over several turns is confirmed first; deleting by reference ("delete it") asks again.
- **Loop protection.** If the same slot goes unanswered three times the task is dropped with a
  request to rephrase, instead of asking forever.
- **Explicit auth-expiry handling.** A custom `GoogleAuthExpiredError` surfaces "please re-authenticate"
  instead of a vague failure when the OAuth refresh token is revoked.
- **Timezone correctness.** All date math goes through one IANA zone (`zoneinfo`) so daylight-saving
  changes are handled. This fixed a real bug where the event time and the "today" calculation used
  different timezones and drifted by 13 hours.
- **Getting past Cloudflare challenges.** Plain HTTP requests get 403s, so the monitor drives headless
  Chromium and waits for the real DOM to render, with retries. Reusing a persistent browser instance
  instead of launching one per check cut fetch latency from 1.8 s to 0.9 s.
- **Failure alerting with backoff.** If the monitor fails 3 times in a row it alerts once, then only
  every 18 further failures, so a broken monitor is noticed without flooding the channel.
- **Process supervision.** Runs under a macOS `launchd` agent with auto-restart. (The project lives
  outside TCC-protected folders, since background processes are silently denied access there.)

## Evaluation

`eval/` contains 35 annotated multi-turn dialogues across 18 categories (slot filling, repair,
coreference, multi-request, date reasoning, out-of-domain, …). `eval/run_eval.py` runs each one
through the real NLU, policy, and execution code with the Google APIs faked, and reports:

- **Turn level:** dialogue-act accuracy, intent accuracy, slot precision / recall / F1,
  reference-selection accuracy, policy-action accuracy
- **Dialogue level:** task success rate (the exact sequence of API calls matches the expected one)
- **Cost:** tokens and NLU latency

It is built around a free-tier quota (8k tokens/min, 200k/day): LLM responses are cached by prompt
hash, per-minute limits are waited out, daily limits stop the run and report the partial result,
and `--tag` / `--only` / `--max-tokens` limit a run.

| Run (`gpt-oss-20b`) | Task success | Action acc. | Act acc. | Slot F1 |
|---|---|---|---|---|
| Before date / title fixes | 88.6% | 98.6% | 95.5% | 0.951 |
| After | **100%** | **100%** | 97.0% | **0.976** |

The remaining NLU errors (e.g. the model still extracting "todo" as a title) are absorbed by the
policy layer. Most of these dialogues were written after seeing failures, so they overstate
real-world accuracy; a held-out set is the next step.

```bash
python3 -m unittest test_dialogue                   # policy + date resolution, no API calls
python3 eval/run_eval.py --model openai/gpt-oss-20b  # full eval
python3 eval/run_eval.py --tag coreference -v        # one category, print every turn
```

## Tech stack

Python 3.11 · discord.py · Groq API · Google Calendar / Tasks / Gmail APIs · OAuth 2.0 ·
APScheduler · Playwright · BeautifulSoup · launchd

## Setup

```bash
pip install -r requirements.txt
playwright install chromium        # only needed for the stock monitor
cp .env.example .env               # fill in your tokens
```

1. **Google APIs:** In Google Cloud Console, enable the Calendar, Tasks, and Gmail APIs, create an
   OAuth 2.0 *Desktop app* client, and save it as `credentials.json`. Then run
   `python auth_setup.py` once to create `token.json`.
2. **Discord:** Create an application in the Developer Portal, enable the *Message Content* intent,
   invite the bot with `Send Messages` + `Read Message History`, and copy the channel ID.
3. **Run:** `python bot.py`

### Configuration (`.env`)

| Variable | Description |
|---|---|
| `DISCORD_BOT_TOKEN` | Discord bot token |
| `DISCORD_CHANNEL_ID` | Channel the bot reads and posts in |
| `GROQ_API_KEY` | Groq API key for intent parsing |
| `LOCAL_TZ` | IANA timezone, e.g. `America/Chicago` |
| `MORNING_HOUR` / `MORNING_MINUTE` | Time of the daily brief |
| `MATCHA_CHECK_INTERVAL_MINUTES` | Stock check interval; `0` disables the monitor |
| `MATCHA_IDLE_REPORT_HOURS` | Post a "still out of stock" heartbeat after N quiet hours; `0` disables |

> The bot's replies and prompts are in Traditional Chinese, its primary user's language.
