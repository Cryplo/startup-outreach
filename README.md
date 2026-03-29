# Startup Outreach Script

This folder now includes a Python script that:

- reads `Big Little Task Outreach Targets Batch 2.csv`
- tries to find a startup contact email from the company site
- falls back to Hunter domain search if you provide `HUNTER_API_KEY`
- generates a personalized draft for each startup
- optionally sends the email with AgentMail or SMTP
- writes the selected email, draft, and send status back into the CSV

## Files

- `outreach.py`: main script
- `requirements.txt`: Python dependencies
- `.env.example`: environment variables to copy into your shell or a local `.env`

## Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Load environment variables:

```bash
set -a
source .env.example
set +a
```

Replace placeholder values first, especially `SMTP_PASSWORD`, and optionally `HUNTER_API_KEY` and `OPENAI_API_KEY`.

## AgentMail setup

The script now defaults to `EMAIL_PROVIDER=agentmail`.

Set:

- `AGENTMAIL_API_KEY`
- `AGENTMAIL_INBOX_ID`
- `SENDER_EMAIL` to the same inbox address
- `RESUME_FILE` to the PDF you want attached

Example:

```bash
EMAIL_PROVIDER="agentmail"
AGENTMAIL_API_KEY="am_..."
AGENTMAIL_INBOX_ID="you@example.com"
SENDER_EMAIL="you@example.com"
RESUME_FILE="resume.pdf"
```

AgentMail docs indicate:

- Python SDK setup: `pip install agentmail`
- sending can use `client.inboxes.messages.send(...)`
- the From address should match your inbox email
- the script can attach a PDF resume file on outbound sends

References:

- https://docs.agentmail.to/quickstart
- https://docs.agentmail.to/messages
- https://docs.agentmail.to/imap-smtp

For SMTP, use your provider's authenticated SMTP service:

- `SMTP_HOST=smtp.example.com`
- `SMTP_PORT=587` or `465`
- authentication required
- TLS/SSL required

## Safe first run

This drafts only. It does not send email unless you add `--send`.

```bash
python3 outreach.py --max-rows 5
```

If you want to skip OpenAI and use the built-in template:

```bash
python3 outreach.py --max-rows 5 --skip-openai
```

## Send mode

```bash
python3 outreach.py --send --max-rows 10
```

To force SMTP instead of AgentMail:

```bash
python3 outreach.py --provider smtp --send --max-rows 10
```

## How email discovery works

1. The script checks the startup website plus likely contact/about/team pages for emails.
2. If nothing is found and `HUNTER_API_KEY` is set, it calls Hunter's domain search API.
3. It stores the chosen address in `contact_email` and records `email_source` and `email_confidence`.

## Hunter upgrade pass

If you want to improve weak contacts like `support@`, `info@`, `privacy@`, or blank rows without overwriting your main CSV, run:

```bash
python3 outreach.py \
  --csv "Big Little Task Outreach Targets Batch 2.csv" \
  --output-csv "Big Little Task Outreach Targets Batch 2.hunter_upgrade.csv" \
  --hunter-upgrade-only \
  --status-filter "Not started" "Drafted" "Sent"
```

This mode:

- requires `HUNTER_API_KEY`
- only upgrades weak or missing emails
- writes results to a separate file if you pass `--output-csv`

## Important limitations

- If you use AgentMail, send from the AgentMail inbox address. AgentMail's docs say the From address should match the inbox email.
- The script attaches your resume PDF on outbound sends. By default it looks for `resume.pdf`.
- Sending through SMTP depends on valid access to your provider's authenticated SMTP service.
- Email discovery is probabilistic. Review the selected `contact_email` values before bulk sending.
- Cold outreach can trigger account limits or spam controls. Start with a small batch.
