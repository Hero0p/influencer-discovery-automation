"""Web dashboard: one Flask app serves the page and its JSON API from the same port.

Run it locally:  python -m outreach dashboard            -> http://127.0.0.1:8000
On Render:       gunicorn outreach.dashboard:app --workers 1 --threads 4

Routes
  GET  /                        the page (outreach/static/index.html)
  GET  /api/influencers         summary numbers and one short row per creator
  GET  /api/influencers/<id>    everything stored about one creator
  POST /api/discover            start a discovery run in the background
  GET  /api/discover            progress and report of the latest run
  GET  /download/<file>.csv     the CSV deliverables in data/

The Discover button runs the next few searches of the plan in config/niche.yaml
and then the same stages as the command line (measure, filter, classify,
enrich, export) on whatever is new. It runs in a background thread so the page
can show progress, and only one run can happen at a time.
"""

import json
import os
import threading
from contextlib import closing

from flask import Flask, abort, jsonify, send_from_directory

from outreach import classify, db, discovery, enrichment, export, filtering, metrics, youtube
from outreach.config import DATA_DIR, load_settings, load_yaml
from outreach.llm import LLMQuotaExhausted

app = Flask(__name__)  # serves outreach/static/ as well

CSV_FILES = {"influencers.csv", "messages.csv", "outreach_tracker.csv"}

# Columns sent for the table. The detail view loads the full row.
TABLE_COLUMNS = [
    "channel_id", "name", "profile_url", "status", "followers", "engagement_rate", "niche", "sub_niche",
    "brand_fit", "email", "instagram", "country", "last_upload_at", "discovered_at", "found_by",
    "message_status", "outreach_status", "sent",
]
# Never sent to the browser: send_to is the private demo inbox, uploads_playlist is internal.
PRIVATE_COLUMNS = {"send_to", "uploads_playlist"}


# ---------- pages and data ----------

@app.get("/")
def index():
    return app.send_static_file("index.html")


@app.get("/api/influencers")
def influencers():
    with closing(db.connect()) as conn:
        rows = conn.execute(f"SELECT {', '.join(TABLE_COLUMNS)}, reasons FROM creators WHERE name IS NOT NULL").fetchall()
        return jsonify(summary=summary(conn), influencers=[table_row(row) for row in rows])


def table_row(row):
    """One table row. The full list of reasons is replaced by the name of the first failed check."""
    creator = dict(row)
    reasons = json.loads(creator.pop("reasons") or "[]")
    failed = [reason for reason in reasons if reason.startswith("FAIL")]
    # "FAIL | Engagement: 0.8% is below the 2.0% minimum" -> "Engagement"
    creator["failed_check"] = failed[0].split("|", 1)[1].split(":", 1)[0].strip() if failed else None
    return creator


@app.get("/api/influencers/<channel_id>")
def influencer(channel_id):
    with closing(db.connect()) as conn:
        found = db.get_creators(conn, "channel_id = ?", (channel_id,))
    if not found:
        abort(404)
    creator = {name: value for name, value in found[0].items() if name not in PRIVATE_COLUMNS}
    # Video descriptions are long raw text used only for enrichment; the page shows each video's numbers.
    creator["recent_videos"] = [
        {
            "title": video["title"],
            "published_at": video["published_at"],
            "views": video["views"],
            "likes": video["likes"],
            "comments": video["comments"],
            "engagement": metrics.video_engagement(video),
        }
        for video in creator["recent_videos"]
    ]
    return jsonify(creator)


@app.get("/download/<name>")
def download(name):
    if name not in CSV_FILES:
        abort(404)
    return send_from_directory(DATA_DIR, name, as_attachment=True)


def summary(conn):
    """The numbers at the top of the page."""
    niche = load_yaml("niche.yaml")
    brand = load_yaml("brand.yaml")
    rules = niche["filters"]

    def count(where, params=()):
        return conn.execute(f"SELECT COUNT(*) FROM creators WHERE name IS NOT NULL AND {where}", params).fetchone()[0]

    plan = discovery.search_plan(niche)
    searches_done = sum(db.search_done(conn, label) for label, _, _ in plan)
    return {
        "niche": niche["name"],
        "platform": niche["platform"],
        "brand": brand["name"],
        "brand_is_demo": bool(brand.get("is_demo")),
        "discovered": count("1 = 1"),
        "in_range": count("followers BETWEEN ? AND ?", (rules["min_followers"], rules["max_followers"])),
        "shortlisted": count("status = 'PASS'"),
        "pending": count("status = 'PENDING'"),
        "rejected": count("status = 'FAIL'"),
        "with_email": count("status = 'PASS' AND email IS NOT NULL"),
        "messages": count("message_status = 'OK'"),
        "sent": count("sent = 'Yes'"),
        "searches_done": searches_done,
        "searches_left": len(plan) - searches_done,
        "searches_per_click": niche["discovery"].get("searches_per_click", 3),
        "rules": rules,
    }


# ---------- the Discover button ----------

# State of the latest discovery run. The page polls GET /api/discover while it runs.
job = {"running": False, "step": "", "report": None}
job_lock = threading.Lock()


@app.post("/api/discover")
def start_discovery():
    with job_lock:
        if job["running"]:
            return jsonify(job), 409
        job.update(running=True, step="Starting", report=None)
    threading.Thread(target=run_discovery, daemon=True).start()
    return jsonify(job), 202


@app.get("/api/discover")
def discovery_status():
    return jsonify(job)


def set_step(text):
    job["step"] = text
    print(f"[discover] {text}", flush=True)


def run_discovery():
    """Background thread: always ends with a report, even when something fails."""
    try:
        job["report"] = discover_more()
    except Exception as error:
        job["report"] = make_report("error", "Discovery stopped with an error", [f"{type(error).__name__}: {str(error)[:300]}"])
    finally:
        job.update(running=False, step="")


def discover_more():
    """Run the next searches, process the new channels, and describe what was found."""
    try:
        settings = load_settings()
    except SystemExit as error:  # load_settings stops on an unsafe or incomplete .env
        return make_report("error", "The settings are incomplete", [str(error)])
    if not settings.youtube_api_key:
        return make_report("error", "YOUTUBE_API_KEY is not set", ["Add it to .env, or to the environment on Render."])

    with closing(db.connect()) as conn:
        todo = discovery.pending_searches(settings, conn)
        if not todo:
            return make_report("info", "No searches left to run", [
                "Every query in config/niche.yaml has already been searched in every order.",
                "Add new queries there to discover more creators.",
            ])

        per_click = settings.niche["discovery"].get("searches_per_click", 3)
        planned = [label for label, _, _ in todo[:per_click]]
        known = {row["channel_id"] for row in conn.execute("SELECT channel_id FROM creators")}
        notes = []

        try:
            set_step(f"Searching YouTube ({len(planned)} searches)")
            discovery.discover(settings, conn, max_searches=per_click)
            set_step("Measuring engagement of new channels in the follower range")
            discovery.measure(settings, conn)
        except youtube.QuotaExceeded:
            notes.append("YouTube's daily API quota ran out during this run. It resets at midnight Pacific time.")

        set_step("Applying the filter rules")
        filter_new_creators(settings, conn, known)

        if not settings.gemini_api_key:
            notes.append("GEMINI_API_KEY is not set, so channels that pass the rule checks wait for the AI check.")
        elif conn.execute("SELECT 1 FROM creators WHERE status = 'PENDING'").fetchone():
            set_step("AI niche and brand-fit check (Gemini)")
            try:
                classify.classify(settings, conn)
            except LLMQuotaExhausted:
                notes.append("Gemini's free quota is used up, so some channels wait for the AI check (status PENDING).")

        if conn.execute("SELECT 1 FROM creators WHERE status = 'PASS' AND enriched_at IS NULL").fetchone():
            set_step("Finding contact emails and social handles")
            enrichment.enrich(settings, conn)

        set_step("Updating the CSV files")
        export.export_csv(settings, conn)

        searches = [label for label in planned if db.search_done(conn, label)]
        new = [creator for creator in db.get_creators(conn, "name IS NOT NULL") if creator["channel_id"] not in known]
        searches_left = len(discovery.pending_searches(settings, conn))

    if not searches:
        return make_report("error", "YouTube's daily quota is used up", notes or ["No search could be run."])
    return describe_new_creators(new, searches, settings.niche["filters"], notes, searches_left)


def filter_new_creators(settings, conn, known):
    """Decide PASS/FAIL/PENDING for the new channels only.

    Creators already in the dataset keep their status: their activity was measured
    on an earlier day, and re-checking "last upload within 60 days" against today
    with those old numbers would drop creators who may well have uploaded since.
    """
    for creator in db.get_creators(conn, "name IS NOT NULL"):
        if creator["channel_id"] not in known:
            status, reasons = filtering.decide(creator, settings.niche)
            db.save_creator(conn, creator["channel_id"], status=status, reasons=reasons)


def describe_new_creators(new, searches, rules, notes, searches_left):
    """The report shown under the Discover button."""
    in_range = [creator for creator in new if filtering.check_followers(creator, rules)[0]]
    shortlisted = [creator for creator in new if creator["status"] == "PASS"]
    pending = [creator for creator in new if creator["status"] == "PENDING"]

    if shortlisted:
        kind, headline = "success", f"{plural(len(shortlisted), 'new influencer')} found and shortlisted"
    elif pending:
        kind, headline = "warning", f"{plural(len(pending), 'new channel')} still waiting for the remaining checks (PENDING)"
    elif new:
        kind, headline = "info", "No new influencers found: none of the new channels passed the filters"
    else:
        kind, headline = "info", "No new influencers found: every channel returned is already in the dataset"

    details = [
        f"Searches run: {', '.join(searches)}.",
        f"{plural(len(new), 'channel')} new to the dataset, {len(in_range)} inside the "
        f"{rules['min_followers']:,}-{rules['max_followers']:,} subscriber range.",
    ]
    if shortlisted:
        details.append("Shortlisted: " + ", ".join(creator["name"] for creator in shortlisted) + ".")
    if new:
        details.append("All new channels are in the table (New tab) with their filter results.")
    details += notes
    details.append(f"{plural(searches_left, 'search', 'searches')} left in the plan.")

    return make_report(kind, headline, details, new_ids=[creator["channel_id"] for creator in new])


def make_report(kind, headline, details, new_ids=()):
    """kind is success, warning, info or error; the page colours the report by it."""
    return {"kind": kind, "headline": headline, "details": details, "new_ids": list(new_ids), "finished_at": db.now()}


def plural(count, word, plural_word=None):
    return f"{count} {word if count == 1 else plural_word or word + 's'}"


def serve():
    """Local development server (python -m outreach dashboard)."""
    port = int(os.environ.get("PORT", 8000))
    print(f"Dashboard: http://127.0.0.1:{port}  (Ctrl+C to stop)")
    app.run(host="127.0.0.1", port=port)
