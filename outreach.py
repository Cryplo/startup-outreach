#!/usr/bin/env python3
from __future__ import annotations

import argparse
import base64
import csv
import html
import mimetypes
import os
import re
import smtplib
import ssl
import sys
import time
from dataclasses import dataclass
from email.message import EmailMessage
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import requests

try:
    from openai import OpenAI
except ImportError:  # pragma: no cover
    OpenAI = None

try:
    from agentmail import AgentMail
except ImportError:  # pragma: no cover
    AgentMail = None

try:
    from agentmail.attachments.types.send_attachment import SendAttachment
except ImportError:  # pragma: no cover
    SendAttachment = None


EMAIL_RE = re.compile(r"([A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,})", re.IGNORECASE)
CONTACT_PATHS = ["/contact", "/contact-us", "/about", "/about-us", "/team", "/company"]
DEFAULT_SUBJECT = "Student interested in helping {startup_name}"


@dataclass
class Draft:
    subject: str
    body: str


def clean_text(text: str) -> str:
    text = html.unescape(text or "")
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def normalize_domain(website: str) -> str:
    parsed = urlparse(website if "://" in website else f"https://{website}")
    return parsed.netloc.lower().removeprefix("www.")


def same_domain(email: str, website: str) -> bool:
    domain = normalize_domain(website)
    email_domain = email.split("@")[-1].lower()
    return email_domain == domain or email_domain.endswith(f".{domain}")


def is_generic_email(email: str) -> bool:
    local = email.split("@")[0].lower()
    return local in {
        "hello",
        "hi",
        "founders",
        "team",
        "jobs",
        "careers",
        "contact",
        "info",
        "support",
        "admin",
    }


def fetch_page(session: requests.Session, url: str, timeout: float) -> str:
    response = session.get(url, timeout=timeout, headers={"User-Agent": "startup-outreach/1.0"})
    if "text/html" not in response.headers.get("Content-Type", ""):
        return ""
    return response.text


def scrape_emails_from_site(website: str, timeout: float = 12.0) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    session = requests.Session()

    urls = [website.rstrip("/")]
    urls.extend(urljoin(urls[0] + "/", path.lstrip("/")) for path in CONTACT_PATHS)

    for url in urls:
        try:
            content = fetch_page(session, url, timeout)
        except requests.RequestException:
            continue

        for match in EMAIL_RE.findall(content):
            email = match.lower()
            if email not in seen and same_domain(email, website):
                seen.add(email)
                found.append(email)

        if "mailto:" in content:
            for mailto in re.findall(r"mailto:([^\"'?#\s>]+)", content, flags=re.IGNORECASE):
                email = mailto.strip().lower()
                if EMAIL_RE.fullmatch(email) and email not in seen and same_domain(email, website):
                    seen.add(email)
                    found.append(email)

    return sorted(found, key=lambda value: (is_generic_email(value), value))


def hunter_lookup(api_key: str, domain: str, company_name: str | None = None) -> list[dict[str, Any]]:
    response = requests.get(
        "https://api.hunter.io/v2/domain-search",
        params={"domain": domain, "company": company_name or "", "api_key": api_key},
        timeout=20,
        headers={"User-Agent": "startup-outreach/1.0"},
    )
    response.raise_for_status()
    payload = response.json()
    return payload.get("data", {}).get("emails", [])


def choose_hunter_email(candidates: list[dict[str, Any]]) -> tuple[str | None, str | None]:
    if not candidates:
        return None, None

    def score(item: dict[str, Any]) -> tuple[int, int, int]:
        value = (item.get("value") or "").lower()
        confidence = int(item.get("confidence") or 0)
        generic_penalty = 0 if not is_generic_email(value) else 1
        sources = len(item.get("sources") or [])
        return (generic_penalty, -confidence, -sources)

    best = sorted(candidates, key=score)[0]
    return best.get("value"), str(best.get("confidence") or "")


def current_email_quality(email: str) -> int:
    local = email.split("@")[0].lower()
    if any(part in local for part in ["career", "job", "recruit", "talent", "hiring"]) or local in {
        "jobs",
        "careers",
        "career",
        "recruiting",
        "recruiter",
        "people",
        "hr",
    }:
        return 4
    if re.fullmatch(r"[a-z]+(\.[a-z]+)?", local) or local in {"founder", "founders", "team"}:
        return 3
    if local in {"hello", "contact", "info", "support", "community", "help", "admin", "contacts", "team"}:
        return 2
    if any(part in local for part in ["privacy", "legal", "compliance", "security", "abuse", "dpo", "press", "media"]):
        return 0
    return 1


def should_upgrade_with_hunter(existing_email: str) -> bool:
    if not existing_email.strip():
        return True
    return current_email_quality(existing_email) < 3


def hunter_upgrade_rows(rows: list[dict[str, str]], api_key: str, statuses: set[str] | None) -> int:
    upgraded = 0
    for row in rows:
        if not should_process(row, statuses):
            continue
        startup_name = row.get("startup_name", "").strip()
        website = row.get("website", "").strip()
        existing_email = row.get("contact_email", "").strip()
        if not startup_name or not website or not should_upgrade_with_hunter(existing_email):
            continue
        try:
            candidates = hunter_lookup(
                api_key=api_key,
                domain=normalize_domain(website),
                company_name=startup_name,
            )
            recipient, confidence = choose_hunter_email(candidates)
        except requests.RequestException as exc:
            row["last_error"] = f"Hunter lookup failed: {exc}"
            continue
        if not recipient:
            continue
        if existing_email and current_email_quality(existing_email) >= current_email_quality(recipient):
            continue
        row["contact_email"] = recipient
        row["email_source"] = "hunter_upgrade"
        row["email_confidence"] = confidence or ""
        row["last_error"] = ""
        upgraded += 1
    return upgraded


def build_prompt(row: dict[str, str], sender_name: str, sender_email: str) -> str:
    return f"""
Write a concise cold outreach email to a startup.

Sender:
- Name: {sender_name}
- Email: {sender_email}
- Background: Student interested in startup engineering work

Startup context:
- Name: {row.get("startup_name", "")}
- Website: {row.get("website", "")}
- Sector: {row.get("sector", "")}
- Description: {row.get("description", "")}
- Why realistic: {row.get("why_realistic", "")}
- Outreach angle: {row.get("email_angle", "")}
- Personalization hook: {row.get("personalization_hook", "")}
- Contact name: {row.get("contact_name", "")}

Constraints:
- 120 words max
- Tone: direct, sharp, credible, not salesy
- Write all personalization in first person from the sender's perspective
- Do not use instructional phrasing like "lead with" or third-person phrasing about the sender
- Mention 1-2 concrete technical interests from the startup context
- Ask for a short conversation or advice, not a generic job application blast
- Return JSON with keys: subject, body
""".strip()


def draft_with_openai(
    row: dict[str, str],
    sender_name: str,
    sender_email: str,
    model: str,
) -> Draft:
    if OpenAI is None:
        raise RuntimeError("openai package is not installed. Run `pip install -r requirements.txt`.")

    client = OpenAI()
    prompt = build_prompt(row, sender_name, sender_email)
    response = client.responses.create(
        model=model,
        input=prompt,
        text={"format": {"type": "json_object"}},
    )
    content = response.output_text
    import json

    payload = json.loads(content)
    return Draft(subject=payload["subject"].strip(), body=payload["body"].strip())


def draft_with_template(row: dict[str, str], sender_name: str, sender_email: str) -> Draft:
    return draft_with_template_file(
        row=row,
        sender_name=sender_name,
        sender_email=sender_email,
        template_path=Path("template.txt"),
    )


def draft_with_template_file(
    row: dict[str, str],
    sender_name: str,
    sender_email: str,
    template_path: Path,
) -> Draft:
    if not template_path.exists():
        raise RuntimeError(f"Template file not found: {template_path}")

    startup_name = row.get("startup_name", "your team").strip()
    contact_name = row.get("contact_name", "").strip() or "there"
    hook = row.get("personalization_hook", "").strip()
    why_excited = hook
    if why_excited and not why_excited.lower().startswith(("i'm", "i am", "my ")):
        normalized = why_excited.rstrip(".")
        for prefix in ("interested in ", "excited about ", "curious about "):
            if normalized.lower().startswith(prefix):
                normalized = normalized[len(prefix):]
                break
        why_excited = f"I'm interested in {normalized[0].lower() + normalized[1:]}."
    if not why_excited:
        description = row.get("description", "").strip()
        if description:
            why_excited = f"I'm interested in your work on {description.rstrip('.')}."
    if not why_excited:
        sector = row.get("sector", "software").strip().lower()
        why_excited = f"I'm especially interested in the work your team is doing in {sector}."

    body = template_path.read_text(encoding="utf-8")
    replacements = {
        "{{NAME}}": contact_name,
        "{{COMPANY}}": startup_name,
        "{{WHY_YOURE_EXCITED_ABOUT_COMPANY}}": why_excited,
        "{{TECH1}}": "C++",
        "{{TECH2}}": "TypeScript",
        "{{SENDER_NAME}}": sender_name,
        "{{SENDER_EMAIL}}": sender_email,
    }
    for placeholder, value in replacements.items():
        body = body.replace(placeholder, value)

    if sender_name not in body:
        body = f"{body.rstrip()}\n\nBest,\n{sender_name}\n{sender_email}"

    subject = DEFAULT_SUBJECT.format(startup_name=startup_name)
    return Draft(subject=subject, body=body)


def send_email(
    smtp_host: str,
    smtp_port: int,
    smtp_username: str,
    smtp_password: str,
    sender_name: str,
    sender_email: str,
    recipient_email: str,
    draft: Draft,
    attachment_path: Path | None = None,
) -> None:
    message = EmailMessage()
    message["From"] = f"{sender_name} <{sender_email}>"
    message["To"] = recipient_email
    message["Subject"] = draft.subject
    message.set_content(draft.body)

    if attachment_path:
        mime_type, _ = mimetypes.guess_type(str(attachment_path))
        maintype, subtype = (mime_type or "application/octet-stream").split("/", 1)
        with attachment_path.open("rb") as handle:
            message.add_attachment(
                handle.read(),
                maintype=maintype,
                subtype=subtype,
                filename=attachment_path.name,
            )

    context = ssl.create_default_context()
    with smtplib.SMTP(smtp_host, smtp_port, timeout=30) as server:
        server.starttls(context=context)
        server.login(smtp_username, smtp_password)
        server.send_message(message)


def send_email_agentmail(
    api_key: str,
    inbox_id: str,
    recipient_email: str,
    draft: Draft,
    attachment_path: Path | None = None,
) -> None:
    if AgentMail is None:
        raise RuntimeError("agentmail package is not installed. Run `pip install -r requirements.txt`.")
    if attachment_path and SendAttachment is None:
        raise RuntimeError("AgentMail attachment support is unavailable in the installed package.")

    attachments = None
    if attachment_path:
        mime_type, _ = mimetypes.guess_type(str(attachment_path))
        content = base64.b64encode(attachment_path.read_bytes()).decode("ascii")
        attachments = [
            SendAttachment(
                filename=attachment_path.name,
                content_type=mime_type or "application/octet-stream",
                content_disposition="attachment",
                content=content,
            )
        ]

    client = AgentMail(api_key=api_key)
    client.inboxes.messages.send(
        inbox_id=inbox_id,
        to=recipient_email,
        subject=draft.subject,
        text=draft.body,
        attachments=attachments,
    )


def read_rows(path: Path) -> tuple[list[dict[str, str]], list[str]]:
    with path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        rows = list(reader)
        fieldnames = list(reader.fieldnames or [])
    return rows, fieldnames


def write_rows(path: Path, rows: list[dict[str, str]], fieldnames: list[str]) -> None:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def ensure_fieldnames(fieldnames: list[str]) -> list[str]:
    for name in [
        "email_source",
        "email_confidence",
        "draft_subject",
        "draft_body",
        "last_error",
    ]:
        if name not in fieldnames:
            fieldnames.append(name)
    return fieldnames


def should_process(row: dict[str, str], limit_statuses: set[str] | None) -> bool:
    if limit_statuses is None:
        return True
    return row.get("outreach_status", "").strip() in limit_statuses


def main() -> int:
    parser = argparse.ArgumentParser(description="Personalized startup outreach from a CSV.")
    parser.add_argument("--csv", default="Big Little Task Outreach Targets Batch 2.csv")
    parser.add_argument("--output-csv", default="")
    parser.add_argument("--provider", choices=["agentmail", "smtp"], default=os.getenv("EMAIL_PROVIDER", "agentmail"))
    parser.add_argument("--sender-name", default=os.getenv("SENDER_NAME", "Your Name"))
    parser.add_argument("--sender-email", default=os.getenv("SENDER_EMAIL", "you@example.com"))
    parser.add_argument("--smtp-host", default=os.getenv("SMTP_HOST", "smtp.example.com"))
    parser.add_argument("--smtp-port", type=int, default=int(os.getenv("SMTP_PORT", "587")))
    parser.add_argument("--smtp-username", default=os.getenv("SMTP_USERNAME", ""))
    parser.add_argument("--smtp-password", default=os.getenv("SMTP_PASSWORD", ""))
    parser.add_argument("--agentmail-api-key", default=os.getenv("AGENTMAIL_API_KEY", ""))
    parser.add_argument("--agentmail-inbox-id", default=os.getenv("AGENTMAIL_INBOX_ID", ""))
    parser.add_argument("--hunter-api-key", default=os.getenv("HUNTER_API_KEY", ""))
    parser.add_argument("--openai-model", default=os.getenv("OPENAI_MODEL", "gpt-5-mini"))
    parser.add_argument("--template-file", default=os.getenv("TEMPLATE_FILE", "template.txt"))
    parser.add_argument("--resume-file", default=os.getenv("RESUME_FILE", "resume.pdf"))
    parser.add_argument("--delay-seconds", type=float, default=1.0)
    parser.add_argument("--scrape-timeout", type=float, default=4.0)
    parser.add_argument("--max-rows", type=int, default=0)
    parser.add_argument("--status-filter", nargs="*", default=["Not started"])
    parser.add_argument("--hunter-upgrade-only", action="store_true", help="Only use Hunter to upgrade weak or missing contact emails.")
    parser.add_argument("--send", action="store_true", help="Actually send email. Without this flag, only draft/update CSV.")
    parser.add_argument("--skip-openai", action="store_true", help="Use the built-in template instead of OpenAI.")
    args = parser.parse_args()

    csv_path = Path(args.csv)
    if not csv_path.exists():
        print(f"CSV not found: {csv_path}", file=sys.stderr)
        return 1

    effective_sender_email = args.sender_email
    if args.provider == "agentmail" and args.agentmail_inbox_id:
        effective_sender_email = args.agentmail_inbox_id
    attachment_path = Path(args.resume_file) if args.resume_file else None
    if attachment_path and not attachment_path.exists():
        print(f"Resume file not found: {attachment_path}", file=sys.stderr)
        return 1

    rows, fieldnames = read_rows(csv_path)
    fieldnames = ensure_fieldnames(fieldnames)

    processed = 0
    statuses = set(args.status_filter) if args.status_filter else None

    if args.hunter_upgrade_only:
        if not args.hunter_api_key:
            print("HUNTER_API_KEY is required for --hunter-upgrade-only", file=sys.stderr)
            return 1
        upgraded = hunter_upgrade_rows(rows, args.hunter_api_key, statuses)
        output_path = Path(args.output_csv) if args.output_csv else csv_path.with_name(f"{csv_path.stem}.hunter_upgrade{csv_path.suffix}")
        write_rows(output_path, rows, fieldnames)
        print(f"Hunter upgraded {upgraded} rows in {output_path}")
        return 0

    for row in rows:
        if args.max_rows and processed >= args.max_rows:
            break
        if not should_process(row, statuses):
            continue

        startup_name = row.get("startup_name", "").strip()
        website = row.get("website", "").strip()
        if not startup_name or not website:
            row["last_error"] = "Missing startup_name or website"
            continue

        recipient = row.get("contact_email", "").strip()
        if not recipient:
            scraped = scrape_emails_from_site(website, timeout=args.scrape_timeout)
            if scraped:
                recipient = scraped[0]
                row["contact_email"] = recipient
                row["email_source"] = "website_scrape"
                row["email_confidence"] = "high"
            elif args.hunter_api_key:
                try:
                    candidates = hunter_lookup(
                        api_key=args.hunter_api_key,
                        domain=normalize_domain(website),
                        company_name=startup_name,
                    )
                    recipient, confidence = choose_hunter_email(candidates)
                    if recipient:
                        row["contact_email"] = recipient
                        row["email_source"] = "hunter"
                        row["email_confidence"] = confidence or ""
                except requests.RequestException as exc:
                    row["last_error"] = f"Hunter lookup failed: {exc}"

        if not row.get("contact_email", "").strip():
            row["last_error"] = "No email found"
            continue

        try:
            if args.skip_openai:
                draft = draft_with_template_file(
                    row=row,
                    sender_name=args.sender_name,
                    sender_email=effective_sender_email,
                    template_path=Path(args.template_file),
                )
            else:
                draft = draft_with_openai(
                    row=row,
                    sender_name=args.sender_name,
                    sender_email=effective_sender_email,
                    model=args.openai_model,
                )
        except Exception as exc:
            row["last_error"] = f"Draft generation failed: {exc}"
            continue

        row["draft_subject"] = draft.subject
        row["draft_body"] = draft.body
        row["last_error"] = ""

        if args.send:
            try:
                if args.provider == "agentmail":
                    if not args.agentmail_api_key or not args.agentmail_inbox_id:
                        row["last_error"] = "AgentMail credentials missing"
                        continue
                    send_email_agentmail(
                        api_key=args.agentmail_api_key,
                        inbox_id=args.agentmail_inbox_id,
                        recipient_email=row["contact_email"].strip(),
                        draft=draft,
                        attachment_path=attachment_path,
                    )
                else:
                    if not args.smtp_username or not args.smtp_password:
                        row["last_error"] = "SMTP credentials missing"
                        continue
                    send_email(
                        smtp_host=args.smtp_host,
                        smtp_port=args.smtp_port,
                        smtp_username=args.smtp_username,
                        smtp_password=args.smtp_password,
                        sender_name=args.sender_name,
                        sender_email=args.sender_email,
                        recipient_email=row["contact_email"].strip(),
                        draft=draft,
                        attachment_path=attachment_path,
                    )
                row["outreach_status"] = "Sent"
            except Exception as exc:
                row["last_error"] = f"Send failed: {exc}"
        else:
            row["outreach_status"] = "Drafted"

        processed += 1
        time.sleep(args.delay_seconds)

    output_path = Path(args.output_csv) if args.output_csv else csv_path
    write_rows(output_path, rows, fieldnames)
    print(f"Processed {processed} rows in {output_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
