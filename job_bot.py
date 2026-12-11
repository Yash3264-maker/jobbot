import html
import json
import os
import re
import smtplib
import time
from datetime import datetime
from email.message import EmailMessage
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup
from google import genai
from playwright.sync_api import sync_playwright

# ==================== CONFIGURATION (અહીં તમારી વિગતો મૂકો) ====================
# નોંધ: નીચે ડબલ ક્વોટ્સ ("...") ની અંદર તમારી અસલી Key અને App Password મૂકજો.
# (જો GitHub Actions માં ચલાવો તો Environment Variables આપમેળે વાંચી લેશે.)
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
GMAIL_EMAIL = os.environ.get("GMAIL_EMAIL", "yashtrapasiya28@gmail.com")
GMAIL_APP_PASSWORD = os.environ.get("GMAIL_APP_PASSWORD", "")

MIN_MATCH_SCORE = 8  # Auto-Send માટે 8 રાખવું સુરક્ષિત છે (વધુ જોબ્સ માટે 7 કરી શકો)
PAGES_TO_CHECK = 2   # પોર્ટલના પહેલા કેટલા પેજ ચેક કરવા
# ==============================================================================

BASE_URL = "https://www.tu-chemnitz.de/career-service/jobboerse/"
PROFILE_FILE = "master_profile.json"
SEEN_FILE = "seen_jobs.json"
OUTPUT_DIR = "applications"


def load_json(path, default):
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    return default


def save_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


def clean_filename(text):
    return re.sub(r"[^a-zA-Z0-9_-]+", "_", text).strip("_")[:45]


def esc(text):
    return html.escape(str(text or ""))


def fetch_new_jobs():
    """TU Chemnitz Jobportal પરથી ફક્ત અસલી નવી જોબ્સ શોધે છે."""
    seen = set(load_json(SEEN_FILE, []))
    found_links = {}

    for page in range(1, PAGES_TO_CHECK + 1):
        url = f"{BASE_URL}index.php?page={page}"
        try:
            res = requests.get(url, timeout=15)
            res.raise_for_status()
        except Exception as e:
            print(f"પેજ {page} લોડ કરવામાં ભૂલ: {e}")
            continue

        soup = BeautifulSoup(res.text, "html.parser")

        for a in soup.find_all("a", href=True):
            href = a["href"]
            title = a.get_text(" ", strip=True)
            full_url = urljoin(BASE_URL, href)

            # ફક્ત તારીખ (જેમ કે 08.12.2026) ધરાવતી અસલી જોબ લિંક્સ જ લેવી
            has_date = bool(re.search(r"\b\d{2}\.\d{2}\.\d{4}\b", title))
            is_job_link = (
                "jobboerse" in full_url
                and has_date
                and "page=" not in href.lower()
            )
            if is_job_link and full_url not in seen:
                found_links[full_url] = title

    new_jobs = []
    for link, title in found_links.items():
        try:
            page_html = requests.get(link, timeout=15).text
            job_soup = BeautifulSoup(page_html, "html.parser")
            text = job_soup.get_text("\n", strip=True)

            # એપ્લાય કરવાનો ઈમેઈલ શોધવો (યુનિવર્સિટીના સામાન્ય કેરિયર સર્વિસ ઈમેઈલને છોડીને)
            emails = re.findall(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}", text)
            apply_email = next(
                (e for e in emails if "career-service@" not in e.lower() and "webmaster@" not in e.lower()),
                None,
            )

            new_jobs.append({
                "title": title,
                "url": link,
                "description": text[:6500],
                "apply_email": apply_email,
            })
        except Exception as e:
            print(f"જોબ વાંચવામાં ભૂલ ({link}): {e}")

    return new_jobs, seen


def tailor_with_gemini(client, profile, job):
    """Gemini API દ્વારા જોબ મેચ સ્કોર અને tailored CV + Cover Letter બનાવે છે."""
    prompt = f"""
    You are an expert German career advisor and ATS resume writer.

    STRICT RULES:
    1. Use ONLY truthful facts from the Candidate Profile below. NEVER invent degrees, companies, dates, or skills.
    2. Match the language of the job ad ("de" for German, "en" for English).
    3. Rate match_score (1 to 10) honestly:
       - High (7-10): IT, software, web/mobile dev, automotive software, data, IT support, project management, logistics/warehouse, or general student jobs (Werkstudent, Praktikum, HiWi, Nebenjob) suitable for an M.Sc. Automotive Software Engineering / B.Tech Computer Engineering student in Chemnitz.
       - Low (1-6): Unrelated roles like sports trainer, language interpreter for languages the candidate doesn't speak, medical/nursing, senior full-time roles requiring 5+ years experience.

    Candidate Profile:
    {json.dumps(profile, ensure_ascii=False)}

    Job Title: {job['title']}
    Job Details:
    {job['description']}

    Return ONLY valid JSON with this exact schema:
    {{
      "match_score": 8,
      "reason": "short 1-sentence reason",
      "language": "de",
      "company_name": "Company Name",
      "contact_person": "Sehr geehrte Damen und Herren" or "Sehr geehrte Frau ...",
      "cv_summary": "3-4 lines tailored ATS profile summary",
      "tailored_experience": [
        {{
          "role": "Role title from profile",
          "company": "Company from profile",
          "period": "Period from profile",
          "bullets": ["2-3 ATS-optimized bullet points based strictly on profile facts"]
        }}
      ],
      "tailored_projects": [
        {{
          "name": "Project name from profile",
          "bullets": ["2 ATS-optimized bullets"]
        }}
      ],
      "skills_it": "comma-separated relevant IT skills from profile",
      "skills_soft": "comma-separated soft skills from profile",
      "skills_languages": "comma-separated languages from profile",
      "cover_letter_subject": "Bewerbung als ...",
      "cover_letter_paragraphs": [
        "Paragraph 1: strong opening referencing the exact role & company",
        "Paragraph 2: relevant studies, projects, and practical experience in Germany",
        "Paragraph 3: motivation, availability, and polite closing"
      ],
      "email_body": "Short, polite 5-6 line email body referring to attached Lebenslauf and Anschreiben"
    }}
    """
    response = client.models.generate_content(
        model="gemini-3.5-flash-lite",
        contents=prompt,
        config={"response_mime_type": "application/json"},
    )
    return json.loads(response.text)


def render_cv_html(profile, t):
    is_de = t.get("language", "de") == "de"
    labels = {
        "profile": "Profil" if is_de else "Profile",
        "education": "Ausbildung" if is_de else "Education",
        "experience": "Relevante Berufserfahrung & Praxis" if is_de else "Relevant Experience",
        "projects": "IT-Projekte" if is_de else "IT Projects",
        "skills": "Kenntnisse & Kompetenzen" if is_de else "Skills & Competencies",
        "it": "IT & Software" if is_de else "IT & Technical",
        "soft": "Soft Skills",
        "lang": "Sprachen" if is_de else "Languages",
    }

    edu_html = ""
    for e in profile.get("education", []):
        det = f" | {esc(e['details'])}" if e.get("details") else ""
        edu_html += f"""
        <div class="entry">
          <div class="entry-header">
            <div class="entry-title">{esc(e['degree'])}</div>
            <div class="entry-date">{esc(e['period'])}</div>
          </div>
          <div class="entry-sub">{esc(e['institution'])}{det}</div>
        </div>"""

    exp_html = ""
    for e in t.get("tailored_experience", []):
        bullets = "".join(f"<li>{esc(b)}</li>" for b in e.get("bullets", []))
        exp_html += f"""
        <div class="entry">
          <div class="entry-header">
            <div class="entry-title">{esc(e['role'])}</div>
            <div class="entry-date">{esc(e['period'])}</div>
          </div>
          <div class="entry-sub">{esc(e['company'])}</div>
          <ul>{bullets}</ul>
        </div>"""

    proj_html = ""
    for p in t.get("tailored_projects", []):
        bullets = "".join(f"<li>{esc(b)}</li>" for b in p.get("bullets", []))
        proj_html += f"""
        <div class="entry">
          <div class="entry-header">
            <div class="entry-title">{esc(p['name'])}</div>
          </div>
          <ul>{bullets}</ul>
        </div>"""

    return f"""<!DOCTYPE html>
<html lang="{esc(t.get('language', 'de'))}">
<head><meta charset="UTF-8" />
<style>
  @page {{ size: A4; margin: 13mm 15mm; }}
  body {{ font-family: "Segoe UI", Arial, Helvetica, sans-serif; color: #1f2937; font-size: 9.7pt; line-height: 1.42; margin: 0; }}
  header {{ border-bottom: 2px solid #1e3a5f; padding-bottom: 8px; margin-bottom: 12px; }}
  h1 {{ font-size: 20pt; letter-spacing: 0.6px; color: #1e3a5f; margin: 0 0 4px 0; }}
  .contact {{ font-size: 9pt; color: #4b5563; }}
  section {{ margin-bottom: 11px; }}
  h2 {{ font-size: 10.3pt; text-transform: uppercase; letter-spacing: 0.8px; color: #1e3a5f; border-bottom: 1px solid #cbd5e1; padding-bottom: 3px; margin: 0 0 7px 0; }}
  p {{ margin: 0; }}
  .entry {{ margin-bottom: 8px; }}
  .entry-header {{ display: flex; justify-content: space-between; align-items: baseline; }}
  .entry-title {{ font-weight: 700; color: #111827; font-size: 9.9pt; }}
  .entry-date {{ font-size: 8.9pt; color: #4b5563; font-weight: 600; white-space: nowrap; }}
  .entry-sub {{ font-size: 9.2pt; color: #374151; }}
  ul {{ margin: 4px 0 0 16px; padding: 0; }}
  li {{ margin-bottom: 3px; }}
  .skill-row {{ margin-bottom: 4px; }}
</style></head>
<body>
  <header>
    <h1>{esc(profile['name'].upper())}</h1>
    <div class="contact">{esc(profile['address'])} &nbsp;|&nbsp; {esc(profile['phone'])} &nbsp;|&nbsp; {esc(profile['email'])}</div>
  </header>
  <section><h2>{labels['profile']}</h2><p>{esc(t['cv_summary'])}</p></section>
  <section><h2>{labels['education']}</h2>{edu_html}</section>
  <section><h2>{labels['experience']}</h2>{exp_html}</section>
  <section><h2>{labels['projects']}</h2>{proj_html}</section>
  <section>
    <h2>{labels['skills']}</h2>
    <div class="skill-row"><strong>{labels['it']}:</strong> {esc(t['skills_it'])}</div>
    <div class="skill-row"><strong>{labels['soft']}:</strong> {esc(t['skills_soft'])}</div>
    <div class="skill-row"><strong>{labels['lang']}:</strong> {esc(t['skills_languages'])}</div>
  </section>
</body></html>"""


def render_cover_letter_html(profile, t):
    is_de = t.get("language", "de") == "de"
    today = datetime.now().strftime("%d.%m.%Y")
    closing = "Mit freundlichen Grüßen" if is_de else "Sincerely,"
    paragraphs = "".join(f"<p>{esc(p)}</p>" for p in t.get("cover_letter_paragraphs", []))

    return f"""<!DOCTYPE html>
<html lang="{esc(t.get('language', 'de'))}">
<head><meta charset="UTF-8" />
<style>
  @page {{ size: A4; margin: 20mm 20mm; }}
  body {{ font-family: "Segoe UI", Arial, Helvetica, sans-serif; color: #1f2937; font-size: 10.5pt; line-height: 1.55; margin: 0; }}
  .sender {{ border-bottom: 2px solid #1e3a5f; padding-bottom: 8px; margin-bottom: 22px; }}
  .sender h1 {{ font-size: 16pt; color: #1e3a5f; margin: 0 0 3px 0; }}
  .sender div {{ font-size: 9pt; color: #4b5563; }}
  .meta {{ display: flex; justify-content: space-between; margin-bottom: 24px; font-size: 10pt; }}
  .subject {{ font-weight: 700; font-size: 11pt; color: #1e3a5f; margin-bottom: 16px; }}
  p {{ margin: 0 0 12px 0; }}
  .sign {{ margin-top: 26px; }}
</style></head>
<body>
  <div class="sender">
    <h1>{esc(profile['name'])}</h1>
    <div>{esc(profile['address'])} | {esc(profile['phone'])} | {esc(profile['email'])}</div>
  </div>
  <div class="meta">
    <div><strong>{esc(t.get('company_name', ''))}</strong></div>
    <div>Chemnitz, {today}</div>
  </div>
  <div class="subject">{esc(t['cover_letter_subject'])}</div>
  <p>{esc(t.get('contact_person', 'Sehr geehrte Damen und Herren'))},</p>
  {paragraphs}
  <div class="sign">{closing}<br/><br/><strong>{esc(profile['name'])}</strong></div>
</body></html>"""


def html_to_pdf(browser, html_content, pdf_path):
    page = browser.new_page()
    page.set_content(html_content, wait_until="networkidle")
    page.pdf(path=pdf_path, format="A4", print_background=True)
    page.close()


def send_gmail_directly(to_email, subject, body, attachments):
    """SMTP દ્વારા સીધો જ મેઇલ PDF અટેચમેન્ટ સાથે મોકલે છે."""
    app_password = GMAIL_APP_PASSWORD.replace(" ", "").strip()
    if not app_password or "અહીં_મૂકો" in app_password:
        print("   -> Gmail App Password સેટ નથી, એટલે મેઇલ મોકલાયો નથી (PDF ફોલ્ડરમાં સેવ છે).")
        return

    msg = EmailMessage()
    msg["From"] = GMAIL_EMAIL
    msg["To"] = to_email
    msg["Subject"] = subject
    msg.set_content(body)

    for file_path in attachments:
        with open(file_path, "rb") as f:
            msg.add_attachment(
                f.read(),
                maintype="application",
                subtype="pdf",
                filename=os.path.basename(file_path),
            )

    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as smtp:
        smtp.login(GMAIL_EMAIL, app_password)
        smtp.send_message(msg)

    print(f"   -> મેઇલ ઓટોમેટિક મોકલાઈ ગયો: {to_email}")


def main():
    if not GEMINI_API_KEY or "અહીં_મૂકો" in GEMINI_API_KEY:
        print("ભૂલ: કૃપા કરીને job_bot.py માં ઉપર તમારી અસલી GEMINI_API_KEY મૂકો!")
        return

    profile = load_json(PROFILE_FILE, None)
    if not profile:
        print(f"ભૂલ: '{PROFILE_FILE}' ફાઇલ મળી નથી!")
        return

    client = genai.Client(api_key=GEMINI_API_KEY.strip())
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    new_jobs, seen = fetch_new_jobs()
    print(f"કુલ {len(new_jobs)} અસલી નવી જોબ્સ મળી.")

    if not new_jobs:
        return

    with sync_playwright() as p:
        browser = p.chromium.launch()
        for job in new_jobs:
            print(f"\nચેક કરી રહ્યો છું: {job['title']}")
            try:
                tailored = tailor_with_gemini(client, profile, job)
                score = tailored.get("match_score", 0)
                print(f"   સ્કોર: {score}/10 | કારણ: {tailored.get('reason', '')}")

                if score >= MIN_MATCH_SCORE:
                    folder_name = f"{datetime.now().strftime('%Y-%m-%d')}_{clean_filename(job['title'])}"
                    job_dir = os.path.join(OUTPUT_DIR, folder_name)
                    os.makedirs(job_dir, exist_ok=True)

                    cv_pdf = os.path.join(job_dir, "Lebenslauf_Yash_Trapasiya.pdf")
                    cl_pdf = os.path.join(job_dir, "Anschreiben_Yash_Trapasiya.pdf")

                    html_to_pdf(browser, render_cv_html(profile, tailored), cv_pdf)
                    html_to_pdf(browser, render_cover_letter_html(profile, tailored), cl_pdf)

                    with open(os.path.join(job_dir, "job_info.txt"), "w", encoding="utf-8") as f:
                        f.write(f"Title: {job['title']}\nURL: {job['url']}\nEmail: {job['apply_email']}\n")
                        f.write(f"Score: {score}/10\nReason: {tailored.get('reason', '')}\n\n")
                        f.write(f"Subject: {tailored['cover_letter_subject']}\n\n{tailored['email_body']}\n")

                    print(f"   -> CV & Cover Letter PDF સેવ થયા: {job_dir}")

                    if job["apply_email"]:
                        send_gmail_directly(
                            job["apply_email"],
                            tailored["cover_letter_subject"],
                            tailored["email_body"],
                            [cv_pdf, cl_pdf],
                        )
                    else:
                        print(f"   -> ઈમેઈલ નથી મળ્યો (એક્સટર્નલ લિંક હોઈ શકે): {job['url']}")

                seen.add(job["url"])
                save_json(SEEN_FILE, list(seen))
                time.sleep(2)

            except Exception as e:
                print(f"   પ્રોસેસ કરવામાં ભૂલ: {e}")

        browser.close()


if __name__ == "__main__":
    main()
