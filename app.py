from dotenv import load_dotenv
load_dotenv()

from flask import Flask, session, render_template, request, redirect, url_for, jsonify, send_file, Response
import sqlite3
import secrets
import re
import json
import csv
import io
from collections import Counter
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
from google_auth_oauthlib.flow import Flow
import requests
import os
import random
import time
import uuid
import smtplib
from email.mime.text import MIMEText
from ocr import extract_text, ocr_image
from groq_ai import analyze_resume, analyze_job_fit, analyze_resume_for_ranking, parse_score, _fallback_name_from_filename

app = Flask(__name__)

UPLOAD_FOLDER = "uploads"

app.config["UPLOAD_FOLDER"] = UPLOAD_FOLDER
os.makedirs(UPLOAD_FOLDER, exist_ok=True)

os.environ["OAUTHLIB_INSECURE_TRANSPORT"] = "1"

GOOGLE_CLIENT_SECRETS_FILE = {
    "web": {
        "client_id": os.getenv("client_id"),
        "project_id": os.getenv("project_id"),
        "auth_uri": os.getenv("auth_uri"),
        "token_uri": os.getenv("token_uri"),
        "auth_provider_x509_cert_url": os.getenv("auth_provider_x509_cert_url"),
        "client_secret": os.getenv("client_secret"),
        "redirect_uris": [os.getenv("redirect_uri")]
    }
}

SCOPES = [
    "https://www.googleapis.com/auth/userinfo.profile",
    "https://www.googleapis.com/auth/userinfo.email",
    "openid"
]

REDIRECT_URI = os.getenv("redirect_uri") 

# Strong secret key
app.secret_key = os.getenv("secret_key")

DATABASE = "database.db"

# -------------------------------
# Create Database & Table
# -------------------------------

def init_db():
    conn = sqlite3.connect(DATABASE)
    cursor = conn.cursor()

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT UNIQUE NOT NULL,
            password TEXT,
            provider TEXT NOT NULL
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS uploads (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            file_path TEXT,
            uploaded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS ranking_sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_email TEXT NOT NULL,
            job_title TEXT NOT NULL,
            job_description TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS resume_rankings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id INTEGER NOT NULL,
            user_email TEXT NOT NULL,
            file_name TEXT NOT NULL,
            candidate_name TEXT NOT NULL,
            candidate_email TEXT DEFAULT '',
            score INTEGER NOT NULL DEFAULT 0,
            matched_skills TEXT NOT NULL DEFAULT '[]',
            missing_skills TEXT NOT NULL DEFAULT '[]',
            summary TEXT DEFAULT '',
            suggestions TEXT DEFAULT '[]',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (session_id) REFERENCES ranking_sessions(id) ON DELETE CASCADE
        )
    """)

    conn.commit()
    conn.close()


def get_db_connection():
    conn = sqlite3.connect(DATABASE)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn

init_db()

# -------------------------------
# Home Page
# -------------------------------

@app.route("/")
@app.route("/index.html")
def index():
    conn = sqlite3.connect(DATABASE)
    curr = conn.cursor()
    curr.execute("SELECT COUNT(*) FROM users;")
    total_users = curr.fetchone()[0]
    curr.execute("SELECT COUNT(*) FROM uploads;")
    resumes_analyzed = curr.fetchone()[0]
    conn.close()
    return render_template("index.html", total_users=total_users, resumes_analyzed=resumes_analyzed)


# -------------------------------
# Sign Up
# -------------------------------

@app.route("/signup", methods=["GET", "POST"])
def signup():
    if request.method == "POST":

        email = request.form["email"].strip()
        password = request.form["password"]

        email_pattern = r"^[\w\.-]+@[\w\.-]+\.\w+$"

        if not re.match(email_pattern, email):
            return render_template("signup.html", error="Invalid email format")

        password_pattern = r"^(?=.*[a-z])(?=.*[A-Z])(?=.*\d)(?=.*[@$!%*?&]).{8,}$"
        if not re.match(password_pattern, password):
            return render_template(
                "signup.html",
                error="Password must be at least 8 characters long and include uppercase, lowercase, number, and special character"
            )
        # Hash password
        hashed_password = generate_password_hash(password)

        conn = sqlite3.connect(DATABASE)
        cursor = conn.cursor()

        try:
            cursor.execute(
                "INSERT INTO users (email, password, provider) VALUES (?, ?, ?)",
                (email, hashed_password, "signup")
            )
            conn.commit()

            return redirect(url_for("signin"))

        except sqlite3.IntegrityError:
            return render_template("signup.html", error="Email already exists")

        finally:
            conn.close()

    return render_template("signup.html")


# -------------------------------
# Sign In
# -------------------------------

@app.route("/signin", methods=["GET", "POST"])
def signin():

    if request.method == "POST":

        email = request.form["email"].strip()
        password = request.form["password"]

        conn = sqlite3.connect(DATABASE)
        cursor = conn.cursor()

        cursor.execute("SELECT * FROM users WHERE email = ?", (email,))
        user = cursor.fetchone()

        conn.close()

        if user and check_password_hash(user[2], password):

            session["user"] = email
            return redirect(url_for("home"))

        else:
            return render_template("signin.html", error="Invalid email or password")

    return render_template("signin.html")


# -------------------------------
# Forgot Password
# -------------------------------

@app.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():

    if request.method == "POST":

        email = request.form["email"].strip()
        
        email_pattern = r"^[\w\.-]+@[\w\.-]+\.\w+$"

        if not re.match(email_pattern, email):
            return render_template("forgot-password.html", error="Invalid email format")

        conn = sqlite3.connect(DATABASE)
        cursor = conn.cursor()

        cursor.execute("SELECT * FROM users WHERE email = ?", (email,))
        user = cursor.fetchone()

        conn.close()

        if user:
            otp = random.randint(100000, 999999)
            session["reset_email"] = email
            session["otp"] = str(otp)
            session["otp_time"] = time.time()
            session["resend_count"] = 0
            send_otp(email, otp)
            return redirect(url_for("verify"))


        else:
            return render_template("forgot-password.html", error="Email not found")

    return render_template("forgot-password.html")

# -------------------------------
# OTP Email Sender
# -------------------------------

def send_otp(to_email, otp):
    sender_email = os.getenv("EMAIL_USER")
    sender_password = os.getenv("EMAIL_PASS")

    print("DEBUG EMAIL:", sender_email)
    print("DEBUG PASS:", sender_password)

    msg = MIMEText(f"Your OTP for password reset is: {otp}")
    msg["Subject"] = "Password Reset OTP"
    msg["From"] = sender_email
    msg["To"] = to_email

    server = smtplib.SMTP("smtp.gmail.com", 587)
    server.starttls()
    server.login(sender_email, sender_password)
    server.send_message(msg)
    server.quit()

@app.route("/verify", methods=["GET", "POST"])
def verify():
    if request.method == "POST":
        user_otp = request.form["otp"]

        if time.time() - session.get("otp_time", 0) > 300:
            return render_template("verify.html", error="OTP Expired")

        if user_otp == session.get("otp"):
            return render_template("new-pass.html", email=session.get("reset_email"))
        else:
            return render_template("verify.html", error="Invalid OTP")

    return render_template("verify.html")

# -------------------------------
# Resend OTP Route
# -------------------------------

@app.route("/resend_otp")
def resend_otp():

    if "reset_email" not in session:
        return redirect(url_for("forgot-password"))

    # Limit resend attempts
    if session.get("resend_count", 0) >= 3:
        return "Maximum resend attempts reached."

    # Prevent resend before 30 seconds
    if time.time() - session.get("otp_time", 0) < 30:
        return "Please wait before requesting again."

    email = session["reset_email"]
    otp = random.randint(100000, 999999)

    session["otp"] = str(otp)
    session["otp_time"] = time.time()
    session["resend_count"] += 1

    send_otp(email, otp)

    return redirect(url_for("verify"))

# -------------------------------
# New Password
# -------------------------------

@app.route("/new-pass", methods=["POST"])
def new_pass():
    if "reset_email" not in session:
        return redirect(url_for("forgotpass"))

    email = session.get("reset_email")

    new_password = request.form["password"]
    confirm_password = request.form["confirm_password"]

    password_pattern = r"^(?=.*[a-z])(?=.*[A-Z])(?=.*\d)(?=.*[@$!%*?&]).{8,}$"

    if new_password != confirm_password:
        return render_template(
            "new-pass.html",
            email=email,
            error="Passwords do not match"
        )

    if not re.match(password_pattern, new_password):
        return render_template(
            "new-pass.html",
            email=email,
            error="Password must be at least 8 characters long and include uppercase, lowercase, number, and special character"
            )

    if email:

        hashed_password = generate_password_hash(new_password)

        conn = sqlite3.connect(DATABASE)
        cursor = conn.cursor()

        cursor.execute(
            "UPDATE users SET password = ? WHERE email = ?",
            (hashed_password, email)
        )

        conn.commit()
        conn.close()

        session.pop("reset_email", None)

        session["user"] = email
        return redirect(url_for("home"))

    else:
        return redirect(url_for("forgot_password"),email=email)


@app.route("/google-login")
def google_login():

    flow = Flow.from_client_config(
        GOOGLE_CLIENT_SECRETS_FILE,
        scopes=SCOPES,
        redirect_uri=REDIRECT_URI
    )

    authorization_url, state = flow.authorization_url(
        access_type="offline",
        include_granted_scopes="true"
    )

    # Save state
    session["state"] = state

    # Save PKCE code verifier
    session["code_verifier"] = flow.code_verifier

    return redirect(authorization_url)


@app.route("/callback")
def callback():

    if "error" in request.args:
        return render_template("signin.html", error="Google authentication failed")

    state = session.get("state")

    if not state:
        return redirect(url_for("signin"))

    flow = Flow.from_client_config(
        GOOGLE_CLIENT_SECRETS_FILE,
        scopes=SCOPES,
        state=session["state"],
        redirect_uri=REDIRECT_URI
    )

    # Restore PKCE code verifier
    flow.code_verifier = session["code_verifier"]

    flow.fetch_token(authorization_response=request.url)

    credentials = flow.credentials

    response = requests.get(
        "https://www.googleapis.com/oauth2/v1/userinfo",
        params={"access_token": credentials.token}
    )

    user_info = response.json()

    email = user_info["email"]

    conn = sqlite3.connect(DATABASE)
    cursor = conn.cursor()

    cursor.execute("SELECT id FROM users WHERE email = ?", (email,))
    user = cursor.fetchone()

    if not user:
        cursor.execute("""
            INSERT INTO users (email, password, provider)
            VALUES (?, ?, ?)
        """, (email,"", "google"))
        conn.commit()

        session["reset_email"] = email
        conn.close()
        return render_template("new-pass.html",email = email)

    cursor.execute("SELECT password FROM users WHERE email = ?", (email,))
    row = cursor.fetchone()

    if row is None or row[0] is None:
        session["reset_email"] = email
        conn.close()
        return render_template("new-pass.html",email = email)

    conn.close()

    session["user"] = email
    session["provider"] = "google"

    return redirect(url_for("home"))

# -------------------------------
# Ranking & Upload Helpers
# -------------------------------

def derive_job_title(job_description, provided_title=""):
    """Use provided job title or derive a concise title from the job description."""
    title = (provided_title or "").strip()
    if title:
        return title[:100]
    for line in (job_description or "").splitlines():
        cleaned = re.sub(r"^[\-\*\•\d\.\)\s]+", "", line).strip()
        if cleaned:
            return cleaned[:60] + ("..." if len(cleaned) > 60 else "")
    return "Untitled Role"


def extract_and_validate_resume(file_storage, max_length=6000):
    """Save uploaded file briefly, extract text, validate resume content, and record upload."""
    if not file_storage or not file_storage.filename:
        return None, "No file selected"

    display_name = os.path.basename(file_storage.filename)
    lower_name = display_name.lower()
    if not (lower_name.endswith(".pdf") or lower_name.endswith((".png", ".jpg", ".jpeg"))):
        return None, "Unsupported file type (allowed: PDF, PNG, JPG, JPEG)"

    safe_name = secure_filename(display_name) or "resume"
    unique_name = f"{uuid.uuid4()}_{safe_name}"
    path = os.path.join(app.config["UPLOAD_FOLDER"], unique_name)

    try:
        file_storage.save(path)

        if lower_name.endswith(".pdf"):
            text = extract_text(path)
        else:
            text = ocr_image(path)

        if len(text) > max_length:
            return None, "Resume text exceeds maximum length."

        if not is_resume_text(text):
            return None, "Uploaded file is not a valid resume."

        conn = get_db_connection()
        try:
            conn.execute("INSERT INTO uploads (file_path) VALUES (?)", (unique_name,))
            conn.commit()
        finally:
            conn.close()

        return text, None
    except Exception as exc:
        return None, f"Failed to read file: {str(exc)}"
    finally:
        if os.path.exists(path):
            try:
                os.remove(path)
            except OSError:
                pass


def _parse_json_list(raw_value):
    if not raw_value:
        return []
    if isinstance(raw_value, list):
        return raw_value
    try:
        parsed = json.loads(raw_value)
        return parsed if isinstance(parsed, list) else []
    except (TypeError, ValueError):
        return []


def get_user_ranking_sessions(user_email):
    """Fetch all saved ranking sessions for a user with aggregate stats."""
    conn = get_db_connection()
    try:
        rows = conn.execute(
            """
            SELECT
                rs.id,
                rs.job_title,
                rs.job_description,
                rs.created_at,
                COUNT(rr.id) AS candidate_count,
                COALESCE(MAX(rr.score), 0) AS top_score,
                ROUND(COALESCE(AVG(rr.score), 0), 1) AS avg_score
            FROM ranking_sessions rs
            LEFT JOIN resume_rankings rr ON rr.session_id = rs.id
            WHERE rs.user_email = ?
            GROUP BY rs.id
            ORDER BY rs.created_at DESC, rs.id DESC
            """,
            (user_email,),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def get_ranked_resumes_for_session(session_id, user_email):
    """Fetch a ranking session and its ranked candidates sorted by score descending."""
    if not session_id:
        return None
    conn = get_db_connection()
    try:
        sess_row = conn.execute(
            """
            SELECT id, user_email, job_title, job_description, created_at
            FROM ranking_sessions
            WHERE id = ? AND user_email = ?
            """,
            (session_id, user_email),
        ).fetchone()
        if not sess_row:
            return None

        candidate_rows = conn.execute(
            """
            SELECT id, session_id, file_name, candidate_name, candidate_email,
                   score, matched_skills, missing_skills, summary, suggestions, created_at
            FROM resume_rankings
            WHERE session_id = ? AND user_email = ?
            """,
            (session_id, user_email),
        ).fetchall()

        candidates = []
        missing_counter = Counter()
        for row in candidate_rows:
            matched = _parse_json_list(row["matched_skills"])
            missing = _parse_json_list(row["missing_skills"])
            suggestions = _parse_json_list(row["suggestions"])
            for skill in missing:
                missing_counter[skill] += 1
            candidates.append({
                "id": row["id"],
                "session_id": row["session_id"],
                "file_name": row["file_name"],
                "candidate_name": row["candidate_name"],
                "candidate_email": row["candidate_email"] or "",
                "score": int(row["score"] or 0),
                "matched_skills": matched,
                "missing_skills": missing,
                "summary": row["summary"] or "",
                "suggestions": suggestions,
                "created_at": row["created_at"],
            })

        candidates.sort(
            key=lambda c: (-c["score"], -len(c["matched_skills"]), len(c["missing_skills"]), c["id"])
        )
        for idx, candidate in enumerate(candidates, start=1):
            candidate["rank"] = idx

        total = len(candidates)
        top_score = candidates[0]["score"] if total else 0
        avg_score = round(sum(c["score"] for c in candidates) / total, 1) if total else 0
        top_candidate = candidates[0]["candidate_name"] if total else "-"
        common_missing = [skill for skill, _ in missing_counter.most_common(5)]

        session_data = dict(sess_row)
        session_data["candidates"] = candidates
        session_data["stats"] = {
            "total": total,
            "top_score": top_score,
            "avg_score": avg_score,
            "top_candidate": top_candidate,
            "common_missing": common_missing,
        }
        return session_data
    finally:
        conn.close()


def save_multi_resume_rankings(user_email, files, job_description, job_title="", existing_session_id=None):
    """Analyze multiple uploaded resumes against a job description and persist rankings."""
    clean_jd = (job_description or "").strip()
    target_session_id = existing_session_id

    conn = get_db_connection()
    try:
        if target_session_id:
            existing_row = conn.execute(
                "SELECT id, job_description FROM ranking_sessions WHERE id = ? AND user_email = ?",
                (target_session_id, user_email),
            ).fetchone()
            if not existing_row:
                return None, 0, [], "Selected ranking session was not found."
            if not clean_jd:
                clean_jd = existing_row["job_description"]
    finally:
        conn.close()

    if not clean_jd:
        return None, 0, [], "Please enter a job description."

    valid_files = [f for f in files if f and f.filename]
    if not valid_files:
        return target_session_id, 0, [], "Please select at least one resume file."

    ranked_results = []
    warnings = []

    for file_storage in valid_files:
        display_name = os.path.basename(file_storage.filename)
        text, err = extract_and_validate_resume(file_storage, max_length=30000)
        if err:
            warnings.append({"filename": display_name, "reason": err})
            continue

        result = analyze_resume_for_ranking(text, clean_jd, display_name)
        if result.get("error"):
            warnings.append({"filename": display_name, "reason": result["error"]})
            continue

        ranked_results.append({
            "file_name": display_name,
            "candidate_name": result["candidate_name"],
            "candidate_email": result.get("candidate_email", ""),
            "score": result["score"],
            "matched_skills": result["matched_skills"],
            "missing_skills": result["missing_skills"],
            "summary": result.get("summary", ""),
            "suggestions": result.get("suggestions", []),
        })

    if not ranked_results:
        first_reason = warnings[0]["reason"] if warnings else "No valid resumes could be analyzed."
        return target_session_id, 0, warnings, f"Could not rank uploaded resumes: {first_reason}"

    conn = get_db_connection()
    try:
        if not target_session_id:
            derived_title = derive_job_title(clean_jd, job_title)
            cur = conn.execute(
                "INSERT INTO ranking_sessions (user_email, job_title, job_description) VALUES (?, ?, ?)",
                (user_email, derived_title, clean_jd),
            )
            target_session_id = cur.lastrowid

        for item in ranked_results:
            conn.execute(
                """
                INSERT INTO resume_rankings (
                    session_id, user_email, file_name, candidate_name, candidate_email,
                    score, matched_skills, missing_skills, summary, suggestions
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    target_session_id,
                    user_email,
                    item["file_name"],
                    item["candidate_name"],
                    item["candidate_email"],
                    item["score"],
                    json.dumps(item["matched_skills"]),
                    json.dumps(item["missing_skills"]),
                    item["summary"],
                    json.dumps(item["suggestions"]),
                ),
            )
        conn.commit()
    finally:
        conn.close()

    return target_session_id, len(ranked_results), warnings, None


def save_single_job_fit_to_rankings(user_email, filename, job_description, jobanalysis):
    """Persist a single Job Fit upload into saved rankings under matching JD or a new session."""
    if not isinstance(jobanalysis, dict) or jobanalysis.get("error"):
        return None

    clean_jd = (job_description or "").strip()
    if not clean_jd:
        return None

    conn = get_db_connection()
    try:
        row = conn.execute(
            """
            SELECT id FROM ranking_sessions
            WHERE user_email = ? AND TRIM(job_description) = ?
            ORDER BY id DESC LIMIT 1
            """,
            (user_email, clean_jd),
        ).fetchone()

        if row:
            session_id = row["id"]
        else:
            cur = conn.execute(
                "INSERT INTO ranking_sessions (user_email, job_title, job_description) VALUES (?, ?, ?)",
                (user_email, derive_job_title(clean_jd), clean_jd),
            )
            session_id = cur.lastrowid

        matched = [str(s).strip() for s in jobanalysis.get("skill", []) if s and str(s).strip()]
        missing = [str(s).strip() for s in jobanalysis.get("missing_skills", []) if s and str(s).strip()]
        suggestions = [str(s).strip() for s in jobanalysis.get("Suggestions", []) if s and str(s).strip()]

        conn.execute(
            """
            INSERT INTO resume_rankings (
                session_id, user_email, file_name, candidate_name, candidate_email,
                score, matched_skills, missing_skills, summary, suggestions
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                session_id,
                user_email,
                os.path.basename(filename),
                _fallback_name_from_filename(filename),
                "",
                parse_score(jobanalysis.get("score", 0)),
                json.dumps(matched),
                json.dumps(missing),
                "",
                json.dumps(suggestions),
            ),
        )
        conn.commit()
        return session_id
    finally:
        conn.close()


def render_home(
    user_email,
    username,
    active_tab="dashboard",
    explicit_tab=False,
    selected_session_id=None,
    text=None,
    analysis=None,
    jobanalysis=None,
    error=None,
    ranking_warnings=None,
    ranking_success=None,
    ranking_error=None,
):
    ranking_sessions = get_user_ranking_sessions(user_email)
    if not selected_session_id and ranking_sessions:
        selected_session_id = ranking_sessions[0]["id"]
    selected_ranking = (
        get_ranked_resumes_for_session(selected_session_id, user_email)
        if selected_session_id
        else None
    )
    return render_template(
        "home.html",
        email=user_email,
        username=username,
        text=text,
        analysis=analysis,
        jobanalysis=jobanalysis,
        error=error,
        active_tab=active_tab,
        explicit_tab=explicit_tab,
        ranking_sessions=ranking_sessions,
        selected_ranking=selected_ranking,
        ranking_warnings=ranking_warnings or [],
        ranking_success=ranking_success,
        ranking_error=ranking_error,
    )


# -------------------------------
# Protected Home
# -------------------------------

@app.route("/home", methods=["GET", "POST"])
def home():

    # ==========================
    # Authentication Check
    # ==========================
    if "user" not in session:
        return redirect(url_for("signin"))

    user_email = session["user"]
    username = re.sub(r'\d+', '', user_email.split("@")[0]).capitalize()

    allowed_tabs = {"dashboard", "job-fit", "resume-ranking", "resume-builder"}
    requested_tab = request.args.get("tab")
    explicit_tab = requested_tab in allowed_tabs
    active_tab = requested_tab if explicit_tab else "dashboard"
    selected_session_id = request.args.get("session_id", type=int)

    ranking_warnings = session.pop("ranking_warnings", None)
    ranking_success = session.pop("ranking_success", None)
    ranking_error = session.pop("ranking_error", None)

    # ==========================
    # Default Variables
    # ==========================
    text = None
    analysis = None
    jobanalysis = None
    error = None

    # ==========================
    # Handle POST Request
    # ==========================
    if request.method == "POST":

        form_type = request.form.get("form_type")

        # ==========================
        # Multi-Resume Ranking
        # ==========================
        if form_type == "multi_ranking":
            files = request.files.getlist("resumes")
            if not files:
                files = request.files.getlist("resume")
            job_title = request.form.get("job_title", "")
            jobdesc = request.form.get("jobdesc", "")
            existing_session_id = request.form.get("existing_session_id", type=int)

            target_session_id, saved_count, warnings, err_msg = save_multi_resume_rankings(
                user_email=user_email,
                files=files,
                job_description=jobdesc,
                job_title=job_title,
                existing_session_id=existing_session_id,
            )

            if warnings:
                session["ranking_warnings"] = warnings
            if err_msg:
                session["ranking_error"] = err_msg
            elif saved_count > 0:
                noun = "resume" if saved_count == 1 else "resumes"
                session["ranking_success"] = f"Ranked and saved {saved_count} {noun} successfully."

            if target_session_id:
                return redirect(url_for("home", tab="resume-ranking", session_id=target_session_id))
            return redirect(url_for("home", tab="resume-ranking"))

        # ==========================
        # Job Fit Analysis (Single or Multi)
        # ==========================
        if form_type == "job_fit":
            active_tab = "job-fit"
            explicit_tab = True
            files = [f for f in request.files.getlist("resume") if f and f.filename]
            jobdesc = request.form.get("jobdesc", "")

            if not jobdesc or jobdesc.strip() == "":
                return render_home(
                    user_email,
                    username,
                    active_tab=active_tab,
                    explicit_tab=True,
                    error="Please enter a job description.",
                )

            if not files:
                return render_home(
                    user_email,
                    username,
                    active_tab=active_tab,
                    explicit_tab=True,
                    error="No file selected",
                )

            # If multiple resumes are uploaded in Job Fit, rank & save all of them
            if len(files) > 1:
                target_session_id, saved_count, warnings, err_msg = save_multi_resume_rankings(
                    user_email=user_email,
                    files=files,
                    job_description=jobdesc,
                )
                if warnings:
                    session["ranking_warnings"] = warnings
                if err_msg:
                    session["ranking_error"] = err_msg
                elif saved_count > 0:
                    session["ranking_success"] = f"Ranked and saved {saved_count} resumes successfully."
                if target_session_id:
                    return redirect(url_for("home", tab="resume-ranking", session_id=target_session_id))
                return redirect(url_for("home", tab="resume-ranking"))

            file = files[0]
            text, err = extract_and_validate_resume(file, max_length=6000)
            if err:
                return render_home(
                    user_email,
                    username,
                    active_tab=active_tab,
                    explicit_tab=True,
                    error=err,
                )

            jobanalysis = analyze_job_fit(text, jobdesc)
            print("DEBUG JOB FIT:", jobanalysis)
            saved_sid = save_single_job_fit_to_rankings(user_email, file.filename, jobdesc, jobanalysis)
            if saved_sid:
                selected_session_id = saved_sid

            return render_home(
                user_email,
                username,
                active_tab=active_tab,
                explicit_tab=True,
                selected_session_id=selected_session_id,
                text=text,
                jobanalysis=jobanalysis,
            )

        # ==========================
        # Resume Analysis (Dashboard)
        # ==========================
        active_tab = "dashboard"
        explicit_tab = True

        if "resume" not in request.files:
            return render_home(
                user_email,
                username,
                active_tab=active_tab,
                explicit_tab=True,
                error="No file uploaded",
            )

        file = request.files["resume"]
        text, err = extract_and_validate_resume(file, max_length=6000)
        if err:
            return render_home(
                user_email,
                username,
                active_tab=active_tab,
                explicit_tab=True,
                error=err,
            )

        analysis = analyze_resume(text)
        print("DEBUG ANALYSIS:", analysis)

    # ==========================
    # Final Render
    # ==========================
    return render_home(
        user_email,
        username,
        active_tab=active_tab,
        explicit_tab=explicit_tab,
        selected_session_id=selected_session_id,
        text=text,
        analysis=analysis,
        jobanalysis=jobanalysis,
        error=error,
        ranking_warnings=ranking_warnings,
        ranking_success=ranking_success,
        ranking_error=ranking_error,
    )


# -------------------------------
# Ranking Management & API Routes
# -------------------------------

@app.route("/api/rankings", methods=["GET"])
def api_list_rankings():
    if "user" not in session:
        return jsonify({"error": "Authentication required"}), 401
    user_email = session["user"]
    sessions = get_user_ranking_sessions(user_email)
    return jsonify({"sessions": sessions})


@app.route("/api/rankings/<int:session_id>", methods=["GET"])
def api_get_ranking_session(session_id):
    if "user" not in session:
        return jsonify({"error": "Authentication required"}), 401
    data = get_ranked_resumes_for_session(session_id, session["user"])
    if not data:
        return jsonify({"error": "Ranking session not found"}), 404
    return jsonify(data)


@app.route("/rankings/<int:session_id>/export", methods=["GET"])
def export_ranking_csv(session_id):
    if "user" not in session:
        return redirect(url_for("signin"))
    data = get_ranked_resumes_for_session(session_id, session["user"])
    if not data:
        return redirect(url_for("home", tab="resume-ranking"))

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([
        "Rank",
        "Candidate Name",
        "File Name",
        "Email",
        "Score (%)",
        "Matched Skills",
        "Missing Skills",
        "Summary",
    ])
    for cand in data["candidates"]:
        writer.writerow([
            cand["rank"],
            cand["candidate_name"],
            cand["file_name"],
            cand["candidate_email"],
            cand["score"],
            ", ".join(cand["matched_skills"]),
            ", ".join(cand["missing_skills"]),
            cand["summary"],
        ])

    csv_content = output.getvalue()
    output.close()
    safe_title = re.sub(r"[^a-zA-Z0-9_\-]+", "_", data["job_title"]).strip("_") or "rankings"
    return Response(
        csv_content,
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename={safe_title}_ranked.csv"},
    )


@app.route("/rankings/<int:session_id>/delete", methods=["POST"])
def delete_ranking_session(session_id):
    if "user" not in session:
        return redirect(url_for("signin"))
    conn = get_db_connection()
    try:
        conn.execute("DELETE FROM resume_rankings WHERE session_id = ? AND user_email = ?", (session_id, session["user"]))
        conn.execute("DELETE FROM ranking_sessions WHERE id = ? AND user_email = ?", (session_id, session["user"]))
        conn.commit()
    finally:
        conn.close()
    session["ranking_success"] = "Saved ranking session deleted."
    return redirect(url_for("home", tab="resume-ranking"))


@app.route("/rankings/item/<int:ranking_id>/delete", methods=["POST"])
def delete_ranking_item(ranking_id):
    if "user" not in session:
        return redirect(url_for("signin"))
    conn = get_db_connection()
    session_id = None
    try:
        row = conn.execute(
            "SELECT session_id FROM resume_rankings WHERE id = ? AND user_email = ?",
            (ranking_id, session["user"]),
        ).fetchone()
        if row:
            session_id = row["session_id"]
            conn.execute(
                "DELETE FROM resume_rankings WHERE id = ? AND user_email = ?",
                (ranking_id, session["user"]),
            )
            conn.commit()
    finally:
        conn.close()
    session["ranking_success"] = "Candidate removed from ranked list."
    if session_id:
        return redirect(url_for("home", tab="resume-ranking", session_id=session_id))
    return redirect(url_for("home", tab="resume-ranking"))

def is_resume_text(text):
    if not text or len(text.strip()) < 10:
        return False

    resume_keywords = [
        "experience", "work", "history", "employment", "job", "position",
        "education", "school", "university", "college", "degree", "bachelor", "master", "phd", "gpa", "academic",
        "skills", "technologies", "languages", "tools", "expertise",
        "projects", "activities", "publications", "leadership",
        "certifications", "certs", "awards", "courses",
        "linkedin", "github", "email", "phone", "contact", "address",
        "summary", "profile", "objective", "about"
    ]

    text_lower = text.lower()

    score = 0

    for word in resume_keywords:
        if word in text_lower:
            score += 1

    return score >= 2

@app.route("/builder")
def builder():
    return render_template("builder.html")

# -------------------------------
# AI Text Optimization Route
# -------------------------------

@app.route("/optimize-text", methods=["POST"])
def optimize_text_route():
    if "user" not in session:
        return jsonify({"error": "Please sign in to use AI optimizations."}), 401
        
    try:
        data = request.get_json()
        if not data or "text" not in data:
            return jsonify({"error": "Missing input text."}), 400
            
        text = data.get("text", "").strip()
        context_type = data.get("type", "experience")
        
        if not text:
            return jsonify({"optimized": ""})
            
        from groq_ai import optimize_text
        optimized = optimize_text(text, context_type)
        return jsonify({"optimized": optimized})
        
    except Exception as e:
        print("ROUTE AI ERROR:", str(e))
        return jsonify({"error": str(e)}), 500


# -------------------------------
# AI Resume Tailoring Route
# -------------------------------

@app.route("/tailor-resume", methods=["POST"])
def tailor_resume_route():
    if "user" not in session:
        return jsonify({"error": "Please sign in to use AI tailoring."}), 401
        
    try:
        data = request.get_json()
        if not data or "resumeData" not in data or "jobdesc" not in data:
            return jsonify({"error": "Missing input data."}), 400
            
        resume_data = data.get("resumeData")
        jobdesc = data.get("jobdesc").strip()
        
        if not jobdesc:
            return jsonify({"tailored": resume_data})
            
        from groq_ai import tailor_resume
        tailored_data = tailor_resume(resume_data, jobdesc)
        return jsonify({"tailored": tailored_data})
        
    except Exception as e:
        print("ROUTE AI TAILOR ERROR:", str(e))
        return jsonify({"error": str(e)}), 500


# -------------------------------
# AI Keyword Analysis Route
# -------------------------------

@app.route("/analyze-keywords", methods=["POST"])
def analyze_keywords_route():
    if "user" not in session:
        return jsonify({"error": "Please sign in to use keyword scanning."}), 401
        
    try:
        data = request.get_json()
        if not data or "resumeData" not in data or "jobdesc" not in data:
            return jsonify({"error": "Missing input data."}), 400
            
        resume_data = data.get("resumeData")
        jobdesc = data.get("jobdesc").strip()
        
        if not jobdesc:
            return jsonify({"matched": [], "missing": []})
            
        from groq_ai import analyze_keywords
        result = analyze_keywords(resume_data, jobdesc)
        return jsonify(result)
        
    except Exception as e:
        print("ROUTE AI KEYWORDS ERROR:", str(e))
        return jsonify({"error": str(e)}), 500


# -------------------------------
# Logout
# -------------------------------

@app.route("/logout")
def logout():

    session.clear()
    return redirect(url_for("index"))

# -------------------------------
# Run App
# -------------------------------

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)