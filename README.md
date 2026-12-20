# MP Yojana — verified scheme publishing desk

A Hindi-first, API-free MVP for collecting Madhya Pradesh and central-government scheme information, preparing Telegram/WhatsApp posts, reviewing facts, and publishing approved posts to a Telegram channel.

## Safety model
- Scheme facts are stored separately from presentation text.
- Unknown facts stay blank; the app never invents benefits, eligibility, documents, or deadlines.
- A scheme must have an official source URL and a human approval before Telegram publishing.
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

## Current limitations
This first milestone is a local admin dashboard and manual fact-entry workflow. It does not yet crawl portals, extract PDF notices, schedule deadline reminders, or automatically publish unreviewed content. Those are planned follow-on modules. No paid AI API is required.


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
