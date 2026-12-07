"""
BreastCare AI — MongoDB Atlas Edition
Roles: Receptionist → Doctor → Lab Technician → Doctor → Admin
Primary Model: AutoML-selected CNN (IDC histopathology) — only model used for diagnosis
Database: MongoDB Atlas Cloud
"""

from flask import (Flask, render_template, request, redirect,
                   url_for, session, flash, send_file, jsonify)
from flask_caching import Cache
from pymongo import MongoClient, DESCENDING
from bson import ObjectId
from bson.errors import InvalidId
import hashlib, secrets, os, json
from datetime import datetime, timedelta
from functools import wraps
from dotenv import load_dotenv
import re
import phonenumbers

# ── Absolute paths ────────────────────────────────────────────────────────────
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# Load environment variables from a single source of truth.
load_dotenv(os.path.join(BASE_DIR, '.env'), override=False)

app = Flask(__name__,
            template_folder=os.path.join(BASE_DIR, 'templates'),
            static_folder=os.path.join(BASE_DIR, 'static'))

app.secret_key = os.environ.get('SECRET_KEY', 'breastcare-ai-secret-2024')

# ── In-process cache (SimpleCache) ───────────────────────────────────────────
# No Redis/Memcached required — works out of the box.
# Timeouts:
#   user_profile  : 120 s  (changes rarely within a session)
#   unread_count  : 15 s   (near-realtime is fine)
#   dashboard     : 30 s   (stats can be slightly stale)
#   patient/user  : 60 s   (lookup tables change infrequently)
cache = Cache(app, config={
    'CACHE_TYPE':           'SimpleCache',
    'CACHE_DEFAULT_TIMEOUT': 60,
    'CACHE_THRESHOLD':       500,   # max items in memory
})

# On Render, use /tmp for uploads (ephemeral but writable)
# Locally, use static/uploads so images are served directly
IS_RENDER = os.environ.get('RENDER', False)
if IS_RENDER:
    app.config['UPLOAD_FOLDER']  = '/tmp/uploads'
    app.config['REPORTS_FOLDER'] = '/tmp/reports'
else:
    app.config['UPLOAD_FOLDER']  = os.path.join(BASE_DIR, 'static', 'uploads')
    app.config['REPORTS_FOLDER'] = os.path.join(BASE_DIR, 'static', 'reports')
os.makedirs(app.config['UPLOAD_FOLDER'],  exist_ok=True)
os.makedirs(app.config['REPORTS_FOLDER'], exist_ok=True)

# ── MongoDB Atlas Connection ───────────────────────────────────────────────────
MONGO_URI = os.environ.get('MONGO_URI', 'mongodb://localhost:27017/breastcare_ai')
MONGO_URI_DIRECT = os.environ.get('MONGO_URI_DIRECT')

MONGO_DB  = os.environ.get('MONGO_DB_NAME', 'breastcare_ai')

# Global variables for MongoDB connection
client = None
db = None
MONGO_OK = False
MONGO_ERROR = None

def connect_mongodb():
    """Establish MongoDB connection with retry logic."""
    global client, db, MONGO_OK, MONGO_ERROR
    
    try:
        import urllib.parse
        
        # Try primary URI first. If SRV/SSL fails and direct URI exists, fallback.
        uri_candidates = [MONGO_URI]
        if MONGO_URI_DIRECT:
            uri_candidates.append(MONGO_URI_DIRECT)

        last_error = None
        for idx, uri in enumerate(uri_candidates):
            parsed = urllib.parse.urlparse(uri)
            is_srv = parsed.scheme.startswith('mongodb+srv')
            is_local = parsed.hostname in ('localhost', '127.0.0.1')

            if is_local:
                current_client = MongoClient(
                    uri,
                    serverSelectionTimeoutMS=5000,
                    connectTimeoutMS=5000,
                    socketTimeoutMS=5000,
                    directConnection=True
                )
            else:
                # Atlas / SRV — no directConnection, no socketKeepAlive (removed in newer PyMongo)
                current_client = MongoClient(
                    uri,
                    serverSelectionTimeoutMS=12000,
                    connectTimeoutMS=12000,
                    socketTimeoutMS=30000,
                    retryWrites=True,
                    retryReads=True,
                    maxPoolSize=50,
                    minPoolSize=5
                )

            try:
                current_client.admin.command('ping')
                client = current_client
                db = client[MONGO_DB]
                if is_srv or not is_local:
                    print(f"[BreastCare AI] [OK] Connected to MongoDB Atlas - database: '{MONGO_DB}'")
                    if idx == 1:
                        print("[BreastCare AI] ℹ️  Connected using MONGO_URI_DIRECT fallback.")
                else:
                    print(f"[BreastCare AI] [OK] Connected to Local MongoDB - database: '{MONGO_DB}'")
                break
            except Exception as e:
                last_error = e
                if idx == 0 and MONGO_URI_DIRECT:
                    print("[BreastCare AI] [WARN] Primary MongoDB URI failed. Trying MONGO_URI_DIRECT fallback...")
                continue
        else:
            raise last_error
        
        MONGO_OK = True
        MONGO_ERROR = None
        return True
        
    except Exception as e:
        import traceback
        error_msg = str(e)
        
        # Provide helpful error messages
        if "DNS query name does not exist" in error_msg:
            print("[BreastCare AI] [ERROR] MongoDB Atlas DNS resolution failed.")
            print("[BreastCare AI]    Please check your MongoDB Atlas cluster name and URI.")
            print("[BreastCare AI]    To fix: Update MONGO_URI in .env with correct Atlas URI")
        elif "SSL handshake failed" in error_msg or "TLSV1_ALERT_INTERNAL_ERROR" in error_msg:
            print("[BreastCare AI] [ERROR] MongoDB Atlas TLS handshake failed.")
            print("[BreastCare AI]    Check Atlas Network Access (IP allowlist) and try MONGO_URI_DIRECT in .env.")
            print("[BreastCare AI]    Also ensure no VPN/antivirus/proxy is intercepting TLS traffic.")
        elif "Connection refused" in error_msg or "failed to connect" in error_msg:
            print("[BreastCare AI] [ERROR] Local MongoDB connection failed.")
            print("[BreastCare AI]    Please ensure MongoDB is installed and running locally.")
            print("[BreastCare AI]    To install: Download MongoDB Community Server")
        else:
            print(f"[BreastCare AI] [WARN] MongoDB connection failed: {error_msg}")
        
        print("[BreastCare AI]    Running in OFFLINE mode - data will not persist.")
        print("[BreastCare AI]    Full error traceback:")
        traceback.print_exc()
        
        client = None
        db = None
        MONGO_OK = False
        MONGO_ERROR = error_msg
        return False

# Start MongoDB connection in background — don't block app startup
import threading
import time

def _connect_background():
    """Connect to MongoDB in background thread — retries until success."""
    for attempt in range(5):
        if connect_mongodb():
            print(f"[BreastCare AI] [OK] MongoDB connected (attempt {attempt+1})")
            return
        print(f"[BreastCare AI] [WARN] MongoDB attempt {attempt+1} failed, retrying in 5s...")
        time.sleep(5)
    print("[BreastCare AI] [ERROR] All MongoDB connection attempts failed.")

# ── Startup connection strategy ───────────────────────────────────────────────
# On Render (and any cold-start environment) the very first HTTP request can
# arrive before a background thread finishes connecting, causing a 500 that
# disappears on refresh.  Fix: attempt a synchronous connect first (up to 15 s).
# If it succeeds we're done.  If it fails (e.g. local dev with no Mongo), fall
# back to the background retry thread so the app still starts rather than
# hanging indefinitely.
_SYNC_TIMEOUT = 15   # seconds to wait during the blocking startup attempt

def _try_sync_connect():
    """Synchronous connect attempt with a wall-clock timeout."""
    import signal, platform

    # signal.alarm is POSIX-only; on Windows fall back to a thread approach
    if platform.system() != 'Windows':
        def _handler(signum, frame):
            raise TimeoutError("MongoDB sync connect timed out")
        old = signal.signal(signal.SIGALRM, _handler)
        signal.alarm(_SYNC_TIMEOUT)
        try:
            result = connect_mongodb()
        except TimeoutError:
            result = False
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, old)
        return result
    else:
        # Windows: run connect in a thread and join with timeout
        outcome = [False]
        def _run():
            outcome[0] = connect_mongodb()
        t = threading.Thread(target=_run, daemon=True)
        t.start()
        t.join(timeout=_SYNC_TIMEOUT)
        return outcome[0]

print("[BreastCare AI] Attempting synchronous MongoDB connect (blocking, max 15 s)...")
_sync_ok = _try_sync_connect()

if _sync_ok:
    print("[BreastCare AI] [OK] MongoDB ready before first request.")
    _bg_thread = threading.Thread(target=lambda: None, daemon=True)  # no-op thread
    _bg_thread.start()
else:
    # Sync connect failed — start background retry thread as fallback
    print("[BreastCare AI] [WARN] Sync connect failed — starting background retry thread.")
    _bg_thread = threading.Thread(target=_connect_background, daemon=True)
    _bg_thread.start()

# MongoDB collections
def col(name):
    """Get a MongoDB collection — waits up to 45s for background connection."""
    global db, client
    if db is None:
        # Wait for background thread to finish (up to 45 seconds)
        _bg_thread.join(timeout=45)
        if db is None:
            # Last attempt
            connect_mongodb()
        if db is None:
            raise RuntimeError("MongoDB is not connected. Please check your Atlas URI in .env")
    return db[name]

# ── Features ──────────────────────────────────────────────────────────────────
FEATURES = [
    'radius_mean','texture_mean','perimeter_mean','area_mean','smoothness_mean',
    'compactness_mean','concavity_mean','concave points_mean','symmetry_mean','fractal_dimension_mean',
    'radius_se','texture_se','perimeter_se','area_se','smoothness_se',
    'compactness_se','concavity_se','concave points_se','symmetry_se','fractal_dimension_se',
    'radius_worst','texture_worst','perimeter_worst','area_worst','smoothness_worst',
    'compactness_worst','concavity_worst','concave points_worst','symmetry_worst','fractal_dimension_worst'
]
FEATURE_DEFAULTS = {
    'radius_mean':14.1273,'texture_mean':19.2896,'perimeter_mean':91.969,'area_mean':654.8891,
    'smoothness_mean':0.0964,'compactness_mean':0.1043,'concavity_mean':0.0888,
    'concave points_mean':0.0489,'symmetry_mean':0.1812,'fractal_dimension_mean':0.0628,
    'radius_se':0.4052,'texture_se':1.2169,'perimeter_se':2.8661,'area_se':40.3371,
    'smoothness_se':0.007,'compactness_se':0.0255,'concavity_se':0.0319,
    'concave points_se':0.0118,'symmetry_se':0.0205,'fractal_dimension_se':0.0038,
    'radius_worst':16.2692,'texture_worst':25.6772,'perimeter_worst':107.2612,'area_worst':880.5831,
    'smoothness_worst':0.1324,'compactness_worst':0.2543,'concavity_worst':0.2722,
    'concave points_worst':0.1146,'symmetry_worst':0.2901,'fractal_dimension_worst':0.0839
}

# ── Pre-load AutoML-CNN at startup (background thread, non-blocking) ──────────
def _preload_cnn():
    try:
        from src.services.cnn_predictor import load_cnn, get_model_display_name
        m = load_cnn()
        if m is not None:
            print(f"[BreastCare AI] AutoML-CNN model pre-loaded: {get_model_display_name()}")
        else:
            print("[BreastCare AI] AutoML-CNN model not found — validation will use heuristic fallback.")
    except Exception as e:
        print(f"[BreastCare AI] AutoML-CNN pre-load skipped: {e}")

import threading
threading.Thread(target=_preload_cnn, daemon=True).start()

# ── Helpers ───────────────────────────────────────────────────────────────────
def hash_pw(p):  return hashlib.sha256(p.encode()).hexdigest()
def gen_pid():   return f"BC-{datetime.now().strftime('%Y%m')}-{secrets.token_hex(3).upper()}"
def now_str():   return datetime.now().isoformat()

def is_valid_email(email):
    """Basic but strict email format validation."""
    if not email:
        return False
    return re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email) is not None

def normalize_phone_number(raw_phone):
    """
    Validate and normalize any international phone number to E.164 format.
    Accepts numbers from any country with a valid country code.
    """
    if not raw_phone:
        return "", None

    phone = raw_phone.strip()

    if not phone.startswith('+'):
        return None, "Phone number must include country code starting with '+' (e.g. +250788000001)."

    digit_count = sum(ch.isdigit() for ch in phone)
    if digit_count < 7:
        return None, "Phone number is too short. Include country code (e.g. +250788000001)."
    if digit_count > 15:
        return None, "Phone number is too long."

    try:
        parsed = phonenumbers.parse(phone, None)
        if not phonenumbers.is_valid_number(parsed):
            return None, "Invalid phone number. Please check the country code and number."
        normalized = phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)
        return normalized, None
    except phonenumbers.NumberParseException:
        return None, "Invalid phone number. Use international format with '+' and country code."

def oid(id_str):
    """Safely convert string to ObjectId."""
    try:    return ObjectId(id_str)
    except: return None

def doc(mongo_doc):
    """Convert MongoDB doc to dict with string _id and id fields."""
    if not mongo_doc: return None
    d = dict(mongo_doc)
    raw_id = d.get('_id')
    id_str = str(raw_id) if raw_id is not None else ''
    d['id']  = id_str
    d['_id'] = id_str
    return d

def docs(cursor):
    return [doc(d) for d in cursor]

# ── Notifications ─────────────────────────────────────────────────────────────
def notify(user_id, message, link=None):
    col('notifications').insert_one({
        'user_id':  str(user_id),
        'message':  message,
        'link':     link,
        'is_read':  False,
        'created_at': now_str()
    })
    # Bust unread badge cache so the next page load shows the new count
    cache.delete(f'unread_{user_id}')

def notify_role(role, message, link=None):
    users = col('users').find({'role': role}, {'_id': 1})
    for u in users:
        notify(str(u['_id']), message, link)

def unread_count():
    if 'user_id' not in session: return 0
    if not MONGO_OK:             return 0
    if session.get('role') == 'receptionist': return 0
    uid = session['user_id']
    cache_key = f'unread_{uid}'
    cached = cache.get(cache_key)
    if cached is not None:
        return cached
    try:
        count = col('notifications').count_documents(
            {'user_id': uid, 'is_read': False})
        cache.set(cache_key, count, timeout=15)   # refresh every 15 s
        return count
    except:
        return 0

app.jinja_env.globals['unread_count'] = unread_count
app.jinja_env.globals['MONGO_OK']     = lambda: MONGO_OK

# ── DB seed default users ─────────────────────────────────────────────────────
def seed_users():
    if not MONGO_OK: return
    seeds = [
        ('System Admin',   'admin@bcpred.com',  '0700000000', 'admin',         hash_pw('Admin@123'),   'admin'),
        ('Reception Desk', 'recep@bcpred.com',  '0700000001', 'receptionist',   hash_pw('Recep@123'),   'receptionist'),
        ('Lab Technician', 'lab@bcpred.com',    '0700000002', 'lab_tech',       hash_pw('Lab@12345'),   'lab'),
        ('Dr. Default',    'doctor@bcpred.com', '0700000003', 'doctor',         hash_pw('Doctor@123'),  'doctor'),
    ]
    for full_name,email,contact,username,password,role in seeds:
        if not col('users').find_one({'username': username}):
            col('users').insert_one({
                'full_name': full_name, 'email': email, 'contact': contact,
                'username': username,   'password': password, 'role': role,
                'must_change_password': True,
                'created_at': now_str()
            })

try:
    seed_users()
except Exception as e:
    print(f"[BreastCare AI] Seed skipped: {e}")

def backfill_must_change_password():
    """Mark all existing users who don't have must_change_password set."""
    if not MONGO_OK: return
    try:
        result = col('users').update_many(
            {'must_change_password': {'$exists': False}},
            {'$set': {'must_change_password': True}}
        )
        if result.modified_count > 0:
            print(f"[BreastCare AI] Marked {result.modified_count} existing user(s) to change password on next login.")
    except Exception as e:
        print(f"[BreastCare AI] Backfill skipped: {e}")

try:
    backfill_must_change_password()
except Exception as e:
    print(f"[BreastCare AI] Backfill error: {e}")

# ── Auth decorators ───────────────────────────────────────────────────────────
def login_required(f):
    @wraps(f)
    def d(*a, **k):
        if 'user_id' not in session:
            flash('Please sign in to continue.', 'warning')
            return redirect(url_for('signin'))
        # Block access if user must change their password first
        if session.get('must_change_password') and f.__name__ != 'change_password':
            flash('You must change your default password before continuing.', 'warning')
            return redirect('/change-password')
        return f(*a, **k)
    return d

def role_required(*roles):
    def dec(f):
        @wraps(f)
        def d(*a, **k):
            if 'user_id' not in session:
                flash('Please sign in.', 'warning')
                return redirect(url_for('signin'))
            if session.get('must_change_password') and f.__name__ != 'change_password':
                flash('You must change your default password before continuing.', 'warning')
                return redirect('/change-password')
            if session.get('role') not in roles:
                flash('Access restricted.', 'danger')
                return redirect(url_for('dashboard'))
            return f(*a, **k)
        return d
    return dec

def _invalidate_user_cache(uid):
    """Clear per-user cached data after profile or password changes."""
    cache.delete(f'cu_{uid}')
    cache.delete(f'unread_{uid}')

def cu():
    if 'user_id' not in session: return None
    if not MONGO_OK: return {'full_name': session.get('full_name','?'), 'role': session.get('role','?')}
    uid = session['user_id']
    cache_key = f'cu_{uid}'
    cached = cache.get(cache_key)
    if cached is not None:
        return cached
    u = col('users').find_one({'_id': oid(uid)})
    result = doc(u)
    if result:
        cache.set(cache_key, result, timeout=120)   # user profile changes rarely
    return result

# ── Auth Routes ───────────────────────────────────────────────────────────────
@app.route('/')
def index():
    return redirect(url_for('dashboard') if 'user_id' in session else url_for('signin'))

@app.route('/signin', methods=['GET','POST'])
def signin():
    if 'user_id' in session: return redirect(url_for('dashboard'))
    if request.method == 'POST':
        # Try to reconnect if not connected (waits up to 45s via col())
        if not MONGO_OK:
            connect_mongodb()
        if not MONGO_OK:
            flash('Database connection error. Please check your MongoDB connection and try again.', 'danger')
            return render_template('signin.html', mongo_ok=MONGO_OK)
        
        username = request.form.get('username','').strip()
        password = request.form.get('password','')
        try:
            u = col('users').find_one({'username': username, 'password': hash_pw(password)})
            if u:
                u = doc(u)
                session.update({'user_id': u['id'], 'username': u['username'],
                                'full_name': u['full_name'], 'role': u['role']})
                # Check DB directly for must_change_password flag
                raw_u = col('users').find_one({'_id': oid(u['id'])})
                if raw_u and raw_u.get('must_change_password', False):
                    session['must_change_password'] = True
                    flash('You must change your default password before continuing.', 'warning')
                    return redirect('/change-password')
                flash(f"Welcome, {u['full_name']}!", 'success')
                return redirect(url_for('dashboard'))
            flash('Invalid username or password.', 'danger')
        except RuntimeError as e:
            flash('Database connection error. Please try again later.', 'danger')
    return render_template('signin.html', mongo_ok=MONGO_OK)

# Signup route removed - users can only be created by admin

@app.route('/forgot-password', methods=['GET','POST'])
def forgot_password():
    """Forgot password — user submits their email/username, receives reset link."""
    if 'user_id' in session:
        return redirect(url_for('dashboard'))
    
    if request.method == 'POST':
        identifier = request.form.get('identifier','').strip()

        if not identifier:
            flash('Please enter your username or email.', 'danger')
            return render_template('forgot_password.html')

        if not MONGO_OK:
            flash('Database connection error. Please try again later.', 'danger')
            return render_template('forgot_password.html')

        # Find user by username or email
        u = col('users').find_one({
            '$or': [{'username': identifier}, {'email': identifier}]
        })
        if not u:
            flash('No account found with that username or email.', 'danger')
            return render_template('forgot_password.html')

        # Generate reset token
        import secrets
        token = secrets.token_urlsafe(32)
        expiry = datetime.now() + timedelta(hours=1)
        
        # Store reset token
        col('password_resets').insert_one({
            'user_id': str(u['_id']),
            'token': token,
            'expires_at': expiry.isoformat(),
            'created_at': now_str()
        })

        # Generate reset URL
        reset_url = url_for('reset_password', token=token, _external=True)
        
        # Try to send email
        try:
            import smtplib, ssl as _ssl
            from email.mime.multipart import MIMEMultipart
            from email.mime.text import MIMEText

            # Load email settings — DB config (admin panel) takes priority, env vars are fallback.
            # We read the raw DB doc directly so we always get the stored password too.
            email_settings = {}
            try:
                db_doc = col('system_settings').find_one({'key': 'email_config'})
                if db_doc:
                    email_settings = db_doc.get('value', {})
            except Exception:
                pass

            smtp_server   = email_settings.get('server')   or os.environ.get('EMAIL_SERVER',    'smtp.gmail.com')
            smtp_port     = int(email_settings.get('port') or os.environ.get('EMAIL_PORT',       '587'))
            smtp_user     = email_settings.get('username') or os.environ.get('EMAIL_USERNAME',   '')
            smtp_password = email_settings.get('password') or os.environ.get('EMAIL_PASSWORD',   '')
            from_name     = email_settings.get('from_name') or os.environ.get('EMAIL_FROM_NAME', 'BreastCare AI')

            recipient = u.get('email', '')
            user_name = u.get('full_name', 'User')

            if smtp_user and smtp_password and recipient:
                from_addr = f"{from_name} <{smtp_user}>"

                # Plain-text body
                plain_body = (
                    f"Hello {user_name},\n\n"
                    f"You requested a password reset for your BreastCare AI account.\n\n"
                    f"Click the link below to reset your password:\n"
                    f"{reset_url}\n\n"
                    f"This link expires in 1 hour. If you did not request a password reset, "
                    f"you can safely ignore this email.\n\n"
                    f"Best regards,\n{from_name}"
                )

                # HTML body
                html_body = f"""
<!DOCTYPE html>
<html>
<head><meta charset="utf-8"></head>
<body style="margin:0;padding:0;background:#f4f8f6;font-family:Arial,Helvetica,sans-serif;">
  <table width="100%" cellpadding="0" cellspacing="0" style="background:#f4f8f6;padding:40px 0;">
    <tr><td align="center">
      <table width="520" cellpadding="0" cellspacing="0"
             style="background:#ffffff;border-radius:12px;overflow:hidden;
                    box-shadow:0 2px 12px rgba(0,0,0,0.08);">
        <!-- Header -->
        <tr>
          <td style="background:linear-gradient(135deg,#007a4c,#009e62);padding:32px 40px;text-align:center;">
            <div style="font-size:28px;margin-bottom:4px;">&#128274;</div>
            <h1 style="margin:0;color:#ffffff;font-size:22px;font-weight:700;letter-spacing:0.3px;">
              Password Reset
            </h1>
            <p style="margin:6px 0 0;color:rgba(255,255,255,0.85);font-size:14px;">BreastCare AI</p>
          </td>
        </tr>
        <!-- Body -->
        <tr>
          <td style="padding:36px 40px;">
            <p style="margin:0 0 16px;font-size:15px;color:#374151;">
              Hello <strong>{user_name}</strong>,
            </p>
            <p style="margin:0 0 20px;font-size:15px;color:#374151;line-height:1.6;">
              We received a request to reset the password for your
              <strong>BreastCare AI</strong> account.
              Click the button below to choose a new password.
            </p>
            <!-- CTA Button -->
            <table width="100%" cellpadding="0" cellspacing="0">
              <tr>
                <td align="center" style="padding:8px 0 28px;">
                  <a href="{reset_url}"
                     style="display:inline-block;background:linear-gradient(135deg,#007a4c,#009e62);
                            color:#ffffff;text-decoration:none;font-size:15px;font-weight:700;
                            padding:14px 36px;border-radius:8px;letter-spacing:0.3px;">
                    &#128273;&nbsp; Reset My Password
                  </a>
                </td>
              </tr>
            </table>
            <p style="margin:0 0 8px;font-size:13px;color:#6b7280;">
              If the button above doesn&rsquo;t work, copy and paste this link into your browser:
            </p>
            <p style="margin:0 0 24px;font-size:12px;word-break:break-all;">
              <a href="{reset_url}" style="color:#007a4c;">{reset_url}</a>
            </p>
            <hr style="border:none;border-top:1px solid #e5e7eb;margin:0 0 20px;">
            <p style="margin:0;font-size:12px;color:#9ca3af;line-height:1.6;">
              This link expires in <strong>1 hour</strong>.<br>
              If you did not request a password reset, you can safely ignore this email
              &mdash; your password will not change.
            </p>
          </td>
        </tr>
        <!-- Footer -->
        <tr>
          <td style="background:#f9fafb;padding:20px 40px;text-align:center;
                     border-top:1px solid #e5e7eb;">
            <p style="margin:0;font-size:12px;color:#9ca3af;">
              &copy; {from_name} &mdash; Secure Medical Platform
            </p>
          </td>
        </tr>
      </table>
    </td></tr>
  </table>
</body>
</html>"""

                msg = MIMEMultipart('alternative')
                msg['From']    = from_addr
                msg['To']      = recipient
                msg['Subject'] = f'Password Reset — {from_name}'
                msg.attach(MIMEText(plain_body, 'plain'))
                msg.attach(MIMEText(html_body,  'html'))

                if smtp_port == 465:
                    ctx = _ssl.create_default_context()
                    with smtplib.SMTP_SSL(smtp_server, smtp_port, context=ctx) as server:
                        server.login(smtp_user, smtp_password)
                        server.sendmail(smtp_user, recipient, msg.as_string())
                else:
                    with smtplib.SMTP(smtp_server, smtp_port) as server:
                        server.ehlo()
                        server.starttls()
                        server.login(smtp_user, smtp_password)
                        server.sendmail(smtp_user, recipient, msg.as_string())

                print(f"[BreastCare AI] Password reset email sent to {recipient}")
                flash('A password reset link has been sent to your email address. '
                      'Please check your inbox (and spam folder).', 'success')
                return render_template('forgot_password.html')
            else:
                # Email not configured — show reset link directly on the page
                return render_template('forgot_password.html',
                                       show_link=True,
                                       reset_url=reset_url,
                                       user_name=u.get('full_name', 'User'),
                                       user_email=u.get('email', identifier))

        except Exception as e:
            print(f"[BreastCare AI] Failed to send reset email: {e}")
            # Fallback: show reset link directly so the user is never stuck
            return render_template('forgot_password.html',
                                   show_link=True,
                                   reset_url=reset_url,
                                   user_name=u.get('full_name', 'User'),
                                   user_email=u.get('email', identifier))

    return render_template('forgot_password.html')

@app.route('/reset-password/<token>', methods=['GET','POST'])
def reset_password(token):
    """Handle password reset with token."""
    if 'user_id' in session:
        return redirect(url_for('dashboard'))
    
    if not MONGO_OK:
        flash('Database connection error. Please try again later.', 'danger')
        return redirect(url_for('signin'))
    
    # Find valid reset token
    from datetime import datetime
    reset = col('password_resets').find_one({
        'token': token,
        'expires_at': {'$gt': datetime.now().isoformat()}
    })
    
    if not reset:
        flash('Invalid or expired reset link. Please request a new password reset.', 'danger')
        return redirect(url_for('forgot_password'))
    
    if request.method == 'POST':
        new_password = request.form.get('new_password','').strip()
        confirm_password = request.form.get('confirm_password','').strip()
        
        if not new_password or len(new_password) < 6:
            flash('New password must be at least 6 characters.', 'danger')
            return render_template('reset_password.html', token=token)
        
        if new_password != confirm_password:
            flash('Passwords do not match.', 'danger')
            return render_template('reset_password.html', token=token)
        
        # Update user password
        col('users').update_one(
            {'_id': oid(reset['user_id'])},
            {'$set': {'password': hash_pw(new_password), 'updated_at': now_str()}}
        )
        _invalidate_user_cache(reset['user_id'])
        
        # Delete used token
        col('password_resets').delete_one({'_id': reset['_id']})
        
        flash('Password reset successfully. You can now sign in.', 'success')
        return redirect(url_for('signin'))
    
    return render_template('reset_password.html', token=token)

@app.route('/signout')
def signout():
    session.clear()
    flash('Signed out.','info')
    return redirect(url_for('signin'))

@app.route('/change-password', methods=['GET','POST'])
def change_password():
    """Force password change — only required on first login."""
    if 'user_id' not in session:
        return redirect(url_for('signin'))
    # If user already changed their password, redirect to dashboard
    if not session.get('must_change_password'):
        u = col('users').find_one({'_id': oid(session['user_id'])})
        if not u or not u.get('must_change_password', False):
            return redirect(url_for('dashboard'))

    def validate_strong_password(pw):
        """Return error message or None if valid."""
        if len(pw) < 6:
            return 'Password must be at least 6 characters.'
        if not re.search(r'[A-Z]', pw):
            return 'Password must contain at least one uppercase letter (A-Z).'
        if not re.search(r'[a-z]', pw):
            return 'Password must contain at least one lowercase letter (a-z).'
        if not re.search(r'\d', pw):
            return 'Password must contain at least one number (0-9).'
        if not re.search(r'[!@#$%^&*()_+\-=\[\]{};\':"\\|,.<>\/?]', pw):
            return 'Password must contain at least one symbol (!@#$%^&* etc.).'
        return None

    if request.method == 'POST':
        current_pw = request.form.get('current_password','').strip()
        new_pw     = request.form.get('new_password','').strip()
        confirm_pw = request.form.get('confirm_password','').strip()

        if not all([current_pw, new_pw, confirm_pw]):
            flash('All fields are required.', 'danger')
            return render_template('change_password.html', user=cu())

        # Verify current password
        u = col('users').find_one({'_id': oid(session['user_id'])})
        if not u or u.get('password') != hash_pw(current_pw):
            flash('Current password is incorrect.', 'danger')
            return render_template('change_password.html', user=cu())

        if new_pw == current_pw:
            flash('New password must be different from your current password.', 'danger')
            return render_template('change_password.html', user=cu())

        if new_pw != confirm_pw:
            flash('New passwords do not match.', 'danger')
            return render_template('change_password.html', user=cu())

        pw_error = validate_strong_password(new_pw)
        if pw_error:
            flash(pw_error, 'danger')
            return render_template('change_password.html', user=cu())

        # Update password and clear the must_change flag
        col('users').update_one(
            {'_id': oid(session['user_id'])},
            {'$set': {'password': hash_pw(new_pw), 'must_change_password': False, 'updated_at': now_str()}}
        )
        _invalidate_user_cache(session['user_id'])
        session.pop('must_change_password', None)
        flash('Password changed successfully. Welcome!', 'success')
        return redirect(url_for('dashboard'))

    return render_template('change_password.html', user=cu())

# ── Notifications ─────────────────────────────────────────────────────────────
@app.route('/notifications')
@login_required
def notifications():
    if session.get('role') == 'receptionist':
        flash('Notifications are not available for your role.', 'info')
        return redirect(url_for('dashboard'))
    notes = docs(col('notifications').find(
        {'user_id': session['user_id']}).sort('created_at', DESCENDING).limit(60))
    col('notifications').update_many(
        {'user_id': session['user_id']}, {'$set': {'is_read': True}})
    return render_template('notifications.html', user=cu(), notifications=notes)

# ── Dashboard ─────────────────────────────────────────────────────────────────
# ── Cached DB lookup helpers ──────────────────────────────────────────────────
def _cached_patient(patient_id):
    """Return patient doc from cache or DB (60 s TTL)."""
    if not patient_id: return None
    key = f'pt_{patient_id}'
    cached = cache.get(key)
    if cached is not None:
        return cached
    p = col('patients').find_one({'patient_id': patient_id})
    result = doc(p) if p else None
    cache.set(key, result, timeout=60)
    return result

def _cached_user(user_id):
    """Return user doc from cache or DB (120 s TTL)."""
    if not user_id: return None
    key = f'cu_{user_id}'
    cached = cache.get(key)
    if cached is not None:
        return cached
    u = col('users').find_one({'_id': oid(user_id)})
    result = doc(u) if u else None
    if result:
        cache.set(key, result, timeout=120)
    return result

def _invalidate_dashboard(uid):
    """Bust the cached dashboard for a specific user."""
    cache.delete(f'dash_{uid}')

@app.route('/dashboard')
@login_required
def dashboard():
    role = session['role']; uid = session['user_id']

    # Cache dashboard data per user — 30 s is fresh enough for stats
    dash_key = f'dash_{uid}'
    data = cache.get(dash_key)
    if data is None:
        data = {}
        if role == 'admin':
            data['total_patients']     = col('patients').count_documents({})
            data['total_predictions']  = col('predictions').count_documents({})
            data['malignant']          = col('predictions').count_documents({'result':1})
            data['benign']             = col('predictions').count_documents({'result':0})
            data['pending_requests']   = col('lab_requests').count_documents({'status':'pending'})
            data['total_users']        = col('users').count_documents({})
            pipeline = [
                {'$sort': {'created_at': -1}}, {'$limit': 6},
                {'$addFields': {'patient_id_str': '$patient_id'}},
                {'$lookup': {'from':'patients','localField':'patient_id','foreignField':'patient_id','as':'pt'}},
                {'$lookup': {'from':'users','localField':'determined_by','foreignField':'_id','as':'dr'}},
                {'$unwind': {'path':'$pt','preserveNullAndEmptyArrays':True}},
                {'$unwind': {'path':'$dr','preserveNullAndEmptyArrays':True}},
            ]
            raw = list(col('predictions').aggregate(pipeline))
            data['recent_predictions'] = []
            for r in raw:
                d = doc(r)
                d['full_name']   = r.get('pt',{}).get('full_name','—') if 'pt' in r else '—'
                d['doctor_name'] = r.get('dr',{}).get('full_name','—') if 'dr' in r else '—'
                data['recent_predictions'].append(d)

        elif role == 'receptionist':
            data['total_patients'] = col('patients').count_documents({'registered_by': uid})
            data['today_patients'] = col('patients').count_documents({
                'registered_by': uid,
                'created_at': {'$regex': f'^{datetime.now().strftime("%Y-%m-%d")}'}})
            data['total_all']      = col('patients').count_documents({})
            data['recent_patients']= docs(col('patients').find().sort('created_at',-1).limit(6))

        elif role == 'lab':
            data['pending_count'] = col('lab_requests').count_documents({'status':'pending'})
            data['done_today']    = col('lab_results').count_documents({
                'submitted_by': uid,
                'submitted_at': {'$regex': f'^{datetime.now().strftime("%Y-%m-%d")}'}})
            data['total_done']    = col('lab_results').count_documents({'submitted_by': uid})
            pending_raw = list(col('lab_requests').find({'status':'pending'})
                               .sort([('priority',-1),('created_at',1)]).limit(8))
            pending = []
            for r in pending_raw:
                d = doc(r)
                pt = _cached_patient(r['patient_id'])
                dr = _cached_user(r.get('requested_by',''))
                d['patient_name'] = pt['full_name'] if pt else '—'
                d['doctor_name']  = dr['full_name'] if dr else '—'
                pending.append(d)
            data['pending_list'] = pending

        elif role == 'doctor':
            data['my_requests']   = col('lab_requests').count_documents({'requested_by': uid})
            data['awaiting']      = col('lab_requests').count_documents({'requested_by': uid,'status':'results_ready'})
            data['my_predictions']= col('predictions').count_documents({'determined_by': uid})
            data['malignant']     = col('predictions').count_documents({'determined_by': uid,'result':1})
            data['benign']        = col('predictions').count_documents({'determined_by': uid,'result':0})
            ready_raw = list(col('lab_requests').find(
                {'requested_by': uid, 'status':'results_ready'}).sort('updated_at',-1).limit(8))
            ready = []
            for r in ready_raw:
                d = doc(r)
                pt = _cached_patient(r['patient_id'])
                d['patient_name'] = pt['full_name'] if pt else '—'
                ready.append(d)
            data['ready_list'] = ready

        elif role == 'data_manager':
            data['total_patients']    = col('patients').count_documents({})
            data['total_predictions'] = col('predictions').count_documents({})
            data['malignant']         = col('predictions').count_documents({'result': 1})
            data['benign']            = col('predictions').count_documents({'result': 0})
            raw = list(col('predictions').find().sort('created_at', -1).limit(10))
            recent = []
            for r in raw:
                d = doc(r)
                pt = _cached_patient(r['patient_id'])
                dr = _cached_user(r.get('determined_by',''))
                d['full_name']   = pt['full_name'] if pt else '—'
                d['doctor_name'] = dr['full_name'] if dr else '—'
                recent.append(d)
            data['recent_predictions'] = recent

        cache.set(dash_key, data, timeout=30)   # stale after 30 s

    return render_template('dashboard.html', user=cu(), **data)

# ── STEP 1: Receptionist — Register Patient ───────────────────────────────────
@app.route('/patients')
@login_required
def patients():
    q = request.args.get('q','').strip()
    query = {'$or':[{'full_name':{'$regex':q,'$options':'i'}},
                    {'patient_id':{'$regex':q,'$options':'i'}}]} if q else {}
    rows = docs(col('patients').find(query).sort('created_at',-1))
    # Attach registrar name using cached user lookup
    for r in rows:
        u = _cached_user(r.get('registered_by',''))
        r['reg_by_name'] = u['full_name'] if u else '—'
    return render_template('patients.html', user=cu(), patients=rows, q=q)

@app.route('/patients/register', methods=['GET','POST'])
@role_required('receptionist','admin')
def register_patient():
    if request.method == 'POST':
        fn = request.form.get('full_name','').strip()
        email = request.form.get('email','').strip()
        contact_input = request.form.get('contact','').strip()

        # Phone is optional — only validate if provided
        if contact_input:
            contact, phone_error = normalize_phone_number(contact_input)
        else:
            contact, phone_error = '', None

        if not fn:
            flash('Patient name required.','danger')
            return render_template('register_patient.html', user=cu(), patient=None, editing=False)
        if not request.form.get('date_of_birth','').strip():
            flash('Date of birth is required.','danger')
            return render_template('register_patient.html', user=cu(), patient=None, editing=False)
        if not request.form.get('gender','').strip():
            flash('Gender is required.','danger')
            return render_template('register_patient.html', user=cu(), patient=None, editing=False)
        if not contact_input:
            flash('Contact / Phone is required.','danger')
            return render_template('register_patient.html', user=cu(), patient=None, editing=False)
        if not request.form.get('province','').strip():
            flash('Province is required.','danger')
            return render_template('register_patient.html', user=cu(), patient=None, editing=False)
        if email and not is_valid_email(email):
            flash('Please provide a valid email address.','danger')
            return render_template('register_patient.html', user=cu(), patient=None, editing=False)
        if phone_error:
            flash(phone_error, 'danger')
            return render_template('register_patient.html', user=cu(), patient=None, editing=False)

        pid = gen_pid()
        # Build full address string from Rwanda location fields
        province = request.form.get('province','').strip()
        district = request.form.get('district','').strip()
        sector   = request.form.get('sector','').strip()
        cell     = request.form.get('cell','').strip()
        village  = request.form.get('village','').strip()
        addr_parts = [p for p in [province, district, sector, cell, village] if p]
        full_address = ' / '.join(addr_parts) if addr_parts else request.form.get('address','')

        col('patients').insert_one({
            'patient_id':  pid,
            'full_name':   fn,
            'date_of_birth': request.form.get('date_of_birth',''),
            'gender':      request.form.get('gender',''),
            'contact':     contact,
            'email':       email,
            'address':     full_address,
            'registered_by': session['user_id'],
            'created_at':  now_str()
        })
        notify_role('doctor', f"👤 New patient: {fn} [{pid}]",
                    url_for('patient_detail', patient_id=pid))
        flash(f"Patient registered. ID: {pid}", 'success')
        return redirect(url_for('patients'))
    return render_template('register_patient.html', user=cu(), patient=None, editing=False)

@app.route('/patients/<patient_id>')
@login_required
def patient_detail(patient_id):
    p    = col('patients').find_one({'patient_id': patient_id})
    if not p:
        flash('Patient not found.','danger'); return redirect(url_for('patients'))
    p = doc(p)
    u = col('users').find_one({'_id': oid(p.get('registered_by',''))})
    p['reg_by_name'] = u['full_name'] if u else '—'

    # Split stored address "Province / District / Sector / Cell / Village" into parts
    addr = p.get('address', '') or ''
    if '/' in addr:
        parts = [s.strip() for s in addr.split('/')]
        p['province'] = parts[0] if len(parts) > 0 else ''
        p['district'] = parts[1] if len(parts) > 1 else ''
        p['sector']   = parts[2] if len(parts) > 2 else ''
        p['cell']     = parts[3] if len(parts) > 3 else ''
        p['village']  = parts[4] if len(parts) > 4 else ''
    else:
        p['province'] = p['district'] = p['sector'] = p['cell'] = p['village'] = ''

    reqs = docs(col('lab_requests').find({'patient_id':patient_id}).sort('created_at',-1))
    for r in reqs:
        dr = col('users').find_one({'_id': oid(r.get('requested_by',''))})
        r['doctor_name'] = dr['full_name'] if dr else '—'

    preds = docs(col('predictions').find({'patient_id':patient_id}).sort('created_at',-1))
    for pr in preds:
        dr = col('users').find_one({'_id': oid(pr.get('determined_by',''))})
        pr['doctor_name'] = dr['full_name'] if dr else '—'

    # Build patient_images list for doctor/admin view
    patient_images = []
    for r in reqs:
        if r.get('status') in ('results_ready', 'completed'):
            lr = col('lab_results').find_one({'request_id': r['id']})
            if lr and (lr.get('image_path') or lr.get('image_annotated')):
                lab_user = col('users').find_one({'_id': oid(lr.get('submitted_by',''))})
                patient_images.append({
                    'request_id':     r['id'],
                    'request_type':   r['request_type'],
                    'created_at':     r['created_at'],
                    'image_path':     lr.get('image_path',''),
                    'image_annotated':lr.get('image_annotated',''),
                    'lab_name':       lab_user['full_name'] if lab_user else '—',
                    'submitted_at':   lr.get('submitted_at',''),
                })

    return render_template('patient_detail.html', user=cu(),
                           patient=p, requests=reqs, predictions=preds,
                           patient_images=patient_images)

@app.route('/patients/<patient_id>/edit', methods=['GET','POST'])
@role_required('receptionist','admin')
def edit_patient(patient_id):
    p = col('patients').find_one({'patient_id': patient_id})
    if not p:
        flash('Not found.','danger'); return redirect(url_for('patients'))
    p = doc(p)
    if request.method == 'POST':
        full_name = request.form.get('full_name','').strip()
        email = request.form.get('email','').strip()
        contact_input = request.form.get('contact','').strip()
        contact, phone_error = normalize_phone_number(contact_input)

        if not full_name:
            flash('Patient name required.','danger')
            return render_template('register_patient.html', user=cu(), patient=p, editing=True)
        if email and not is_valid_email(email):
            flash('Please provide a valid email address.','danger')
            return render_template('register_patient.html', user=cu(), patient=p, editing=True)
        if phone_error:
            flash(phone_error, 'danger')
            return render_template('register_patient.html', user=cu(), patient=p, editing=True)

        # Build full address from Rwanda location fields
        ep = request.form.get('province','').strip()
        ed = request.form.get('district','').strip()
        es = request.form.get('sector','').strip()
        ec = request.form.get('cell','').strip()
        ev = request.form.get('village','').strip()
        eparts = [x for x in [ep, ed, es, ec, ev] if x]
        edit_address = ' / '.join(eparts) if eparts else request.form.get('address','')

        col('patients').update_one({'patient_id': patient_id}, {'$set':{
            'full_name':     full_name,
            'date_of_birth': request.form.get('date_of_birth',''),
            'gender':        request.form.get('gender',''),
            'contact':       contact,
            'email':         email,
            'address':       edit_address,
        }})
        flash('Patient updated.','success')
        return redirect(url_for('patient_detail', patient_id=patient_id))
    return render_template('register_patient.html', user=cu(), patient=p, editing=True)

# ── STEP 2: Doctor — Lab Request ──────────────────────────────────────────────
@app.route('/requests')
@login_required
def lab_requests_list():
    uid  = session['user_id']; role = session['role']
    q    = request.args.get('q',''); sf = request.args.get('status','')
    query = {}
    if role == 'doctor': query['requested_by'] = uid
    if sf:               query['status'] = sf
    rows_raw = list(col('lab_requests').find(query)
                    .sort([('priority',-1),('created_at',-1)]))
    rows = []
    for r in rows_raw:
        d = doc(r)
        pt = _cached_patient(r['patient_id'])
        dr = _cached_user(r.get('requested_by',''))
        d['patient_name'] = pt['full_name'] if pt else '—'
        d['doctor_name']  = dr['full_name'] if dr else '—'
        if q and q.lower() not in d['patient_name'].lower() and q.lower() not in r['patient_id'].lower():
            continue
        rows.append(d)
    pts = docs(col('patients').find({},{'patient_id':1,'full_name':1}).sort('full_name',1))
    return render_template('lab_requests.html', user=cu(),
                           requests=rows, q=q, status_filter=sf)

@app.route('/requests/new', methods=['GET','POST'])
@role_required('doctor','admin')
def new_request():
    pid  = request.args.get('patient_id','')
    pts  = docs(col('patients').find({},{'patient_id':1,'full_name':1}).sort('full_name',1))
    if request.method == 'POST':
        p  = request.form.get('patient_id','').strip()
        rt = request.form.get('request_type','').strip()
        if not p or not rt:
            flash('Patient and request type required.','danger')
            return render_template('new_request.html', user=cu(), patients=pts, patient_id=pid)
        col('lab_requests').insert_one({
            'patient_id':     p,
            'request_type':   rt,
            'clinical_notes': request.form.get('clinical_notes',''),
            'priority':       request.form.get('priority','normal'),
            'status':         'pending',
            'requested_by':   session['user_id'],
            'created_at':     now_str(),
            'updated_at':     now_str()
        })
        # Bust requesting doctor's and current user's dashboard cache
        _invalidate_dashboard(session['user_id'])
        pt = col('patients').find_one({'patient_id': p})
        notify_role('lab',
            f"🔬 Lab request for {pt['full_name'] if pt else p} [{p}]: {rt}",
            url_for('lab_dashboard'))
        flash(f"Lab request submitted.", 'success')
        return redirect(url_for('lab_requests_list'))
    return render_template('new_request.html', user=cu(), patients=pts, patient_id=pid)

# ── STEP 3: Lab Tech — Upload Results ─────────────────────────────────────────
@app.route('/lab')
@role_required('lab','admin')
def lab_dashboard():
    pending_raw = list(col('lab_requests').find({'status':'pending'})
                       .sort([('priority',-1),('created_at',1)]))
    pending = []
    for r in pending_raw:
        d = doc(r)
        pt = _cached_patient(r['patient_id'])
        dr = _cached_user(r.get('requested_by',''))
        d['patient_name'] = pt['full_name'] if pt else '—'
        d['doctor_name']  = dr['full_name'] if dr else '—'
        pending.append(d)

    completed_raw = list(col('lab_requests').find(
        {'status':{'$in':['results_ready','completed']}}).sort('updated_at',-1).limit(10))
    completed = []
    for r in completed_raw:
        d = doc(r)
        pt = _cached_patient(r['patient_id'])
        d['patient_name'] = pt['full_name'] if pt else '—'
        res = col('lab_results').find_one({'request_id': d['id']})
        d['submitted_at'] = res['submitted_at'] if res else d['updated_at']
        completed.append(d)

    return render_template('lab_dashboard.html', user=cu(),
                           pending=pending, completed=completed)

@app.route('/lab/upload/<request_id>', methods=['GET','POST'])
@role_required('lab','admin')
def upload_results(request_id):
    req = col('lab_requests').find_one({'_id': oid(request_id)})
    if not req:
        flash('Request not found.','danger'); return redirect(url_for('lab_dashboard'))
    req = doc(req)
    pt = _cached_patient(req['patient_id'])
    req['patient_name'] = pt['full_name'] if pt else '—'

    if request.method == 'POST':
        feats = {}
        for f in FEATURES:
            try:    feats[f] = float(request.form.get(f, FEATURE_DEFAULTS[f]))
            except: feats[f] = FEATURE_DEFAULTS[f]

        img_path = None; img_ann = None
        cnn_validation_meta = {}
        img_file = request.files.get('image')

        # ── CNN is the primary model: an image is required ────────────────────
        if not img_file or not img_file.filename:
            flash('❌ A tissue slide image is required. '
                  'The CNN is the primary diagnosis model and needs an image to run.',
                  'danger')
            return render_template('upload_results.html', user=cu(),
                                   req=req, features=FEATURES,
                                   feat_values=feats,
                                   feature_defaults=FEATURE_DEFAULTS,
                                   img_loaded=False)

        if img_file and img_file.filename:
            from src.services.image_processor_advanced import generate_annotated_image
            from src.services.cnn_predictor import cnn_validate_image
            fb = img_file.read()

            # ── CNN gate on direct-submit path ────────────────────────────────
            val = cnn_validate_image(fb)
            if not val['is_valid']:
                method = "CNN" if val['cnn_used'] else "heuristic"
                flash(
                    f'❌ Image rejected ({method} validation, '
                    f'confidence={val["confidence"]:.0f}%): {val["reason"]}',
                    'danger'
                )
                flash('Please upload a valid breast tissue (FNA/H&E stained) image.', 'danger')
                return redirect(url_for('upload_results', request_id=request_id))

            sn = f"{req['patient_id']}_{request_id}.jpg"
            ip = os.path.join(app.config['UPLOAD_FOLDER'], sn)
            with open(ip,'wb') as fp: fp.write(fb)
            img_path = sn
            img_ann  = generate_annotated_image(fb)
            cnn_validation_meta = {
                'cnn_valid':      val['is_valid'],
                'cnn_confidence': val['confidence'],
                'cnn_used':       val['cnn_used'],
                'cnn_reason':     val['reason'],
            }

        col('lab_results').insert_one({
            'request_id':       request_id,
            'patient_id':       req['patient_id'],
            'features':         feats,
            'image_path':       img_path,
            'image_annotated':  img_ann,
            'cnn_validation':   cnn_validation_meta,
            'lab_notes':        request.form.get('lab_notes',''),
            'submitted_by':     session['user_id'],
            'submitted_at':     now_str()
        })
        col('lab_requests').update_one(
            {'_id': oid(request_id)},
            {'$set': {'status':'results_ready','updated_at': now_str()}})
        # Bust lab tech's and the requesting doctor's dashboard cache
        _invalidate_dashboard(session['user_id'])
        _invalidate_dashboard(req['requested_by'])

        notify(req['requested_by'],
               f"✅ Lab results ready for {req['patient_name']} [{req['patient_id']}]",
               url_for('review_results', request_id=request_id))
        flash("Results uploaded. Doctor notified.", 'success')
        return redirect(url_for('lab_dashboard'))

    img_features = session.pop('img_features', None)
    return render_template('upload_results.html', user=cu(),
                           req=req, features=FEATURES,
                           feat_values=img_features or FEATURE_DEFAULTS.copy(),
                           feature_defaults=FEATURE_DEFAULTS,
                           img_loaded=img_features is not None)

@app.route('/lab/image-extract', methods=['POST'])
@role_required('lab','admin')
def lab_image_extract():
    rid = request.form.get('request_id')
    f   = request.files.get('image')
    if not f or not f.filename:
        flash('Select an image.','danger')
        return redirect(url_for('upload_results', request_id=rid))
    from src.services.image_processor_advanced import extract_features
    from src.services.cnn_predictor import cnn_validate_image

    try:
        image_bytes = f.read()

        # ── CNN image validation ──────────────────────────────────────────────
        val = cnn_validate_image(image_bytes)
        method = "CNN" if val['cnn_used'] else "heuristic"
        if not val['is_valid']:
            flash(
                f'❌ Image rejected ({method} validation, '
                f'confidence={val["confidence"]:.0f}%): {val["reason"]}',
                'danger'
            )
            flash('Please upload a valid breast tissue (FNA/H&E stained) image.', 'danger')
            return redirect(url_for('upload_results', request_id=rid))

        # ── Extract Wisconsin features ────────────────────────────────────────
        features = extract_features(image_bytes)
        extracted = {k: float(features.get(k, FEATURE_DEFAULTS[k])) for k in FEATURES}

        session['img_features'] = extracted
        flash(
            f'✅ Image validated ({method}, confidence={val["confidence"]:.0f}%). '
            f'Features extracted — review values below.',
            'success'
        )
    except Exception as e:
        flash(f'Image processing failed: {e}', 'danger')
    return redirect(url_for('upload_results', request_id=rid))

@app.route('/api/extract-features', methods=['POST'])
def api_extract_features():
    """JSON endpoint — returns extracted features for live form fill."""
    if 'user_id' not in session:
        return jsonify({'error': 'Not authenticated'}), 401
    if session.get('role') not in ('lab', 'admin'):
        return jsonify({'error': 'Access restricted'}), 403
    f = request.files.get('image')
    if not f or not f.filename:
        return jsonify({'error': 'No image provided'}), 400
    from src.services.image_processor_advanced import extract_features
    from src.services.cnn_predictor import cnn_validate_image
    import math
    try:
        image_bytes = f.read()

        # ── CNN image validation ──────────────────────────────────────────────
        val = cnn_validate_image(image_bytes)
        method = "CNN" if val['cnn_used'] else "heuristic"
        if not val['is_valid']:
            return jsonify({
                'error': (
                    f'Image rejected ({method} validation): {val["reason"]} '
                    f'Please upload a valid breast tissue image.'
                ),
                'validation_failed': True,
                'confidence': float(val['confidence']),
                'cnn_used':   bool(val['cnn_used']),
            }), 400

        # ── Extract Wisconsin features ────────────────────────────────────────
        features = extract_features(image_bytes)
        extracted = {}
        for k in FEATURES:
            raw = features.get(k, FEATURE_DEFAULTS[k])
            try:
                v = float(raw)
                if math.isnan(v) or math.isinf(v) or v == 0.0:
                    v = float(FEATURE_DEFAULTS[k])
            except (TypeError, ValueError):
                v = float(FEATURE_DEFAULTS[k])
            extracted[k] = float(round(v, 6))

        return jsonify({
            'features':   {k: float(v) for k, v in extracted.items()},
            'warning':    bool(val['confidence'] < 60),
            'confidence': float(val['confidence']),
            'cnn_used':   bool(val['cnn_used']),
        })
    except Exception as e:
        return jsonify({'error': str(e)}), 500

# ── STEP 4: Doctor — Review & Diagnose ────────────────────────────────────────
@app.route('/results/review/<request_id>', methods=['GET','POST'])
@role_required('doctor','admin')
def review_results(request_id):
    req = col('lab_requests').find_one({'_id': oid(request_id)})
    lab = col('lab_results').find_one({'request_id': request_id})
    if not req or not lab:
        flash('Results not found.','danger')
        return redirect(url_for('lab_requests_list'))
    req = doc(req); lab = doc(lab)
    pt  = col('patients').find_one({'patient_id': req['patient_id']})
    req['patient_name']   = pt['full_name']    if pt else '—'
    req['date_of_birth']  = pt.get('date_of_birth','') if pt else '—'
    req['gender']         = pt.get('gender','') if pt else '—'
    req['contact']        = pt.get('contact','') if pt else '—'
    lab_user = col('users').find_one({'_id': oid(lab.get('submitted_by',''))})
    lab['lab_name'] = lab_user['full_name'] if lab_user else '—'

    feat_values = lab.get('features', FEATURE_DEFAULTS.copy())

    if request.method == 'POST':
        adj = {}
        for f in FEATURES:
            try:    adj[f] = float(request.form.get(f, feat_values.get(f,0)))
            except: adj[f] = feat_values.get(f, 0.0)

        # Block prediction if all features match defaults exactly (unrelated image was uploaded)
        defaults_matched = sum(
            1 for k in FEATURES
            if abs(adj.get(k, 0) - FEATURE_DEFAULTS.get(k, 0)) < 0.0001
        )
        if defaults_matched >= len(FEATURES) - 2:
            flash('⚠️ Cannot run prediction: feature values appear to be defaults from an invalid image. '
                  'Please upload a valid FNA tissue slide image and re-extract features, '
                  'or manually enter the actual cell nucleus measurements.', 'danger')
            return render_template('review_results.html', user=cu(),
                                   req=req, lab_result=lab,
                                   features=FEATURES, feat_values=feat_values,
                                   feature_defaults=FEATURE_DEFAULTS)

        # Block prediction if no image was provided — CNN requires an image
        if not lab.get('image_path'):
            flash('⚠️ Cannot run prediction: no tissue image was uploaded with this lab result. '
                  'The CNN model requires a valid breast tissue slide image. '
                  'Please ask the lab technician to re-submit with an image.', 'danger')
            return render_template('review_results.html', user=cu(),
                                   req=req, lab_result=lab,
                                   features=FEATURES, feat_values=feat_values,
                                   feature_defaults=FEATURE_DEFAULTS)

        # ── CNN is the only model ─────────────────────────────────────────────
        from src.services.cnn_predictor import cnn_predict_image, cnn_available

        if not cnn_available():
            flash('❌ AutoML-CNN model is not available. Please ensure artifacts/cnn_model.h5 exists. '
                  'Run ml/train_direct.py to train the model.', 'danger')
            return render_template('review_results.html', user=cu(),
                                   req=req, lab_result=lab,
                                   features=FEATURES, feat_values=feat_values,
                                   feature_defaults=FEATURE_DEFAULTS)

        try:
            img_full = os.path.join(app.config['UPLOAD_FOLDER'], lab['image_path'])
            if not os.path.exists(img_full):
                flash('❌ Image file not found on disk. Please ask the lab technician to re-upload.', 'danger')
                return render_template('review_results.html', user=cu(),
                                       req=req, lab_result=lab,
                                       features=FEATURES, feat_values=feat_values,
                                       feature_defaults=FEATURE_DEFAULTS)

            with open(img_full, 'rb') as _f:
                img_bytes = _f.read()
            cp = cnn_predict_image(img_bytes)
        except Exception as _e:
            flash(f'❌ CNN prediction error: {_e}', 'danger')
            return render_template('review_results.html', user=cu(),
                                   req=req, lab_result=lab,
                                   features=FEATURES, feat_values=feat_values,
                                   feature_defaults=FEATURE_DEFAULTS)

        if not cp.get('available') or cp.get('unrelated') or cp['result'] is None:
            flash('❌ CNN could not classify this image — it may not be a valid tissue slide. '
                  'Please ask the lab technician to re-upload a valid FNA/H&E image.', 'danger')
            return render_template('review_results.html', user=cu(),
                                   req=req, lab_result=lab,
                                   features=FEATURES, feat_values=feat_values,
                                   feature_defaults=FEATURE_DEFAULTS)

        result     = cp['result']
        confidence = cp['confidence']
        uncertain  = cp.get('uncertain', False)
        from src.services.cnn_predictor import get_model_display_name
        model_used = get_model_display_name()

        # Warn if prediction is low-confidence
        if uncertain:
            flash(f'⚠️ Low confidence prediction ({confidence:.1f}%). '
                  f'The CNN is uncertain about this result (Benign={cp.get("p_benign", 0):.1f}%, '
                  f'Malignant={cp.get("p_malignant", 0):.1f}%). '
                  f'Please review the image and features carefully before finalizing.', 'warning')

        # ── Histopathology-based staging (replaces simple probability threshold) ──
        stage        = None
        staging_data = {}
        if result == 1:
            from src.services.staging_engine import determine_stage
            try:
                staging_data = determine_stage(img_bytes, cp)
                stage        = staging_data.get('stage')
            except Exception as _se:
                print(f'[Staging] Error: {_se}')
                # Graceful fallback to probability-based staging
                p = cp.get('p_malignant', 50) / 100.0
                if p < 0.65:   stage = 'Stage I'
                elif p < 0.80: stage = 'Stage II'
                elif p < 0.92: stage = 'Stage III'
                else:           stage = 'Stage IV'

        col('predictions').insert_one({
            'patient_id':        req['patient_id'],
            'request_id':        request_id,
            'lab_result_id':     lab['id'],
            'features':          adj,
            'result':            result,
            'confidence':        confidence,
            'stage':             stage,
            'staging_data':      staging_data,   # full histopathology staging breakdown
            'cnn_result':        result,
            'cnn_confidence':    confidence,
            'cnn_used':          True,
            'model_used':        model_used,
            'doctor_notes':      request.form.get('doctor_notes',''),
            'determined_by':     session['user_id'],
            'created_at':        now_str(),
            'updated_at':        now_str()
        })
        lbl = 'MALIGNANT' if result==1 else 'BENIGN'
        stage_str = f' — {stage}' if stage else ''
        col('lab_requests').update_one(
            {'_id': oid(request_id)},
            {'$set': {'status':'completed','updated_at': now_str()}})
        # Bust doctor's dashboard cache after completing a diagnosis
        _invalidate_dashboard(session['user_id'])

        notify_role('admin',
            f"🏥 {req['patient_name']} [{req['patient_id']}] → {lbl}{stage_str} ({confidence:.1f}%)",
            url_for('all_predictions'))

        flash(f"Determination saved: {lbl}{stage_str} ({confidence:.1f}%)", 'success')
        return redirect(url_for('my_predictions'))

    return render_template('review_results.html', user=cu(),
                           req=req, lab_result=lab,
                           features=FEATURES, feat_values=feat_values,
                           feature_defaults=FEATURE_DEFAULTS)

# ── Predictions ───────────────────────────────────────────────────────────────
@app.route('/predictions/mine')
@role_required('doctor','admin')
def my_predictions():
    q   = request.args.get('q','').strip()
    uid = session['user_id']
    raw = list(col('predictions').find({'determined_by': uid}).sort('created_at',-1))
    rows = _enrich_predictions(raw, q)
    return render_template('my_predictions.html', user=cu(), predictions=rows, q=q, is_admin=False)

@app.route('/predictions/all')
@role_required('admin', 'data_manager')
def all_predictions():
    q   = request.args.get('q','').strip()
    raw = list(col('predictions').find().sort('created_at',-1))
    rows = _enrich_predictions(raw, q)
    return render_template('my_predictions.html', user=cu(), predictions=rows, q=q, is_admin=True)

def _enrich_predictions(raw, q=''):
    rows = []
    for r in raw:
        d  = doc(r)
        pt = _cached_patient(r['patient_id'])
        dr = _cached_user(r.get('determined_by',''))
        d['full_name']            = pt['full_name']              if pt else '—'
        d['contact']              = pt.get('contact','')         if pt else '—'
        d['gender']               = pt.get('gender','')          if pt else '—'
        d['doctor_name']          = dr['full_name']              if dr else '—'
        d['doctor_specialization']= dr.get('specialization','')  if dr else ''
        if q and q.lower() not in d['full_name'].lower() and q.lower() not in r['patient_id'].lower():
            continue
        rows.append(d)
    return rows

@app.route('/predictions/<pred_id>')
@login_required
def prediction_detail(pred_id):
    pr  = col('predictions').find_one({'_id': oid(pred_id)})
    if not pr:
        flash('Not found.','danger'); return redirect(url_for('dashboard'))
    pr  = doc(pr)
    pt  = _cached_patient(pr['patient_id'])
    dr  = _cached_user(pr.get('determined_by',''))
    pr.update({
        'full_name':             pt['full_name']              if pt else '—',
        'contact':               pt.get('contact','')         if pt else '—',
        'email':                 pt.get('email','')           if pt else '—',
        'gender':                pt.get('gender','')          if pt else '—',
        'date_of_birth':         pt.get('date_of_birth','')   if pt else '—',
        'doctor_name':           dr['full_name']              if dr else '—',
        'doctor_specialization': dr.get('specialization','')  if dr else '',
    })
    lab = col('lab_results').find_one({'request_id': pr.get('request_id','')})
    return render_template('prediction_detail.html', user=cu(),
                           pred=pr, lab_result=doc(lab) if lab else None)

@app.route('/predictions/<pred_id>/delete', methods=['POST'])
@role_required('admin','doctor')
def delete_prediction(pred_id):
    col('predictions').delete_one({'_id': oid(pred_id)})
    flash('Deleted.','success')
    return redirect(url_for('my_predictions'))

# ── PDF Export ─────────────────────────────────────────────────────────────────
@app.route('/export/pdf/<patient_id>')
@role_required('data_manager')
def export_pdf_single(patient_id):
    from src.services.pdf_generator import generate_single_pdf
    path = generate_single_pdf(patient_id)
    if not path:
        flash('No predictions found.','danger')
        return redirect(url_for('all_predictions'))
    return send_file(path, as_attachment=True,
                     download_name=f'report_{patient_id}.pdf',
                     mimetype='application/pdf')

@app.route('/export/pdf/all')
@role_required('data_manager')
def export_pdf_all():
    from src.services.pdf_generator import generate_all_pdf
    return send_file(generate_all_pdf(), as_attachment=True,
                     download_name='all_patients_report.pdf',
                     mimetype='application/pdf')

# ── Admin: Users ──────────────────────────────────────────────────────────────
@app.route('/admin/users')
@role_required('admin')
def admin_users():
    users = docs(col('users').find({},{'password':0}))
    return render_template('admin_users.html', user=cu(), users=users)

@app.route('/admin/users/create', methods=['GET','POST'])
@role_required('admin')
def create_user():
    users = docs(col('users').find({},{'password':0}))
    if request.method == 'POST':
        full_name = request.form.get('full_name','').strip()
        username = request.form.get('username','').strip()
        email = request.form.get('email','').strip()
        contact_input = request.form.get('contact','').strip()
        role = request.form.get('role','').strip()
        password = request.form.get('password','').strip()
        specialization = request.form.get('specialization','').strip()
        contact, phone_error = normalize_phone_number(contact_input)
        
        if not all([full_name, username, email, role, password]):
            flash('Please fill all required fields to create a user.','danger')
            return render_template('admin_users.html', user=cu(), users=users)
        if role == 'doctor' and not specialization:
            flash('Please select a specialization for the doctor.','danger')
            return render_template('admin_users.html', user=cu(), users=users)
        if not is_valid_email(email):
            flash('Please provide a valid email address.','danger')
            return render_template('admin_users.html', user=cu(), users=users)
        if phone_error:
            flash(phone_error, 'danger')
            return render_template('admin_users.html', user=cu(), users=users)
        if len(password) < 6:
            flash('Password must be at least 6 characters long.','danger')
            return render_template('admin_users.html', user=cu(), users=users)
        
        # Check if username or email already exists
        if col('users').find_one({'$or': [{'username': username}, {'email': email}]}):
            flash('Username or email already exists.','danger')
            return render_template('admin_users.html', user=cu(), users=users)
        
        # Create new user — must change password on first login
        user_data = {
            'full_name': full_name,
            'username': username,
            'email': email,
            'contact': contact,
            'role': role,
            'specialization': specialization if role == 'doctor' else '',
            'password': hash_pw(password),
            'must_change_password': True,
            'created_at': now_str()
        }
        
        col('users').insert_one(user_data)
        flash(f'User {username} created successfully.','success')
        return redirect(url_for('admin_users'))
    
    return render_template('admin_users.html', user=cu())

@app.route('/admin/users/<uid>/json')
@role_required('admin')
def get_user_json(uid):
    u = col('users').find_one({'_id': oid(uid)})
    if not u:
        return jsonify({'error': 'Not found'}), 404
    u = doc(u)
    return jsonify({
        'id':             u.get('id',''),
        'full_name':      u.get('full_name',''),
        'username':       u.get('username',''),
        'email':          u.get('email',''),
        'contact':        u.get('contact',''),
        'role':           u.get('role',''),
        'specialization': u.get('specialization',''),
    })

@app.route('/admin/users/<uid>/edit', methods=['GET','POST'])
@role_required('admin')
def edit_user(uid):
    uid = str(uid)  # Ensure uid is a string
    edit_user = col('users').find_one({'_id': oid(uid)})
    
    if not edit_user:
        flash('User not found.','danger')
        return redirect(url_for('admin_users'))
    
    edit_user = doc(edit_user)  # convert _id → id
    
    if request.method == 'POST':
        full_name = request.form.get('full_name','').strip()
        username = request.form.get('username','').strip()
        email = request.form.get('email','').strip()
        contact_input = request.form.get('contact','').strip()
        role = request.form.get('role','').strip()
        password = request.form.get('password','').strip()
        specialization = request.form.get('specialization','').strip()
        contact, phone_error = normalize_phone_number(contact_input)
        
        if not all([full_name, username, email, role]):
            flash('Name, username, email, and role are required.','danger')
            return render_template('admin_users.html', user=cu(), edit_user=edit_user)
        if role == 'doctor' and not specialization:
            flash('Please select a specialization for the doctor.','danger')
            return render_template('admin_users.html', user=cu(), edit_user=edit_user)
        if not is_valid_email(email):
            flash('Please provide a valid email address.','danger')
            return render_template('admin_users.html', user=cu(), edit_user=edit_user)
        if phone_error:
            flash(phone_error, 'danger')
            return render_template('admin_users.html', user=cu(), edit_user=edit_user)
        if password and len(password) < 6:
            flash('If changing password, use at least 6 characters.','danger')
            return render_template('admin_users.html', user=cu(), edit_user=edit_user)
        
        # Check if username or email already exists (excluding current user)
        existing_user = col('users').find_one({
            '$and': [
                {'_id': {'$ne': oid(uid)}},
                {'$or': [{'username': username}, {'email': email}]}
            ]
        })
        
        if existing_user:
            flash('Username or email already exists.','danger')
            return render_template('admin_users.html', user=cu(), edit_user=edit_user)
        
        # Update user data
        update_data = {
            'full_name': full_name,
            'username': username,
            'email': email,
            'contact': contact,
            'role': role,
            'specialization': specialization if role == 'doctor' else '',
            'updated_at': now_str()
        }
        
        if password:  # Only update password if provided
            update_data['password'] = hash_pw(password)
        
        col('users').update_one(
            {'_id': oid(uid)},
            {'$set': update_data}
        )
        _invalidate_user_cache(uid)
        
        flash('User updated successfully.','success')
        return redirect(url_for('admin_users'))
    
    return render_template('admin_users.html', user=cu(), edit_user=edit_user)

@app.route('/admin/users/<uid>/delete', methods=['POST'])
@role_required('admin')
def delete_user(uid):
    if uid == session['user_id']:
        flash('Cannot delete yourself.','danger')
        return redirect(url_for('admin_users'))
    
    col('users').delete_one({'_id': oid(uid)})
    flash('User removed.','success')
    return redirect(url_for('admin_users'))

# ── Admin: System Monitoring ─────────────────────────────────────────────────────
@app.route('/admin/monitoring')
@role_required('admin')
def admin_monitoring():
    try:
        from src.services.monitoring_system import get_system_performance, check_system_drift, generate_drift_alert
        performance_metrics = get_system_performance()
        drift_result = check_system_drift()
        drift_alert = generate_drift_alert(drift_result) if drift_result.get('drift_detected') else None
    except Exception:
        performance_metrics = {}; drift_result = {'drift_detected': False}; drift_alert = None
    return render_template('admin_monitoring.html', user=cu(),
                           performance_metrics=performance_metrics,
                           drift_result=drift_result, drift_alert=drift_alert)

@app.route('/admin/monitoring/export')
@role_required('admin')
def admin_monitoring_export():
    try:
        from src.services.monitoring_system import export_monitoring_report
        filename = export_monitoring_report()
        if filename:
            return send_file(filename, as_attachment=True,
                             download_name=f'monitoring_{datetime.now().strftime("%Y%m%d_%H%M%S")}.json',
                             mimetype='application/json')
    except Exception:
        pass
    flash('Failed to export monitoring data.','danger')
    return redirect(url_for('admin_monitoring'))

# ── Serve uploaded files from /tmp on Render ──────────────────────────────────
@app.route('/uploads/<path:filename>')
def serve_upload(filename):
    """Serve uploaded files — works both locally and on Render (/tmp)."""
    from flask import send_from_directory
    return send_from_directory(app.config['UPLOAD_FOLDER'], filename)

# ── Rwanda Locations API ──────────────────────────────────────────────────────
_RWANDA_DATA = None

def _rwanda():
    global _RWANDA_DATA
    if _RWANDA_DATA is None:
        fp = os.path.join(BASE_DIR, 'static', 'rwanda_locations.json')
        with open(fp, 'r', encoding='utf-8') as f:
            _RWANDA_DATA = json.load(f)
    return _RWANDA_DATA

@app.route('/api/rwanda/provinces')
def api_rwanda_provinces():
    return jsonify(_rwanda()['provinces'])

@app.route('/api/rwanda/districts/<province>')
def api_rwanda_districts(province):
    d = _rwanda()['districts']
    key = next((k for k in d if k.lower() == province.lower()), None)
    return jsonify(d.get(key, []))

@app.route('/api/rwanda/sectors/<province>/<district>')
def api_rwanda_sectors(province, district):
    d = _rwanda()['sectors']
    key = next((k for k in d if k.lower() == f"{province}/{district}".lower()), None)
    return jsonify(d.get(key, []))

@app.route('/api/rwanda/cells/<province>/<district>/<sector>')
def api_rwanda_cells(province, district, sector):
    d = _rwanda()['cells']
    key = next((k for k in d if k.lower() == f"{province}/{district}/{sector}".lower()), None)
    return jsonify(d.get(key, []))

@app.route('/api/rwanda/villages/<province>/<district>/<sector>/<cell>')
def api_rwanda_villages(province, district, sector, cell):
    d = _rwanda()['villages']
    key = next((k for k in d if k.lower() == f"{province}/{district}/{sector}/{cell}".lower()), None)
    return jsonify(d.get(key, []))

def _get_email_settings():
    """Load email settings from DB, fall back to .env values."""
    try:
        doc_settings = col('system_settings').find_one({'key': 'email_config'})
        if doc_settings:
            return doc_settings.get('value', {})
    except Exception:
        pass
    # Fallback to .env
    return {
        'server': os.environ.get('EMAIL_SERVER', 'smtp.gmail.com'),
        'port': int(os.environ.get('EMAIL_PORT', '587')),
        'username': os.environ.get('EMAIL_USERNAME', ''),
        'password': '',  # never expose stored password in form
        'from_name': os.environ.get('EMAIL_FROM_NAME', 'BreastCare AI'),
    }

# ── Admin: Email Settings ────────────────────────────────────────────────

@app.route('/admin/email-settings', methods=['GET','POST'])
@role_required('admin')
def admin_email_settings():
    """Email settings configuration page for administrators."""
    if request.method == 'POST':
        action = request.form.get('action', 'save')
        
        if action == 'save':
            # Save email settings to database
            settings = {
                'server': request.form.get('server', '').strip(),
                'port': int(request.form.get('port', '587')),
                'username': request.form.get('username', '').strip(),
                'password': request.form.get('password', '').strip(),
                'from_name': request.form.get('from_name', 'BreastCare AI').strip()
            }
            
            col('system_settings').update_one(
                {'key': 'email_config'},
                {'$set': {'value': settings, 'updated_at': now_str()}},
                upsert=True
            )
            
            flash('Email settings saved successfully!', 'success')
            return redirect(url_for('admin_email_settings'))
        
        elif action == 'test':
            # Send test email
            from email.mime.multipart import MIMEMultipart
            from email.mime.text import MIMEText
            
            settings = _get_email_settings()
            test_to = request.form.get('test_email', '').strip()
            
            if not test_to:
                flash('Please enter a test email address.', 'danger')
                return redirect(url_for('admin_email_settings'))
            
            try:
                msg = MIMEMultipart()
                msg['From'] = f"{settings['from_name']} <{settings['username']}>"
                msg['To'] = test_to
                msg['Subject'] = 'Test Email - BreastCare AI'
                
                body = f"""
This is a test email from BreastCare AI.

If you receive this, your email configuration is working correctly.

Best regards,
BreastCare AI Team
                """
                
                msg.attach(MIMEText(body, 'plain'))
                
                # Send email
                if settings['port'] == 465:
                    import ssl
                    context = ssl.create_default_context()
                    with smtplib.SMTP_SSL(settings['server'], settings['port'], context=context) as server:
                        server.login(settings['username'], settings['password'])
                        server.sendmail(settings['username'], test_to, msg.as_string())
                else:
                    with smtplib.SMTP(settings['server'], settings['port']) as server:
                        server.ehlo()
                        server.starttls()
                        server.login(settings['username'], settings['password'])
                        server.sendmail(settings['username'], test_to, msg.as_string())
                
                flash('Test email sent successfully!', 'success')
            except Exception as e:
                flash(f'Failed to send test email: {str(e)}', 'danger')
    
    # Load current settings
    settings = _get_email_settings()
    return render_template('admin_email_settings.html', user=cu(), settings=settings)

if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    # Debug off by default in production — set FLASK_DEBUG=true only for local dev
    debug = os.environ.get('FLASK_DEBUG', 'false').lower() == 'true'
    app.run(host='0.0.0.0', debug=debug, port=port, use_reloader=False)
