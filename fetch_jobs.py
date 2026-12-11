"""Scan JSearch for relevant jobs, score against resume, alert via Telegram + email."""
import os, re, json, time, requests
from datetime import datetime

KEY = os.environ.get("RAPIDAPI_KEY")
ADZ_ID = os.environ.get("ADZUNA_APP_ID")
ADZ_KEY = os.environ.get("ADZUNA_APP_KEY")
RESEND_KEY = os.environ.get("RESEND_API_KEY")
TG_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")
TG_CHAT = os.environ.get("TELEGRAM_CHAT_ID")
EMAIL_TO = os.environ.get("EMAIL_TO", "jayatheertharanganathan@gmail.com")

ROLES = ["Data Analyst", "BI Analyst", "Reporting Analyst", "Research Analyst", "Product Analyst",
         "Power BI Developer", "Power BI Analyst", "Junior Data Analyst"]
CITIES = ["Bengaluru", "Chennai"]
THRESHOLD = int(os.environ.get("THRESHOLD", 65))
MAX_EXP_MONTHS = 36          # skip roles demanding more than 3 years
EXCLUDE_TITLE = re.compile(r"\b(senior|sr\.?|lead|manager|head|principal|director|architect)\b", re.I)
TARGET_TITLE = re.compile(r"(data analyst|bi analyst|business intelligence|product analyst|power ?bi|reporting analyst|research analyst|mis analyst|analytics)", re.I)
CORE = {"SQL": r"\bsql\b|mysql|postgres", "Power BI": r"power ?bi", "Python": r"\bpython\b|pandas", "Excel": r"\bexcel\b"}
EXTRA = {"DAX": r"\bdax\b", "Power Query": r"power query", "Pandas": r"pandas", "ETL": r"\betl\b",
         "KPI": r"\bkpis?\b", "Dashboards": r"dashboard", "Data cleaning": r"data (cleaning|cleansing|validation)",
         "Data modeling": r"data model", "Window functions": r"window function", "Statistics": r"statistic"}
LOCS = re.compile(r"bengaluru|bangalore|chennai", re.I)
DOCS = os.path.join(os.path.dirname(__file__), "docs")
NOW = time.time()


def load(name, default):
    try:
        with open(os.path.join(DOCS, name)) as f:
            return json.load(f)
    except Exception:
        return default


def save(name, data):
    os.makedirs(DOCS, exist_ok=True)
    with open(os.path.join(DOCS, name), "w") as f:
        json.dump(data, f, indent=1)


def fetch(query):
    if not KEY:
        return []
    headers = {"X-RapidAPI-Key": KEY, "X-RapidAPI-Host": "jsearch.p.rapidapi.com"}
    params = {"query": query, "num_pages": "1", "country": "in", "date_posted": "today"}
    for path in ("/search-v2", "/search"):          # JSearch's newer endpoint first, old one as fallback
        r = requests.get("https://jsearch.p.rapidapi.com" + path, headers=headers, params=params, timeout=40)
        if r.status_code == 404:
            continue
        if r.status_code != 200:
            print(f"[warn] jsearch {query!r}: HTTP {r.status_code} {r.text[:120]}")
            return []
        data = r.json().get("data") or []
        if isinstance(data, dict):                   # tolerate a nested response shape
            data = data.get("jobs") or data.get("results") or []
        return data
    print(f"[warn] jsearch {query!r}: both /search-v2 and /search returned 404")
    return []


def fetch_adzuna(role, city):
    """Adzuna India results, converted to the same shape as JSearch jobs."""
    if not (ADZ_ID and ADZ_KEY):
        return []
    where = "Bangalore" if city.lower().startswith("beng") else city
    r = requests.get("https://api.adzuna.com/v1/api/jobs/in/search/1",
                     params={"app_id": ADZ_ID, "app_key": ADZ_KEY, "what": role, "where": where,
                             "max_days_old": 1, "sort_by": "date", "results_per_page": 30,
                             "content-type": "application/json"}, timeout=40)
    if r.status_code != 200:
        print(f"[warn] adzuna {role!r}/{city}: HTTP {r.status_code} {r.text[:120]}")
        return []
    out = []
    for a in r.json().get("results") or []:
        try:
            ts = int(datetime.fromisoformat(a["created"].replace("Z", "+00:00")).timestamp())
        except Exception:
            ts = 0
        est = str(a.get("salary_is_predicted")) == "1"
        out.append({
            "job_id": "adz-" + str(a.get("id")),
            "job_title": re.sub(r"<[^>]+>", "", a.get("title") or ""),
            "employer_name": (a.get("company") or {}).get("display_name"),
            "job_city": (a.get("location") or {}).get("display_name"),
            "job_state": "",
            "job_description": re.sub(r"<[^>]+>", "", a.get("description") or ""),
            "job_apply_link": a.get("redirect_url"),
            "job_posted_at_timestamp": ts,
            "job_publisher": "Adzuna",
            "job_is_remote": False,
            "job_employment_type": a.get("contract_time") or "",
            "job_min_salary": None if est else a.get("salary_min"),
            "job_max_salary": None if est else a.get("salary_max"),
            "job_salary_currency": "INR", "job_salary_period": "year",
        })
    return out


def score(j):
    """Return (score, matched_skills) or None if the job is filtered out."""
    title = j.get("job_title") or ""
    text = f"{title} {j.get('job_description') or ''}".lower()
    city = f"{j.get('job_city') or ''} {j.get('job_state') or ''}"
    if j.get("job_is_remote") or EXCLUDE_TITLE.search(title) or not LOCS.search(city):
        return None
    months = (j.get("job_required_experience") or {}).get("required_experience_in_months")
    if months and months > MAX_EXP_MONTHS:
        return None
    core = [k for k, p in CORE.items() if re.search(p, text)]
    extra = [k for k, p in EXTRA.items() if re.search(p, text)]
    skills = 40 * len(core) / len(CORE) + 20 * min(len(extra), 5) / 5            # max 60
    if j.get("job_publisher") == "Adzuna":                                      # Adzuna sends only a short snippet
        skills = min(60, skills * 1.5)
    t = 20 if TARGET_TITLE.search(title) else (10 if "analyst" in title.lower() else 0)  # max 20
    e = 10 if months is not None else 7                                           # max 10
    loc = 10                                                                      # city matched above
    return round(skills + t + e + loc), core + extra


def salary(j):
    lo, hi, cur = j.get("job_min_salary"), j.get("job_max_salary"), j.get("job_salary_currency") or ""
    if not (lo or hi):
        return ""
    per = (j.get("job_salary_period") or "").lower()
    return f"{cur} {int(lo):,} - {int(hi):,}".replace(" - 0", "").strip() + (f" / {per}" if per else "") if lo and hi else f"{cur} {int(lo or hi):,}"


def posted_ts(j):
    return j.get("job_posted_at_timestamp") or 0


def telegram(text):
    ok = True
    for i in range(0, len(text), 3900):
        r = requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                          json={"chat_id": TG_CHAT, "text": text[i:i + 3900], "disable_web_page_preview": True}, timeout=30)
        if r.status_code >= 300:
            print("[warn] telegram:", r.status_code, r.text[:150])
            ok = False
    return ok


def email(subject, html):
    r = requests.post("https://api.resend.com/emails",
                      headers={"Authorization": f"Bearer {RESEND_KEY}"},
                      json={"from": "Job Alerts <onboarding@resend.dev>", "to": [EMAIL_TO], "subject": subject, "html": html},
                      timeout=30)
    if r.status_code >= 300:
        print("[warn] resend:", r.status_code, r.text[:150])
    return r.status_code < 300


def main():
    seen = set(load("seen.json", []))
    store = {j["id"]: j for j in load("jobs.json", [])}
    new_matches = []
    from collections import Counter
    stats = Counter()
    for role in ROLES:
        for city in CITIES:
            batches = [("jsearch", fetch(f"{role} jobs in {city}, India")), ("adzuna", fetch_adzuna(role, city))]
            for src, batch in batches:
              for j in batch:
                stats[src + "_fetched"] += 1
                jid = j.get("job_id")
                ts = posted_ts(j)
                if not jid or (ts and NOW - ts > 86400):
                    stats[src + "_too_old"] += 1
                    continue
                res = score(j)
                if not res:
                    stats[src + "_filtered_out"] += 1   # remote / senior title / outside cities / >3 yrs
                    continue
                stats[src + "_kept"] += 1
                s, skills = res
                rec = {"id": jid, "title": j.get("job_title"), "company": j.get("employer_name"),
                       "city": j.get("job_city"), "source": j.get("job_publisher"),
                       "link": j.get("job_apply_link"), "posted": ts, "score": s, "skills": skills,
                       "type": (j.get("job_employment_type") or "").replace("_", " ").title(),
                       "exp": (j.get("job_required_experience") or {}).get("required_experience_in_months"),
                       "salary": salary(j), "logo": j.get("employer_logo"),
                       "desc": re.sub(r"\s+", " ", j.get("job_description") or "")[:700]}
                if s >= 30:
                    store[jid] = rec
                if s >= THRESHOLD and jid not in seen and jid not in {m["id"] for m in new_matches}:
                    new_matches.append(rec)
            time.sleep(1)

    print("stats:", dict(stats))
    new_matches.sort(key=lambda m: m["posted"], reverse=True)   # newest first
    if new_matches:
        lines = [f"{m['score']}% | {m['title']} @ {m['company']} ({m['city']}) via {m['source']}\n{m['link']}" for m in new_matches]
        sent = False
        if TG_TOKEN and TG_CHAT:
            sent = telegram(f"{len(new_matches)} new job match(es)\n\n" + "\n\n".join(lines))
        if RESEND_KEY:
            rows = "".join(f"<p><b>{m['score']}%</b> – <a href='{m['link']}'>{m['title']}</a> at {m['company']} ({m['city']}, {m['source']})<br>"
                           f"<small>Matched: {', '.join(m['skills'])}</small></p>" for m in new_matches)
            sent = email(f"{len(new_matches)} new job match(es)", rows) or sent
        if sent:
            seen.update(m["id"] for m in new_matches)

    cutoff = NOW - 7 * 86400
    jobs = sorted((j for j in store.values() if j["posted"] >= cutoff or not j["posted"]), key=lambda j: j["posted"], reverse=True)
    save("jobs.json", jobs)
    save("seen.json", sorted(seen))
    print(f"done: {len(new_matches)} new alerts, {len(jobs)} jobs on dashboard")


if __name__ == "__main__":
    main()
