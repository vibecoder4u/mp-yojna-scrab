# MP Yojana — verified scheme publishing desk

A Hindi-first, API-free MVP for collecting Madhya Pradesh and central-government scheme information, preparing Telegram/WhatsApp posts, reviewing facts, and publishing approved posts to a Telegram channel.

## Safety model
- Scheme facts are stored separately from presentation text.
- Unknown facts stay blank; the app never invents benefits, eligibility, documents, or deadlines.
- General scheme posts require an official source URL and human approval; separate automatic alerts are limited to explicit, dated official application notices and PM-KISAN instalment events.
- A deadline is shown only when an exact date is entered and verified.
- WhatsApp output is copy-ready; this MVP does not send WhatsApp messages.

## Run locally
```bash
python -m venv .venv
# Windows: .venv\\Scripts\\activate
# macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
uvicorn app:app --reload
```
Open http://127.0.0.1:8000

The SQLite database is created automatically at `data/mp_yojana.db`.

## Telegram setup
1. Create a Telegram bot with BotFather.
2. Add it as an administrator to your channel with permission to post.
3. Copy `.env.example` to `.env` and set `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`.
4. Restart the app. Approve a scheme in the dashboard, then use **Publish to Telegram**.

Never commit your real bot token. Keep `.env` private.

## MVP workflow
1. Add a scheme with its official source URL.
2. Enter only facts confirmed by that source; leave unknown fields blank.
3. Save it as draft, inspect generated Telegram and WhatsApp text.
4. Mark it verified/approved only after checking the official notice yourself.
5. Publish the approved post.

## Initial source directory
These are discovery links, not proof that a particular application window is open:
- PM-KISAN: https://pmkisan.gov.in/
- MP CM Helpline scheme directory: https://cmhelpline.mp.gov.in/
- Ladli Behna: https://cmladlibahna.mp.gov.in/
- PMAY-G: https://pmayg.nic.in/
- MP farmer portal (MPDAGE): https://farmer.mpdage.mp.gov.in/Home/Index
- SAARA MP: https://saara.mp.gov.in/

## Current operating limitations
The source crawler and PDF extraction are implemented, but coverage is not perfect: JavaScript-only pages, blocked government hosts and site redesigns can still cause fetch failures. The dashboard is an early local-only MVP without authentication; do not expose it publicly. It records scan failures instead of treating a failed fetch as proof that no update exists. No paid AI API is required.


## Official sources and Hindi publishing safeguards

The initial source registry is maintained at `data/official_sources.json`. It separates a scheme-information page from the actual application, registration, beneficiary-status or service destination. It records whether application windows are unverified, seasonal, round-specific or district-event-specific. The registry is a starting set for manual review, not a claim that every listed scheme is currently open.

Read `EDITORIAL_POLICY.md` before preparing posts. The publishing workflow must create a short, original Hindi explanation from structured, verified facts. Do not paste full government pages, PDFs, notices or news articles into a post.

The `hindi_writer.py` module:
- creates separate Telegram and WhatsApp versions in Hindi;
- includes a labelled official action/service link and the original government source link;
- refuses non-Hindi editorial fields and non-HTTPS/non-government links;
- can compare a source excerpt with the Hindi summary and flag long verbatim passages (this is a plagiarism guard, not a substitute for human editorial review);
- never treats an empty application window as an open application period.

A source URL being reachable does not mean that applications are open. A current dated official notice is required before stating an opening date, deadline, extension or "apply now". Items without that evidence remain in manual review.


## PM-KISAN instalment monitor

`pmkisan_instalment_monitor.py` checks two first-party sources:
- PM-KISAN official portal: https://pmkisan.gov.in/
- PIB official press-release RSS: https://pib.gov.in/RssMain.aspx?ModId=6&Lang=1&Regid=3

It recognises an explicit instalment number together with official release/announcement wording, and separates:
- **Upcoming announcement** — the government says an instalment will be released.
- **Released** — an official source says the instalment has been released/transferred.

It does not use news-site predictions, infer a payment date from a press-release publication date, or claim that a farmer's individual account has been credited. It supports English and Hindi instalment/date wording. New alerts are written to `data/pmkisan_monitor_state.json`; an event is queued only once, and an upcoming notice and later release are treated as separate updates.

### Scheduled operation

The independent `.github/workflows/pmkisan-monitor.yml` workflow checks twice daily at **08:17 and 18:17 India time** and can also be started manually from the Actions tab. It runs separately from the wider government-source crawler, so a slow MP scheme website cannot delay PM-KISAN checks. It serialises PM-KISAN monitor runs and commits the JSON state back to `main`, so the history survives the temporary GitHub runner.

For Telegram delivery, add these repository **Actions secrets** (Settings → Secrets and variables → Actions):
- `TELEGRAM_BOT_TOKEN`
- `TELEGRAM_CHAT_ID`

The bot must be an administrator of the target channel with permission to post. Do not put credentials in source files or commit them. If either secret is missing, newly detected alerts remain in the JSON outbox and are not lost; they can be delivered after both secrets are configured. Each queued alert is a separate Telegram message. Up to three sends run independently, so one slow or rejected message does not hold up the others; an ambiguous timeout is marked uncertain and is not automatically resent.

### Local check

`python pmkisan_instalment_monitor.py --no-send` scans sources and records any new notice without sending Telegram messages. Run `python -m pytest -q` to run the full test suite.

The initial baseline is the **24th instalment**, confirmed released on **30 October 2026** by PIB. The monitor therefore ignores that older release and waits for an official 25th-instalment notice. The monitor covers only this PM-KISAN instalment signal at this stage; it does not check an individual's beneficiary/payment status and cannot guarantee that a source will never change its page structure. Check the Actions run logs for source warnings or failed scans.


## Automatic government-source extraction

`source_extractor.py` scans every unique HTTPS government URL in `data/official_sources.json` (scheme information pages, discovery pages and registered source links). It extracts visible HTML text/headings, RSS 2.0 and Atom feed entries, plain text, and selectable text from PDFs (`pypdf`). Scanned PDFs with no selectable text are rendered with PyMuPDF and OCR-read using Tesseract Hindi + English (bounded to the first 25 scanned pages). OCR results are visibly identified as `pdf_ocr`; if OCR tools/language data are unavailable, the source is marked failed for review rather than guessed. From scanned pages it follows a bounded set of official notice, press-release, circular, order, RSS/article and PDF links. Generic menu/login links are not treated as notices. RSS items retain their own title, article URL and feed publication timestamp; a recently published item (within 45 days on first discovery) can enter the review queue, and a new notice link on a changed source page can also be queued.

It fingerprints each source and saves the first scan as a baseline. It only creates review candidates for a changed notice/article, a newly linked official notice, or a specific PM-KISAN instalment event; a generic homepage change alone is not a publishable candidate. Date and amount extraction is tied to contextual sentences, with separate evidence excerpts for eligibility, benefit, deadline and application instructions. Generic draft text does not present loose dates or amounts as confirmed facts. Full website bodies are not stored.

The scanner first attempts direct HTTPS with certificate verification enabled. If a government host blocks automated requests or the runner cannot retrieve it, it can use Jina Reader as a transport fallback. Such records are labelled `reader_proxy` and **must be checked by opening the original government link**; the third-party reader is not treated as the authority. Scanned PDFs are OCR-processed on the scheduled runner using Hindi and English Tesseract language packs; low-quality or inaccessible scans remain in the failure report for manual review. JavaScript-only pages that cannot be read by HTTP/Reader still need a site-specific adapter or browser automation.

GitHub Actions runs the source scan twice daily (08:17 and 18:17 India time) and on manual dispatch. It commits `data/source_monitor_state.json`, `data/source_review_queue.json` and the explicit scheme-date event queue so scan history survives temporary runners. Review candidates are stored in the queue; they are not automatically published just because a page changed. The source workflow separately sends only explicit, future application opening/deadline events found in changed direct official notices. Each such event is sent as an individual Telegram message through the same bounded independent-worker delivery model.

### Review and Telegram publishing

Run the local dashboard from a checked-out copy of the repository (`uvicorn app:app --reload`) and pull the latest queue from GitHub, or run `python source_extractor.py scan` locally. The dashboard shows detected updates, extracted evidence and an editable Hindi draft. Open the original official link, verify the facts, edit the message if necessary, tick the confirmation box and send it to Telegram. The publisher keeps a local SQLite reservation and blocks a second send of the same candidate; an uncertain network delivery remains reserved until the channel is checked.

Set `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` in the local `.env` for dashboard publishing. The scheduled scanner does not need Telegram credentials and does not auto-post. Never commit a token. Keep the dashboard on localhost and do not expose this early MVP publicly because it does not yet have user authentication.

The extractor is a reusable first release, not a guarantee that every government website can always be scraped. Source errors are recorded in the scan summary; do not publish a candidate whose original government page cannot be opened and checked.


### Reliability checks added

- Cross-scheme PIB filtering: a central press release is not attached to PM-KISAN (or another scheme) just because it was linked from that scheme's feed page. The article title/content must identify the scheme first.
- Static images, scripts, stylesheets and media files are excluded from notice discovery, including image paths containing words such as `gazette`.
- HTML/XML decoding prefers explicitly declared charsets, then valid UTF-8, preventing common Hindi mojibake from an HTTP client's Latin-1 default.
- If the action link and beneficiary-status link are identical, a Hindi draft prints that destination once.
- The dashboard exposes `/api/source-health` and shows the last scan time, successful/failed source counts, new changes, queued reviews, OCR count and individual source errors. A successful partial scan is clearly shown as partial, not healthy.

Before publishing a queued item, check its source title, scheme match, extracted evidence and original URL. Reader-proxy evidence always requires opening the original official page. A scan that reports zero candidates means no qualifying changed notice was detected during that scan; it does not prove that no government announcement exists.

- The local dashboard flags a source scan older than 36 hours as stale and uses the current review-queue file for the pending-review count, so manually dismissed candidates do not remain shown as pending.
- When several registered pages link to the same official notice, that notice is fetched once per scan rather than once per parent page.


## Daily 10+ Hindi content engine

The daily publishing target is **at least 10 useful posts per day**, not a ten-post ceiling.

The daily_content_engine.py module targets **at least 10 useful posts per day, with no upper limit**:
- It selects one post per scheme first to keep the minimum batch diverse, then includes every additional fresh notice that has been editorially approved.
- Its current editorial variants explain the scheme, the official application/access route, and how to interpret the application-window status. They never present an unverified date or imply that a reachable portal means applications are open.
- Fresh notices count only after a reviewer uses the dashboard confirmation control. The review saves the edited Hindi draft, official-source check date and explicit daily-publish approval to data/source_review_queue.json.
- Duplicate candidate IDs and identical notice text are removed. Very short or non-Hindi notice drafts do not count toward the minimum.
- It requires original HTTPS government links and source/editorial checks no older than 30 days. If verified material is insufficient, it reports a shortfall rather than creating fake posts.
- Daily delivery IDs and content rotation history are stored in data/daily_content_state.json. Rebuilding on the same day preserves existing send statuses and can merge newly approved notices without replacing or resending posts.
- Telegram delivery records prepared, published, remaining, failed and blocked counts separately. An uncertain network delivery is never retried automatically.

The dashboard's **रोज़ के 10+ उपयोगी पोस्ट** panel shows the prepared/published counts, backlog, source mix and current editorial rotation capacity. In the source-review panel, first open the original government notice, verify the facts and edit the Hindi copy, tick the confirmation box, then choose **जाँची हुई पोस्ट को दैनिक बैच में मंजूर करें**. The daily generator can then include it. This approval is not the same as an immediate Telegram send.

The GitHub Actions workflow at .github/workflows/daily-content.yml runs at **20:17 India time**, after the 18:17 source scan. It stores the batch in data/daily_content_queue.json and rotation history in data/daily_content_state.json. A change to data/source_review_queue.json also triggers a fresh batch run, so a committed editorial approval can be picked up before the next scheduled run. The workflow summary reports prepared and published totals and any shortfall.

### Enable automatic Telegram delivery

The daily workflow publishes its eligible batch automatically when both repository Actions secrets are present:
1. Add TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID under Settings → Secrets and variables → Actions.
2. Add the bot as a channel administrator with permission to post.
3. Run the **Daily 10+ Hindi content batch** workflow manually once and inspect its summary.

No ENABLE_DAILY_AUTO_PUBLISH variable is required. Never add bot credentials to code or JSON files.

**Important distinction:** the 10+ daily batch is a rotating library of scheme explainers and access guides. It is not 10 new government announcements every day. Newly detected official dates and PM-KISAN instalment events are handled by the separate alert monitor.


## Automatic official date and PM-KISAN instalment alerts

The Official scheme source extractor workflow now runs the dedicated PM-KISAN instalment monitor as well as the general source crawler, twice daily at **08:17 and 18:17 India time**.

- **PM-KISAN:** reads the official PM-KISAN portal and official PIB RSS/article sources. It only recognises an explicit instalment number alongside an announcement/release statement. An upcoming announcement and a later release are separate alerts; a portal publication date is not treated as a payment date. The committed baseline is the 24th instalment, so the monitor waits for a later explicit official event.
- **Application dates:** scheme_event_alerts.py detects an application opening date, last date, or deadline extension only when an explicit date appears with application/registration action wording in the same sentence on a changed/new official notice. It ignores generic dates, past dates, discovery feeds, OCR-only text and third-party reader fallback results. It sends the actual date and official notice link rather than a generic “page changed” message.
- **Duplicate protection:** date alerts are deduplicated by scheme, event type and date across mirrored government pages. Telegram sends are reserved before the network request. Failed/ambiguous sends are marked uncertain and are not automatically retried; check the channel before any manual resend.
- **Credentials:** both alert monitors use the same TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID Actions secrets as the daily batch. Without them, pending alerts remain in their persistent JSON outboxes.

A successful scan is not proof that every government page was reachable. The workflow records source errors and partial scans; JavaScript-only portals, blocked hosts, unlinked PDF notices and site redesigns can still prevent detection. Check the Official scheme source extractor Actions logs and data/source_monitor_state.json for failed or stale sources. The date monitor deliberately prefers a missed alert over publishing an unverified or inferred date.
