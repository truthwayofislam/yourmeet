# Vibely

Vibely is an adults-only, inclusive dating app built around two private Telegram
bots and a FastAPI web service. Members create a profile, discover people whose
preferences are mutually compatible, match by liking each other, and continue
the conversation in Telegram. A small web companion provides profile pages,
profile setup, and authenticated account features.

## Features

### Member profiles and onboarding

- Private Telegram onboarding for adults aged 18 and over, with profile
  moderation before a member becomes discoverable.
- Profile photos or Telegram videos up to 10 seconds, name, age, gender
  identity, who the member wants to meet, dating intent, bio, and city.
- Optional voice notes for profile verification; skipping voice never blocks
  onboarding or normal profile use.
- Inclusive gender and preference choices, plus age and distance filters.
- Localized onboarding, bot messages, and question prompts. Supported language
  choices include English, Hindi, Spanish, Portuguese, French, German, Russian,
  Turkish, Indonesian, Arabic, Korean, Japanese, Chinese, and Italian; English
  is the fallback.
- Profile editing, language changes, profile viewing, and account deletion.

### Discovery and matching

- `/browse` presents approved profiles that satisfy reciprocal gender and age
  preferences, account visibility, block, and other eligibility checks. Until
  there are more than 15,000 approved adult profiles, saved age and distance
  filters are relaxed to help members discover people; adult eligibility,
  mutual gender preferences, approvals, blocks, and prior interactions remain
  enforced. Above that threshold, age and distance preferences apply normally.
- Members can like, send one 40-character `Message + Like` intro, Super Like,
  or skip profiles. Intros reject usernames, links, phone numbers, and contact
  details; repeated intros to the same profile are prevented in the database.
  Chat unlocks only after both members like each other. A Super Like can include
  a separate short introduction note.
- Discovery ranking considers compatibility and profile/reachability signals,
  including shared interests, activity, and boosts. Cached candidates are
  revalidated before delivery so stale cache data cannot override current
  eligibility or privacy rules.
- Candidate prefetch is limited to 10 profiles and cached for up to 5 minutes.
- Free members receive 10 included swipes per UTC day, with referral bonuses;
  Premium members receive an effectively unlimited daily allowance. Repeated
  skip events are guarded against duplicate quota use.
- Premium members can see likes; free members can reveal individual likes with
  Stars. A paid rewind can restore the most recently skipped profile.

### Vibe compatibility and daily questions

- Four localized onboarding questions capture preferences around deep
  conversation or humor, weekend plans, conversation style, and social energy.
- Ten rotating daily question concepts add variety across personality and
  values, humor, communication style, lifestyle, and fun scenarios.
- Questions are localized for the member's selected language (or detected
  language when appropriate), with a clean English fallback. Answers are tied
  to a shared question concept and version, so answers from different language
  versions can still be compared fairly.
- Deterministic answer/tag compatibility contributes to discovery ranking and
  post-match vibe compatibility. Versioned compatibility results are cached for
  up to one hour.

### Opt-in AI re-engagement

- Members can opt in from onboarding or use `/engagement on`; `/engagement off`
  and the stop button on every reminder turn it off immediately.
- Only users who accepted the terms, opted in, and have been inactive for at
  least 24 hours are eligible. Delivery is capped at two messages per day in
  the 10:00 and 18:00 UTC windows, with duplicate protection and bounded retry.
- Each language/window gets an AI-generated, original connection question
  under a strict system prompt, with separate Browse and Stop buttons. No fixed
  question bank or canned fallback is used. A generated question is shared
  with eligible members using the same language during that delivery window;
  invalid output or unavailable AI providers cause that delivery to be skipped.
- The AI receives only the language, date, delivery window, and a random seed;
  it does not receive profile data or make claims about likes or matches.

### Random letters

- Members can send an anonymous letter per day with `/letter <text>`, up to
  100 characters. Free members can send one per day; Premium members can send
  three to different recipients per day. Letters reject contact details and links.
- Recipients must explicitly opt in with `/letters on`; `/letters off` opts
  out. Delivery selects a random approved adult who accepted the current terms,
  has not blocked/reported the sender, and has not received another random
  letter that UTC day.
- Each delivered letter includes a report button and an optional button to
  start an anonymous one-minute Telegram chat. At expiry, the existing Stars
  options can extend the chat by 30 minutes or unlock unlimited time. Letter
  text is not stored in the database; delivery metadata is retained for rate
  limits, chat authorization, reports, and account deletion.

### Chats and feedback

- A mutual match can start a private, text-based Telegram chat. Free chats last
  5 minutes; a chat is unlimited when either member has Premium.
- Chat reminders and scheduled expiry are provided for timed chats. Members can
  extend a matched chat by 30 minutes or unlock unlimited time for that match.
- Premium members can retrieve their chat history. Members can end a chat,
  delete their own saved messages, unmatch, or block the other member.
- Repetitive/burst messaging safeguards can pause a chat. Delivery to recipients
  who have blocked the bot is treated as an unavailable recipient, not as a
  failure of the matching or quota flow.
- Members can submit **Awkward** or **Grateful** feedback. Feedback is rate
  limited per actor and chat, and trust scores stay within 0–100 with a maximum
  change of 2 points per signal.
- When configured, feedback evaluation can use Cloudflare Workers AI, Groq, or
  OpenRouter, falling back across configured providers and models. The prompt is
  limited to at most four recent chat messages (up to 240 characters each), the
  feedback signal, and the reporter's side—not database dumps, credentials, or
  unnecessary profile metadata. AI assessment is a bounded signal, not an
  automatic ban or a substitute for review.
- Trust summaries and guidance are available to the member; a trust badge is
  also used in profile surfaces.

### Safety, privacy, and moderation

- Profiles require admin approval. Reports are recorded for review; reaching
  the report threshold hides a profile pending review rather than automatically
  banning the member.
- Members can block, unblock, report, and unmatch. Eligibility and ownership
  checks protect profile, match, chat, and account data.
- Mystery Mode is a Premium profile-visibility control. Photo delivery uses a
  controlled proxy and respects profile visibility settings.
- Signed public profile links expire. Telegram web authentication and protected
  API routes are used for member-specific actions.
- Members can request an account-data export and delete their account.
- Application logs go to stdout/stderr and rotating files. Operational logs are
  designed to avoid raw chat content, secrets, and raw SQL parameters.

### Premium, Telegram Stars, and referrals

Telegram Stars products currently configured in the app:

| Product | Price |
|---|---:|
| Premium, 30 days | 150 Stars |
| Premium, 90 days | 350 Stars |
| Profile visibility boost, 30 minutes | 35 Stars |
| Reveal one incoming like | 15 Stars |
| Undo the last skip | 10 Stars |
| Super Like with a note (up to 100 characters) | 20 Stars |
| Extend one matched chat by 30 minutes | 15 Stars |
| Unlimited chat for one match | 40 Stars |

Purchases use Telegram's payment flow with purchase idempotency and safeguards
for fulfillment, retries, and refunds. Premium includes expanded likes,
Super Likes, Mystery Mode, boosts, and unlimited chat when either member of a
chat is Premium. The exact entitlements are enforced by the application.

Members can share referral links. Every three completed referrals grant the
referrer 10 bonus swipes. An admin can optionally configure a one-time Premium
reward, activated after the first three successful referrals.

## Telegram commands

Commands are handled in private chats. The user bot supports:

| Command | Purpose |
|---|---|
| `/start` | Create or update a profile; supports referral links |
| `/cancel` | Cancel profile setup |
| `/about`, `/help` | App information and command help |
| `/profile`, `/editprofile` | View or edit your profile |
| `/browse`, `/matches` | Discover profiles and view matches |
| `/filters <min_age> <max_age> <km>` | Set discovery age and distance filters |
| `/language` | Change the bot language |
| `/engagement [on|off]` | Manage optional AI-generated re-engagement prompts |
| `/letter <text>` | Send one anonymous random letter, up to 100 characters |
| `/letters [on|off]` | Opt in or out of receiving random letters |
| `/likes` | View incoming likes or reveal an individual like |
| `/boost` | Activate a Premium or Stars visibility boost |
| `/mystery` | Manage Premium Mystery Mode |
| `/block <user_id>` | Block a member |
| `/stats` | View your activity statistics |
| `/premium` | View and purchase Premium |
| `/share` | Get a referral link |
| `/delete`, `/confirmdelete` | Start and confirm account deletion |

The separate admin bot is restricted to the configured administrator:

| Command | Purpose |
|---|---|
| `/start` | Admin bot information |
| `/pending`, `/pendingall` | Review pending profiles |
| `/reports` | Review reported profiles |
| `/stats`, `/users`, `/user <id>`, `/find <query>` | App and member lookup |
| `/fixuser <id>` | Repair or reset a member profile state |
| `/broadcast <message>`, `/stopbroadcast` | Start or stop a broadcast |
| `/remind` | Remind members who have not completed their profiles |
| `/remind_blocked` | Notify rejected members that they can resubmit a profile |
| `/cleanup`, `/confirmcleanup` | Find and remove incomplete profiles |
| `/deleteuser <id>` | Permanently delete a member and related data |
| `/grantpremium <id> <days>` | Configure a referral-based Premium offer |
| `/revokepremium <id>` | Revoke Premium |
| `/auditlog [limit]` | View recent admin actions |
| `/post [language]` | Create a localized referral promo post |

Admin commands are rate-limited and sensitive changes are audit logged.

## Web pages and API

The FastAPI service serves the home, about, how-it-works, profile-setup,
terms, and privacy pages. Its authenticated API supports:

- Telegram login, current-user lookup, and logout.
- Profile setup and viewing, discovery filters, skip/unmatch, block/unblock,
  reports, and incoming likes.
- Starting and ending chats, Premium chat-history retrieval, and deleting
  one's own saved message.
- Daily vibe-question retrieval and match-answer submission.
- Mystery Mode status and updates, Stars invoice creation, and data export.
- Signed public profile pages and visibility-aware profile-photo delivery.

API operations that address a user, match, chat, message, or payment verify the
authenticated member's access before returning or changing that resource.

## Runtime configuration

Provide configuration through the deployment platform or a local, untracked
`.env` file. Never commit real tokens, API keys, or secret values. The names
below are the variables read by the application; AI-provider keys are optional
and can be configured independently.

### Core application

| Variable | Purpose |
|---|---|
| `TELEGRAM_BOTS_KEY` | User-facing Telegram bot token |
| `ADMIN_BOT_TOKEN` | Admin Telegram bot token |
| `ADMIN_TG_ID` | Telegram ID authorized to use the admin bot |
| `BOT_USERNAME` | User bot username, used for links |
| `APP_URL` | Public HTTPS base URL used for Telegram webhooks and links |
| `SECRET_KEY` | Secret used for signed authentication/profile data |
| `TURSO_DATABASE_URL` | Optional Turso database URL |
| `TURSO_DATABASE_KEY` | Optional Turso database access token |
| `LOCAL_DB_PATH` | Local primary SQLite path; defaults to `yourmeet.db` |
| `TELEGRAM_STORAGE_CHAT_ID` | Optional private Telegram storage chat for profile photos, videos, and voice notes; defaults to the configured admin chat |
| `FEATURE_STORE_PATH` | Optional path for the local feature/cache SQLite database |
| `VIBELY_LOG_DIR` | Optional rotating log directory; defaults to `logs/` |

When Turso is not configured, the primary application database uses the local
SQLite path. The feature store is a separate local SQLite database. Its
configured maximum is 500 MB and it prunes toward 400 MB. Its outbox syncs
bounded batches (up to 25 events) when Turso is available.

### Optional AI provider configuration

The feedback, vibe-question localization, and opt-in re-engagement router prioritizes configured providers
in this order: Cloudflare, Groq, then OpenRouter. It discovers model lists where
supported and uses vetted/configured multilingual-capable fallbacks. A provider
or model failure, timeout, or rate limit causes the router to try another
configured model/provider.

| Provider | Variables |
|---|---|
| Cloudflare Workers AI direct API | `CLOUDFLARE_ACCOUNT_ID`, `CLOUDFLARE_API_TOKEN`, optional `CLOUDFLARE_API_BASE_URL`, `CLOUDFLARE_MODEL`, `CLOUDFLARE_WORKER_MODELS` |
| Custom Cloudflare Worker endpoint | `CLOUDFLARE_WORKER_URL` or `CLOUDFLARE_WORKER_API_URL`; optional `CLOUDFLARE_WORKER_API_KEY`, `CLOUDFLARE_WORKER_MODEL`, `CLOUDFLARE_WORKER_MODELS` |
| Groq | `GROQ_API_KEY`; optional `GROQ_BASE_URL`, `GROQ_MODEL`, `GROQ_MODELS` |
| OpenRouter | `OPENROUTER_API_KEY`; optional `OPENROUTER_BASE_URL`, `OPENROUTER_MODEL`, `OPENROUTER_MODELS` |

Supported backward-compatible aliases include `CF_ACCOUNT_ID` and
`CLOUDFLARE_ACC_ID` for the Cloudflare account ID; `CLOUDFLARE_WORKER_API` for
the Cloudflare token or worker URL; `CLOUDFLARE_WORKER_API_KEY` and
`CLOUDFLARE_API_TOKEN` for Cloudflare credentials; `OPEN_ROUTER_API` for the
OpenRouter key; `OPEN_ROUTER_BASE_URL` for its base URL; and
`OPEN_ROUTER_MODEL` for its model.

`LOCAL_CHAT_EVALUATOR_URL` and `LOCAL_CHAT_EVALUATOR_MODEL` are optional
local-evaluator settings; the local evaluator is restricted to loopback
addresses. Remote provider configuration does not require local model hosting.

## Storage and logs

- Rotating application logs are written to `stdout`/`stderr` and to
  `vibely-readwrite.log` and `vibely-error.log` under `VIBELY_LOG_DIR`.
- The default total log budget is 1.4 GB, below a 1.5 GB hard limit; each
  rotating log file is capped at 100 MB.
- Local feature data, compatibility/cache records, rate-limit state, and
  outbox events are bounded and pruned. The primary database and feature store
  are separate.
- Remote profile snapshots use an allowlisted local read-through cache with a
  20-minute freshness window, a 30-minute maximum stale fallback during
  transient Turso outages, and a 10,000-profile LRU cap. Profile and block
  changes invalidate affected cache entries immediately; discovery still
  applies visibility, age, relationship, and mutual-preference checks. Video
  references and duration metadata are cached for discovery; private voice
  note file IDs and admin-bot media references are not.
- Chat-feedback prompts use only the bounded recent-message excerpt described
  above; provider credentials are sent only as request authentication and are
  not included in prompts or application logs.

## Development and deployment

Install dependencies in a virtual environment and configure the required
runtime variables:

```bash
python -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
uvicorn main:app --host 0.0.0.0 --port 8000
```

Telegram webhook operation requires a publicly reachable HTTPS `APP_URL` and
both bot tokens. Render deployment configuration is in `render.yaml`; it
installs `requirements.txt` and runs the FastAPI app with Uvicorn on the
platform-provided port. To refresh the main bot's Telegram command menu
without restarting the app, run `.venv/bin/python sync_bot_commands.py` with
`TELEGRAM_BOTS_KEY` configured in the environment or local `.env`.

Run the test suite from the repository root:

```bash
PYTHONPATH=. python -m pytest -q
```

## Main implementation areas

- `bot.py`, `admin_bot.py` — Telegram member and administrator experiences.
- `main.py`, `routers/` — FastAPI lifecycle, webhooks, pages, and API routes.
- `database.py` — primary database setup and access.
- `matching.py`, `vibe_matching.py`, `routers/vibe.py` — discovery ranking,
  question concepts, localization, and compatibility.
- `ai_router.py` — remote AI provider discovery and fallback.
- `feature_store.py`, `swipe_quota.py` — bounded local feature data, outbox,
  caching, trust signals, and swipe accounting.
- `routers/payment.py` — Stars products, purchase fulfillment, and safeguards.
- `logging_config.py` — console and rotating-file logging.
- `static/` — public web pages and profile setup assets.
- `tests/` — automated regression and feature tests.
