from flask import Flask, render_template, request, redirect, url_for, flash, jsonify, send_file, abort, session, has_app_context
from flask_sqlalchemy import SQLAlchemy
from flask_login import LoginManager, UserMixin, login_user, login_required, logout_user, current_user
from flask_cors import CORS
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
from datetime import datetime, timedelta
import io
import base64
import csv
import logging
import traceback
from itertools import groupby
import json
import os
import re
import ipaddress
import secrets
import hashlib
import ssl
import requests
import shutil
import subprocess
import uuid
import zipfile
from urllib import request as http_request
from urllib import error as http_error
from urllib import parse as http_parse
from sqlalchemy import event, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.engine import Engine
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from werkzeug.exceptions import RequestEntityTooLarge
import socket
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
import threading
import atexit
from functools import wraps
try:
    from .profile_routes import (
        MAX_PROFILE_IMAGE_BYTES,
        MAX_PROFILE_UPLOAD_OVERHEAD_BYTES,
        create_profile_blueprint,
        read_profile_image,
    )
except ImportError:
    from profile_routes import (
        MAX_PROFILE_IMAGE_BYTES,
        MAX_PROFILE_UPLOAD_OVERHEAD_BYTES,
        create_profile_blueprint,
        read_profile_image,
    )

basedir = os.path.abspath(os.path.dirname(__file__))
app = Flask(
    __name__,
    template_folder=os.path.join(basedir, 'templates'),
    static_folder=os.path.join(basedir, 'assets')
)


# The Capacitor WebView loads the APK from `http://localhost` with no port, so the
# port-qualified entries alone leave every mobile preflight refused.
MOBILE_WEBVIEW_ORIGINS = ['http://localhost', 'https://localhost', 'capacitor://localhost']
default_allowed_origins = ','.join(
    ['http://localhost:3000', 'http://localhost:5000', 'http://127.0.0.1:5000',
     'http://localhost:5173', 'http://127.0.0.1:5173'] + MOBILE_WEBVIEW_ORIGINS)
allowed_origins = os.getenv('ALLOWED_ORIGINS', default_allowed_origins).split(',')

CORS(app, resources={
    r"/api/*": {
        "origins": [origin.strip() for origin in allowed_origins],
        "methods": ["GET", "POST", "PUT", "DELETE", "OPTIONS"],
        "allow_headers": ["Content-Type", "Authorization", "X-Requested-With"],
        "supports_credentials": True,
        "max_age": 3600
    }
})

# --- Config ---
assets_dir = os.path.join(basedir, 'assets')
configured_data_dir = os.getenv('PYPONDO_DATA_DIR', '').strip()
configured_main_db = os.getenv('PYPONDO_DB_PATH', '').strip()
configured_community_db = os.getenv('PYPONDO_COMMUNITY_DB_PATH', '').strip()
instance_dir = os.path.join(basedir, 'instance')
default_db_path = os.path.join(os.path.abspath(configured_data_dir), 'pccafe.db') if configured_data_dir else os.path.join(instance_dir, 'pccafe.db')
if not configured_data_dir and not os.path.isfile(default_db_path) and os.path.isfile(os.path.join(basedir, 'pccafe.db')):
    default_db_path = os.path.join(basedir, 'pccafe.db')
database_path = os.path.abspath(configured_main_db or default_db_path)
if configured_community_db:
    default_community_db = configured_community_db
elif configured_data_dir:
    default_community_db = os.path.join(os.path.abspath(configured_data_dir), 'community_equipment.db')
elif configured_main_db:
    default_community_db = os.path.join(os.path.dirname(database_path), 'community_equipment.db')
else:
    default_community_db = os.path.join(instance_dir, 'community_equipment.db')
    if not os.path.isfile(default_community_db) and os.path.isfile(os.path.join(basedir, 'community_equipment.db')):
        default_community_db = os.path.join(basedir, 'community_equipment.db')
community_db_path = os.path.abspath(default_community_db)
# Credential store: usernames, password hashes, emails, and Google identities live
# in their own database file so sign-in does not depend on the cafe database.
configured_auth_db = os.getenv('PYPONDO_AUTH_DB_PATH', '').strip()
if configured_auth_db:
    auth_db_path = os.path.abspath(configured_auth_db)
elif configured_data_dir:
    auth_db_path = os.path.join(os.path.abspath(configured_data_dir), 'auth.db')
elif configured_main_db:
    auth_db_path = os.path.join(os.path.dirname(database_path), 'auth.db')
else:
    auth_db_path = os.path.join(instance_dir, 'auth.db')
    if not os.path.isfile(auth_db_path) and os.path.isfile(os.path.join(basedir, 'auth.db')):
        auth_db_path = os.path.join(basedir, 'auth.db')
auth_db_path = os.path.abspath(auth_db_path)
os.makedirs(os.path.dirname(database_path), exist_ok=True)
os.makedirs(os.path.dirname(community_db_path), exist_ok=True)
os.makedirs(os.path.dirname(auth_db_path), exist_ok=True)
app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///' + database_path
app.config['SQLALCHEMY_BINDS'] = {
    'community': 'sqlite:///' + community_db_path,
    'auth': 'sqlite:///' + auth_db_path,
}
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
secret_key = os.getenv('PYPONDO_SECRET_KEY', '').strip()
if not secret_key:
    deployment_environment = (os.getenv('PYPONDO_ENV') or os.getenv('FLASK_ENV', '')).strip().lower()
    if deployment_environment == 'production':
        raise RuntimeError('PYPONDO_SECRET_KEY must be configured in production.')
    secret_key = secrets.token_urlsafe(32)
app.config['SECRET_KEY'] = secret_key

db = SQLAlchemy(app)


@event.listens_for(Engine, 'connect')
def configure_sqlite_connection(connection, _record):
    if connection.__class__.__module__.startswith('sqlite3'):
        cursor = connection.cursor()
        cursor.execute('PRAGMA foreign_keys = ON')
        cursor.execute('PRAGMA busy_timeout = 5000')
        cursor.close()


login_manager = LoginManager()
login_manager.init_app(app)
login_manager.login_view = 'login'

# --- Execution Time Tracking ---
def track_execution_time(f):
    """Decorator to track and record function execution time in response headers."""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        start_time = time.time()
        result = f(*args, **kwargs)
        elapsed_ms = int((time.time() - start_time) * 1000)
        
        # Add timing header to response
        try:
            if hasattr(result, 'headers'):
                result.headers['X-Response-Time'] = str(elapsed_ms)
            elif isinstance(result, tuple) and len(result) >= 2:
                headers = result[1] if isinstance(result[1], dict) else {}
                headers['X-Response-Time'] = str(elapsed_ms)
                result = (result[0], headers) + result[2:] if len(result) > 2 else (result[0], headers)
        except Exception:
            pass
        
        return result
    return decorated_function

ALLOWED_LAN_COMMANDS = {"lock", "restart", "shutdown", "wake", "collect_errors"}
APP_VERSION = os.getenv("PYPONDO_APP_VERSION", "1.0.0").strip() or "1.0.0"
# Google sign-in (OAuth 2.0 authorization code flow). Both values come from the
# Google Cloud Console credentials page; when they are missing the login page
# simply hides the "Sign in with Google" button.
GOOGLE_CLIENT_ID = os.getenv('GOOGLE_CLIENT_ID', '').strip()
GOOGLE_CLIENT_SECRET = os.getenv('GOOGLE_CLIENT_SECRET', '').strip()
GOOGLE_REDIRECT_URI = os.getenv('GOOGLE_REDIRECT_URI', '').strip()
GOOGLE_AUTH_ENDPOINT = 'https://accounts.google.com/o/oauth2/v2/auth'
GOOGLE_TOKEN_ENDPOINT = 'https://oauth2.googleapis.com/token'
GOOGLE_USERINFO_ENDPOINT = 'https://openidconnect.googleapis.com/v1/userinfo'
google_oauth_enabled = bool(GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET)
LAN_AGENT_CONFIG_PATH = os.path.join(basedir, 'lan_agent_config.json')
def load_lan_agent_config():
    try:
        with open(LAN_AGENT_CONFIG_PATH, 'r', encoding='utf-8') as config_file:
            value = json.load(config_file)
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}

LAN_AGENT_CONFIG = load_lan_agent_config()
LAN_SCAN_CACHE = {}
LAN_SCAN_LOCK = threading.Lock()
LAN_SCAN_SLOTS = threading.BoundedSemaphore(2)
PC_REGISTRATION_LOCK = threading.Lock()
PRIVATE_LAN_NETWORKS = tuple(ipaddress.IPv4Network(cidr) for cidr in ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16'))
NETWORK_CMD_CACHE = {}
NETWORK_CMD_CACHE_LOCK = threading.Lock()
HOSTNAME_CACHE = {}
HOSTNAME_CACHE_LOCK = threading.Lock()
PUBLIC_TUNNEL_LOCK = threading.Lock()
PUBLIC_TUNNEL_URL_PATTERN = re.compile(r"https://[-a-zA-Z0-9.]+trycloudflare\.com(?:/[^\s]*)?", re.IGNORECASE)
PUBLIC_TUNNEL_STATE = {
    "process": None,
    "status": "idle",
    "url": "",
    "error": "",
    "binary_path": "",
    "local_url": "",
    "last_output": "",
}

# Global tracking for ping processes to prevent orphaned pings on exit
ACTIVE_PING_PROCESSES = set()
PING_LOCK = threading.Lock()

def terminate_all_ping_processes():
    """Kill all active ping processes on exit to prevent spam."""
    with PING_LOCK:
        for proc in list(ACTIVE_PING_PROCESSES):
            try:
                proc.terminate()
            except Exception:
                pass
        ACTIVE_PING_PROCESSES.clear()

atexit.register(terminate_all_ping_processes)


def terminate_public_tunnel():
    with PUBLIC_TUNNEL_LOCK:
        proc = PUBLIC_TUNNEL_STATE.get("process")
        PUBLIC_TUNNEL_STATE["process"] = None
        PUBLIC_TUNNEL_STATE["status"] = "idle"
        PUBLIC_TUNNEL_STATE["url"] = ""
        PUBLIC_TUNNEL_STATE["error"] = ""
        os.environ.pop("PYPONDO_PUBLIC_BASE_URL", None)

    if not proc:
        return

    try:
        proc.terminate()
        proc.wait(timeout=5)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


atexit.register(terminate_public_tunnel)


def hidden_subprocess_kwargs():
    if os.name != "nt":
        return {}

    kwargs = {}
    create_no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if create_no_window:
        kwargs["creationflags"] = create_no_window

    startupinfo_type = getattr(subprocess, "STARTUPINFO", None)
    startf_use_showwindow = getattr(subprocess, "STARTF_USESHOWWINDOW", 0)
    sw_hide = getattr(subprocess, "SW_HIDE", 0)
    if startupinfo_type and startf_use_showwindow:
        startupinfo = startupinfo_type()
        startupinfo.dwFlags |= startf_use_showwindow
        startupinfo.wShowWindow = sw_hide
        kwargs["startupinfo"] = startupinfo

    return kwargs


def get_cloudflared_binary_candidates():
    configured = str(os.getenv("PYPONDO_CLOUDFLARED_PATH", "")).strip()
    candidates = []
    if configured:
        candidates.append(configured)

    candidates.extend([
        shutil.which("cloudflared"),
        os.path.join(basedir, "bin", "cloudflared.exe"),
        os.path.join(basedir, "tools", "cloudflared.exe"),
        os.path.join(basedir, "cloudflared.exe"),
    ])
    return [path for path in candidates if path]


def resolve_cloudflared_binary():
    for candidate in get_cloudflared_binary_candidates():
        if candidate and os.path.exists(candidate):
            return os.path.abspath(candidate)
    return ""


def get_default_cloudflared_download_url():
    if os.name == "nt":
        return "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe"
    return "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64"


def ensure_cloudflared_binary():
    resolved = resolve_cloudflared_binary()
    if resolved:
        return resolved

    download_url = str(os.getenv("PYPONDO_CLOUDFLARED_DOWNLOAD_URL", "")).strip() or get_default_cloudflared_download_url()
    target_dir = os.path.join(basedir, "bin")
    os.makedirs(target_dir, exist_ok=True)
    target_name = "cloudflared.exe" if os.name == "nt" else "cloudflared"
    target_path = os.path.join(target_dir, target_name)

    temp_path = target_path + ".download"
    http_request.urlretrieve(download_url, temp_path)
    os.replace(temp_path, target_path)
    if os.name != "nt":
        os.chmod(target_path, 0o755)
    return os.path.abspath(target_path)


def update_public_tunnel_state(**changes):
    with PUBLIC_TUNNEL_LOCK:
        PUBLIC_TUNNEL_STATE.update(changes)


def get_public_tunnel_snapshot():
    with PUBLIC_TUNNEL_LOCK:
        proc = PUBLIC_TUNNEL_STATE.get("process")
        alive = bool(proc and proc.poll() is None)
        return {
            "status": PUBLIC_TUNNEL_STATE.get("status", "idle"),
            "url": PUBLIC_TUNNEL_STATE.get("url", ""),
            "error": PUBLIC_TUNNEL_STATE.get("error", ""),
            "binary_path": PUBLIC_TUNNEL_STATE.get("binary_path", ""),
            "local_url": PUBLIC_TUNNEL_STATE.get("local_url", ""),
            "last_output": PUBLIC_TUNNEL_STATE.get("last_output", ""),
            "running": alive,
        }


def _public_tunnel_reader(proc):
    try:
        stream = proc.stdout
        if stream is None:
            return
        for raw_line in stream:
            line = str(raw_line or "").strip()
            if not line:
                continue
            update_public_tunnel_state(last_output=line)
            match = PUBLIC_TUNNEL_URL_PATTERN.search(line)
            if match:
                public_url = match.group(0).rstrip("/")
                os.environ["PYPONDO_PUBLIC_BASE_URL"] = public_url
                update_public_tunnel_state(status="ready", url=public_url, error="")
    finally:
        os.environ.pop("PYPONDO_PUBLIC_BASE_URL", None)
        update_public_tunnel_state(process=None, status="stopped", url="")


def start_public_tunnel(local_port):
    snapshot = get_public_tunnel_snapshot()
    if snapshot["running"] and snapshot["url"]:
        return True, snapshot

    try:
        binary_path = ensure_cloudflared_binary()
    except Exception as exc:
        update_public_tunnel_state(status="error", error=f"cloudflared download failed: {exc}")
        return False, get_public_tunnel_snapshot()

    local_url = f"http://127.0.0.1:{int(local_port)}"
    command = [binary_path, "tunnel", "--url", local_url, "--no-autoupdate"]
    
    # Support custom hostname via environment variable (e.g., PYPONDO_TUNNEL_HOSTNAME=cybercore.com)
    custom_hostname = os.getenv("PYPONDO_TUNNEL_HOSTNAME", "").strip()
    if custom_hostname:
        command.extend(["--hostname", custom_hostname])

    try:
        proc = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            **hidden_subprocess_kwargs(),
        )
    except Exception as exc:
        update_public_tunnel_state(
            status="error",
            error=f"cloudflared start failed: {exc}",
            binary_path=binary_path,
            local_url=local_url,
        )
        return False, get_public_tunnel_snapshot()

    update_public_tunnel_state(
        process=proc,
        status="starting",
        url="",
        error="",
        binary_path=binary_path,
        local_url=local_url,
        last_output="Launching cloudflared quick tunnel...",
    )

    threading.Thread(target=_public_tunnel_reader, args=(proc,), daemon=True).start()

    deadline = time.time() + 30
    while time.time() < deadline:
        snapshot = get_public_tunnel_snapshot()
        if snapshot["url"]:
            return True, snapshot
        if not snapshot["running"] and snapshot["status"] in {"error", "stopped"}:
            break
        time.sleep(0.25)

    terminate_public_tunnel()
    update_public_tunnel_state(status="error", error="Timed out while waiting for a public route from cloudflared.")
    return False, get_public_tunnel_snapshot()


# --- Database Models ---

class AuthUser(db.Model):
    """Credential record living in the dedicated auth database.

    ``id`` mirrors the id of the corresponding :class:`User` row in the cafe
    database. Password hashes, emails, and Google identities are only ever
    read/written here; the cafe database keeps business data (role, sessions).
    """
    __bind_key__ = 'auth'
    __tablename__ = 'auth_users'
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    email = db.Column(db.String(255), unique=True, nullable=True)
    password_hash = db.Column(db.String(255), nullable=True)  # null for Google-only accounts
    google_sub = db.Column(db.String(64), unique=True, nullable=True)
    provider = db.Column(db.String(32), nullable=False, default='local')
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.now)

    def check_password(self, password):
        return bool(self.password_hash) and check_password_hash(self.password_hash, password)


class User(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    password_hash = db.Column(db.String(120), nullable=False)
    is_admin = db.Column(db.Boolean, default=False)
    # Staff roles remain separate from the legacy cafe administrator.
    role = db.Column(db.String(32), nullable=False, default="student")
    full_name = db.Column(db.String(160), nullable=True)
    is_active_staff = db.Column(db.Boolean, nullable=False, default=True)
    profile_picture = db.Column(db.LargeBinary, nullable=True)
    profile_picture_mime = db.Column(db.String(32), nullable=True)
    cover_picture = db.Column(db.LargeBinary, nullable=True)
    cover_picture_mime = db.Column(db.String(32), nullable=True)
    theme = db.Column(db.String(16), nullable=False, default="light")
    font_family = db.Column(db.String(24), nullable=False, default="inter")
    font_size = db.Column(db.String(16), nullable=False, default="default")

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)
        if self.id is not None:
            account = upsert_auth_credentials(self)
            account.password_hash = self.password_hash

    def check_password(self, password):
        # auth.db is the credential source of truth; fall back to the mirrored
        # hash only when the auth record has not been migrated yet.
        account = db.session.get(AuthUser, self.id) if self.id else None
        if account is not None:
            return account.check_password(password)
        return bool(self.password_hash) and check_password_hash(self.password_hash, password)

    @property
    def is_active(self):
        return self.is_active_staff

    @property
    def can_manage_equipment(self):
        return bool(self.is_admin or self.role in {"dean", "it_technician", "laboratory_custodian"})

    @property
    def can_borrow_equipment(self):
        return self.role in {"student", "instructor"}

    @property
    def is_dean(self):
        return self.role == "dean"

    @property
    def is_management(self):
        """Staff who may approve borrowing and verify a returned item."""
        return bool(self.is_admin or self.role in {"dean", "it_technician", "laboratory_custodian"})

    @property
    def can_perform_maintenance(self):
        """Only IT technicians (and administrators) may record repair work."""
        return bool(self.is_admin or self.role == "it_technician")

    @property
    def can_manage_maintenance_schedules(self):
        """Only laboratory custodians may create or manage maintenance schedules."""
        return self.role == "laboratory_custodian"


def upsert_auth_credentials(user):
    """Return the auth-database credential row for a cafe-database user, creating it when missing."""
    account = db.session.get(AuthUser, user.id)
    if account is None:
        account = AuthUser(
            id=user.id,
            username=user.username,
            password_hash=user.password_hash,
        )
        db.session.add(account)
    elif account.username != user.username:
        account.username = user.username
    return account


def ensure_auth_database():
    """Mirror every cafe-database user into auth.db (one-time migration + seed coverage)."""
    migrated = False
    for user in User.query.all():
        account = db.session.get(AuthUser, user.id)
        if account is None:
            db.session.add(AuthUser(
                id=user.id,
                username=user.username,
                password_hash=user.password_hash,
            ))
            migrated = True
        elif account.username != user.username:
            account.username = user.username
            migrated = True
    if migrated:
        db.session.commit()
    return migrated


def authenticate_credentials(identity, password):
    """Verify a username-or-email + password pair against auth.db; return the matching User."""
    identity = str(identity or '').strip()
    if not identity or not password:
        return None
    account = AuthUser.query.filter(
        (AuthUser.username == identity) | (AuthUser.email == identity)).first()
    if account is not None:
        user = db.session.get(User, account.id)
        if user is not None and user.is_active and account.check_password(password):
            return user
        return None
    # No credential row yet (account created without the dual-write, e.g. by
    # tests or tooling): validate against the mirrored hash, then self-heal
    # the account into auth.db so later logins use the credential store.
    user = User.query.filter_by(username=identity).first()
    if user is None or not user.is_active or not user.password_hash \
            or not check_password_hash(user.password_hash, password):
        return None
    upsert_auth_credentials(user)
    db.session.commit()
    return user


class Equipment(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    asset_tag = db.Column(db.String(64), unique=True, nullable=False, index=True)
    name = db.Column(db.String(160), nullable=False)
    category = db.Column(db.String(80), nullable=False, default="IT equipment")
    serial_number = db.Column(db.String(128), nullable=True)
    room = db.Column(db.String(80), nullable=True)
    location_detail = db.Column(db.String(160), nullable=True)
    condition = db.Column(db.String(32), nullable=False, default="good")
    status = db.Column(db.String(32), nullable=False, default="available")
    accountable_to_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    last_seen_at = db.Column(db.DateTime, nullable=True)
    notes = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.now, nullable=False)
    accountable_to = db.relationship('User', foreign_keys=[accountable_to_id])


class EquipmentTransaction(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    equipment_id = db.Column(db.Integer, db.ForeignKey('equipment.id'), nullable=False, index=True)
    borrower_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    issued_by_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    borrowed_at = db.Column(db.DateTime, default=datetime.now, nullable=False)
    due_at = db.Column(db.DateTime, nullable=True)
    returned_at = db.Column(db.DateTime, nullable=True)
    condition_out = db.Column(db.String(32), nullable=False, default="good")
    condition_in = db.Column(db.String(32), nullable=True)
    notes = db.Column(db.Text, nullable=True)
    return_requested_at = db.Column(db.DateTime, nullable=True)
    return_confirmed_by_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    equipment = db.relationship('Equipment', backref='transactions')
    borrower = db.relationship('User', foreign_keys=[borrower_id])
    issued_by = db.relationship('User', foreign_keys=[issued_by_id])
    return_confirmed_by = db.relationship('User', foreign_keys=[return_confirmed_by_id])


class EquipmentLoanRequest(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    equipment_id = db.Column(db.Integer, db.ForeignKey('equipment.id'), nullable=False, index=True)
    borrower_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False, index=True)
    purpose = db.Column(db.Text, nullable=False)
    requested_at = db.Column(db.DateTime, default=datetime.now, nullable=False, index=True)
    needed_until = db.Column(db.DateTime, nullable=True)
    status = db.Column(db.String(32), nullable=False, default='pending')
    reviewed_by_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    reviewed_at = db.Column(db.DateTime, nullable=True)
    equipment = db.relationship('Equipment', backref='loan_requests')
    borrower = db.relationship('User', foreign_keys=[borrower_id])
    reviewed_by = db.relationship('User', foreign_keys=[reviewed_by_id])


class EquipmentIssue(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    equipment_id = db.Column(db.Integer, db.ForeignKey('equipment.id'), nullable=False, index=True)
    issue_type = db.Column(db.String(32), nullable=False, default="damaged")
    description = db.Column(db.Text, nullable=False)
    reported_by_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    status = db.Column(db.String(32), nullable=False, default="open")
    reported_at = db.Column(db.DateTime, default=datetime.now, nullable=False)
    resolved_at = db.Column(db.DateTime, nullable=True)
    equipment = db.relationship('Equipment', backref='issues')
    reported_by = db.relationship('User', foreign_keys=[reported_by_id])


class MaintenanceRecord(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    equipment_id = db.Column(db.Integer, db.ForeignKey('equipment.id'), nullable=False, index=True)
    activity_type = db.Column(db.String(32), nullable=False, default="inspection")
    performed_by_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    performed_at = db.Column(db.DateTime, default=datetime.now, nullable=False)
    next_due_at = db.Column(db.DateTime, nullable=True)
    findings = db.Column(db.Text, nullable=False)
    equipment = db.relationship('Equipment', backref='maintenance_records')
    performed_by = db.relationship('User', foreign_keys=[performed_by_id])


class RoomNetwork(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    room = db.Column(db.String(80), unique=True, nullable=False)
    router_name = db.Column(db.String(120), nullable=True)
    gateway_ip = db.Column(db.String(64), nullable=True)
    cidr = db.Column(db.String(64), nullable=False, unique=True)
    notes = db.Column(db.Text, nullable=True)


class PC(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(20), unique=True, nullable=False)
    is_occupied = db.Column(db.Boolean, default=False)
    lan_ip = db.Column(db.String(64), nullable=True)
    lan_port = db.Column(db.Integer, nullable=True)
    last_agent_seen_at = db.Column(db.DateTime, nullable=True)
    online_since_at = db.Column(db.DateTime, nullable=True)
    room = db.Column(db.String(80), nullable=True)
    motherboard = db.Column(db.String(255), nullable=True)
    ram_type = db.Column(db.String(80), nullable=True)
    ram_capacity = db.Column(db.String(80), nullable=True)
    error_logs = db.Column(db.Text, nullable=True)
    hardware_scanned_at = db.Column(db.DateTime, nullable=True)
    agent_token_hash = db.Column(db.String(64), nullable=True, unique=True)
    mac_address = db.Column(db.String(17), nullable=True, unique=True)


class Session(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'))
    pc_id = db.Column(db.Integer, db.ForeignKey('pc.id'))
    start_time = db.Column(db.DateTime, default=datetime.now)
    end_time = db.Column(db.DateTime, nullable=True)


class AdminLog(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    admin_name = db.Column(db.String(80))
    action = db.Column(db.String(255))
    timestamp = db.Column(db.DateTime, default=datetime.now)


class SystemErrorLog(db.Model):
    """Persisted application errors visible only to system administrators."""
    id = db.Column(db.Integer, primary_key=True)
    timestamp = db.Column(db.DateTime, default=datetime.now, nullable=False, index=True)
    level = db.Column(db.String(16), nullable=False, default="ERROR")
    source = db.Column(db.String(160), nullable=True)
    message = db.Column(db.Text, nullable=False)
    traceback = db.Column(db.Text, nullable=True)
    path = db.Column(db.String(255), nullable=True)


class SystemState(db.Model):
    """Singleton state for operational controls that affect the whole server."""
    id = db.Column(db.Integer, primary_key=True)
    lockdown = db.Column(db.Boolean, nullable=False, default=False)
    lockdown_message = db.Column(db.String(255), nullable=True)
    updated_at = db.Column(db.DateTime, default=datetime.now, nullable=False)
    updated_by = db.Column(db.String(80), nullable=True)


def record_system_error(message, *, level="ERROR", source=None, error_traceback=None, path=None):
    """Store an operational error without allowing logging to break a request."""
    if not getattr(app, "_schema_ready", False):
        return
    if not has_app_context():
        with app.app_context():
            return record_system_error(message, level=level, source=source,
                                       error_traceback=error_traceback, path=path)
    try:
        db.session.add(SystemErrorLog(
            level=str(level).upper()[:16],
            source=source,
            message=str(message)[:10000],
            traceback=error_traceback,
            path=path,
        ))
        db.session.commit()
    except Exception:
        db.session.rollback()


class SystemErrorDatabaseHandler(logging.Handler):
    """Forward application logger errors to the administrator error console."""

    def emit(self, record):
        if not getattr(app, "_schema_ready", False):
            return
        try:
            request_path = request.path if request else None
        except RuntimeError:
            request_path = None
        record_system_error(
            self.format(record),
            level=record.levelname,
            source=record.name,
            error_traceback="".join(traceback.format_exception(*record.exc_info)) if record.exc_info else None,
            path=request_path,
        )


if not any(isinstance(handler, SystemErrorDatabaseHandler) for handler in app.logger.handlers):
    system_error_handler = SystemErrorDatabaseHandler(level=logging.ERROR)
    system_error_handler.setFormatter(logging.Formatter("%(message)s"))
    app.logger.addHandler(system_error_handler)


# Community equipment ERD. Kept alongside the cafe tables because
# the application also stores PC sessions.
class CommunityRole(db.Model):
    __bind_key__ = 'community'
    __tablename__ = 'roles'
    role_id = db.Column(db.Integer, primary_key=True)
    role_name = db.Column(db.String(80), unique=True, nullable=False)
    description = db.Column(db.Text)


class CommunityUser(db.Model):
    __bind_key__ = 'community'
    __tablename__ = 'users'
    user_id = db.Column(db.Integer, primary_key=True)
    role_id = db.Column(db.Integer, db.ForeignKey('roles.role_id'), nullable=False)
    first_name = db.Column(db.String(100), nullable=False)
    last_name = db.Column(db.String(100), nullable=False)
    email = db.Column(db.String(255), unique=True, nullable=False)
    contact_number = db.Column(db.String(80))
    password_hash = db.Column(db.String(255), nullable=False)
    account_status = db.Column(db.String(32), nullable=False, default='Active', server_default='Active')
    role = db.relationship('CommunityRole')


class CommunityNotification(db.Model):
    __bind_key__ = 'community'
    __tablename__ = 'notifications'
    notification_id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.user_id'), nullable=False)
    notification_type = db.Column(db.String(80), nullable=False)
    title = db.Column(db.String(200), nullable=False)
    message = db.Column(db.Text, nullable=False)
    reference_type = db.Column(db.String(80))
    reference_id = db.Column(db.Integer)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.now, server_default=text('CURRENT_TIMESTAMP'))
    read_at = db.Column(db.DateTime)
    user = db.relationship('CommunityUser')


class CommunityAuditLog(db.Model):
    __bind_key__ = 'community'
    __tablename__ = 'audit_logs'
    audit_id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.user_id'))
    action = db.Column(db.Text, nullable=False)
    table_name = db.Column(db.String(80), nullable=False)
    record_id = db.Column(db.Integer)
    old_value = db.Column(db.Text)
    new_value = db.Column(db.Text)
    ip_address = db.Column(db.String(64))
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.now, server_default=text('CURRENT_TIMESTAMP'))
    user = db.relationship('CommunityUser')


class CommunityLaboratory(db.Model):
    __bind_key__ = 'community'
    __tablename__ = 'laboratories'
    laboratory_id = db.Column(db.Integer, primary_key=True)
    laboratory_name = db.Column(db.String(160), unique=True, nullable=False)
    location = db.Column(db.String(255))
    description = db.Column(db.Text)


class CommunityEquipmentCategory(db.Model):
    __bind_key__ = 'community'
    __tablename__ = 'equipment_categories'
    category_id = db.Column(db.Integer, primary_key=True)
    category_name = db.Column(db.String(120), unique=True, nullable=False)
    description = db.Column(db.Text)


class CommunityEquipmentStatus(db.Model):
    __bind_key__ = 'community'
    __tablename__ = 'equipment_statuses'
    status_id = db.Column(db.Integer, primary_key=True)
    status_name = db.Column(db.String(80), unique=True, nullable=False)
    description = db.Column(db.Text)


class CommunityEquipmentCondition(db.Model):
    __bind_key__ = 'community'
    __tablename__ = 'equipment_conditions'
    condition_id = db.Column(db.Integer, primary_key=True)
    condition_name = db.Column(db.String(80), unique=True, nullable=False)
    description = db.Column(db.Text)


class CommunityMaintenancePriority(db.Model):
    __bind_key__ = 'community'
    __tablename__ = 'maintenance_priorities'
    priority_id = db.Column(db.Integer, primary_key=True)
    priority_name = db.Column(db.String(80), unique=True, nullable=False)
    severity_level = db.Column(db.Integer, unique=True, nullable=False)
    description = db.Column(db.Text)


class CommunityEquipment(db.Model):
    __bind_key__ = 'community'
    __tablename__ = 'equipment'
    equipment_id = db.Column(db.Integer, primary_key=True)
    laboratory_id = db.Column(db.Integer, db.ForeignKey('laboratories.laboratory_id'), nullable=False)
    category_id = db.Column(db.Integer, db.ForeignKey('equipment_categories.category_id'), nullable=False)
    equipment_code = db.Column(db.String(100), unique=True, nullable=False)
    equipment_name = db.Column(db.String(200), nullable=False)
    brand = db.Column(db.String(120))
    model = db.Column(db.String(120))
    serial_number = db.Column(db.String(160), unique=True)
    acquisition_date = db.Column(db.Date)
    acquisition_cost = db.Column(db.Float)
    description = db.Column(db.Text)
    condition_status = db.Column(db.String(80), nullable=False, default='Good', server_default='Good')
    owner_user_id = db.Column(db.Integer, db.ForeignKey('users.user_id'), index=True)
    laboratory = db.relationship('CommunityLaboratory')
    category = db.relationship('CommunityEquipmentCategory')
    owner = db.relationship('CommunityUser', foreign_keys=[owner_user_id])


class CommunityEquipmentQRCode(db.Model):
    __bind_key__ = 'community'
    __tablename__ = 'equipment_qr_codes'
    qr_id = db.Column(db.Integer, primary_key=True)
    equipment_id = db.Column(db.Integer, db.ForeignKey('equipment.equipment_id'), nullable=False, unique=True)
    qr_value = db.Column(db.String(255), unique=True, nullable=False)
    generated_at = db.Column(db.DateTime, nullable=False, default=datetime.now, server_default=text('CURRENT_TIMESTAMP'))
    is_active = db.Column(db.Boolean, nullable=False, default=True, server_default=text('1'))
    __table_args__ = (db.CheckConstraint('is_active IN (0, 1)'),)
    equipment = db.relationship('CommunityEquipment')


class CommunityEquipmentScanSubmission(db.Model):
    __bind_key__ = 'community'
    __tablename__ = 'equipment_scan_submissions'
    submission_id = db.Column(db.Integer, primary_key=True)
    equipment_id = db.Column(db.Integer, db.ForeignKey('equipment.equipment_id'), nullable=False, index=True)
    full_name = db.Column(db.String(200), nullable=False)
    program = db.Column(db.String(160), nullable=False)
    year_level = db.Column(db.String(40), nullable=False)
    submitted_at = db.Column(db.DateTime, nullable=False, default=datetime.now, server_default=text('CURRENT_TIMESTAMP'), index=True)
    equipment = db.relationship('CommunityEquipment')


class CommunityEquipmentStatusHistory(db.Model):
    __bind_key__ = 'community'
    __tablename__ = 'equipment_status_history'
    status_history_id = db.Column(db.Integer, primary_key=True)
    equipment_id = db.Column(db.Integer, db.ForeignKey('equipment.equipment_id'), nullable=False)
    status_id = db.Column(db.Integer, db.ForeignKey('equipment_statuses.status_id'), nullable=False)
    changed_by = db.Column(db.Integer, db.ForeignKey('users.user_id'), nullable=False)
    changed_at = db.Column(db.DateTime, nullable=False, default=datetime.now, server_default=text('CURRENT_TIMESTAMP'))
    remarks = db.Column(db.Text)
    __table_args__ = (db.Index('ix_equipment_status_latest', 'equipment_id', 'changed_at', 'status_history_id'),)
    equipment = db.relationship('CommunityEquipment')
    status = db.relationship('CommunityEquipmentStatus')
    actor = db.relationship('CommunityUser')


class CommunityBorrowing(db.Model):
    __bind_key__ = 'community'
    __tablename__ = 'borrowings'
    borrowing_id = db.Column(db.Integer, primary_key=True)
    borrower_id = db.Column(db.Integer, db.ForeignKey('users.user_id'), nullable=False)
    approved_by = db.Column(db.Integer, db.ForeignKey('users.user_id'))
    borrow_date = db.Column(db.DateTime, nullable=False, default=datetime.now, server_default=text('CURRENT_TIMESTAMP'))
    expected_return_date = db.Column(db.DateTime, nullable=False)
    actual_return_date = db.Column(db.DateTime)
    borrowing_status = db.Column(db.String(40), nullable=False, default='Borrowed', server_default='Borrowed')
    purpose = db.Column(db.Text)
    review_reason = db.Column(db.Text)
    borrower = db.relationship('CommunityUser', foreign_keys=[borrower_id])
    approver = db.relationship('CommunityUser', foreign_keys=[approved_by])
    student_details = db.relationship(
        'CommunityBorrowingStudentDetails', back_populates='borrowing',
        uselist=False, cascade='all, delete-orphan')

    # Compatibility accessors keep existing templates and API serializers
    # readable while the values now live in their dedicated table.
    @property
    def student_name(self):
        return self.student_details.full_name if self.student_details else None

    @property
    def student_program(self):
        return self.student_details.program if self.student_details else None

    @property
    def student_year(self):
        return self.student_details.year_level if self.student_details else None

    @property
    def submission_key(self):
        return self.student_details.submission_key if self.student_details else None


class CommunityBorrowingStudentDetails(db.Model):
    """Optional public-student details for a borrowing request.

    Authenticated users are represented by ``borrower_id``. QR submissions do
    not have an account, so their supplied name/program/year and idempotency
    token belong in this separate one-to-one record instead of the borrowing
    transaction or the users table.
    """
    __bind_key__ = 'community'
    __tablename__ = 'borrowing_student_details'
    detail_id = db.Column(db.Integer, primary_key=True)
    borrowing_id = db.Column(
        db.Integer, db.ForeignKey('borrowings.borrowing_id'),
        nullable=False, unique=True, index=True)
    full_name = db.Column(db.String(200), nullable=False)
    program = db.Column(db.String(160), nullable=False)
    year_level = db.Column(db.String(40), nullable=False)
    submission_key = db.Column(db.String(64), unique=True, nullable=True)
    borrowing = db.relationship('CommunityBorrowing', back_populates='student_details')


class CommunityBorrowingItem(db.Model):
    __bind_key__ = 'community'
    __tablename__ = 'borrowing_items'
    borrowing_item_id = db.Column(db.Integer, primary_key=True)
    borrowing_id = db.Column(db.Integer, db.ForeignKey('borrowings.borrowing_id'), nullable=False)
    equipment_id = db.Column(db.Integer, db.ForeignKey('equipment.equipment_id'), nullable=False)
    __table_args__ = (db.UniqueConstraint('borrowing_id', 'equipment_id'),)
    borrowing = db.relationship('CommunityBorrowing', backref='items')
    equipment = db.relationship('CommunityEquipment')


class CommunityReturnInspection(db.Model):
    __bind_key__ = 'community'
    __tablename__ = 'return_inspections'
    inspection_id = db.Column(db.Integer, primary_key=True)
    borrowing_item_id = db.Column(db.Integer, db.ForeignKey('borrowing_items.borrowing_item_id'), nullable=False)
    inspected_by = db.Column(db.Integer, db.ForeignKey('users.user_id'), nullable=False)
    condition_status = db.Column(db.String(80), nullable=False)
    inspection_date = db.Column(db.DateTime, nullable=False, default=datetime.now, server_default=text('CURRENT_TIMESTAMP'))
    remarks = db.Column(db.Text)
    borrowing_item = db.relationship('CommunityBorrowingItem', backref='inspections')
    inspector = db.relationship('CommunityUser')


class CommunityIssue(db.Model):
    __bind_key__ = 'community'
    __tablename__ = 'issues'
    issue_id = db.Column(db.Integer, primary_key=True)
    equipment_id = db.Column(db.Integer, db.ForeignKey('equipment.equipment_id'), nullable=False)
    reported_by = db.Column(db.Integer, db.ForeignKey('users.user_id'), nullable=False)
    issue_title = db.Column(db.String(200), nullable=False)
    issue_description = db.Column(db.Text, nullable=False)
    reported_at = db.Column(db.DateTime, nullable=False, default=datetime.now, server_default=text('CURRENT_TIMESTAMP'))
    equipment = db.relationship('CommunityEquipment')
    reporter = db.relationship('CommunityUser')


class CommunityIssueImage(db.Model):
    __bind_key__ = 'community'
    __tablename__ = 'issue_images'
    image_id = db.Column(db.Integer, primary_key=True)
    issue_id = db.Column(db.Integer, db.ForeignKey('issues.issue_id'), nullable=False)
    uploaded_by = db.Column(db.Integer, db.ForeignKey('users.user_id'), nullable=False)
    image_path = db.Column(db.Text, nullable=False)
    uploaded_at = db.Column(db.DateTime, nullable=False, default=datetime.now)
    issue = db.relationship('CommunityIssue', backref='images')
    uploader = db.relationship('CommunityUser')


class CommunityMaintenanceRequest(db.Model):
    __bind_key__ = 'community'
    __tablename__ = 'maintenance_requests'
    request_id = db.Column(db.Integer, primary_key=True)
    equipment_id = db.Column(db.Integer, db.ForeignKey('equipment.equipment_id'), nullable=False)
    requested_by = db.Column(db.Integer, db.ForeignKey('users.user_id'), nullable=False)
    priority_id = db.Column(db.Integer, db.ForeignKey('maintenance_priorities.priority_id'), nullable=False)
    request_description = db.Column(db.Text, nullable=False)
    requested_at = db.Column(db.DateTime, nullable=False, default=datetime.now, server_default=text('CURRENT_TIMESTAMP'))
    due_date = db.Column(db.Date)
    request_status = db.Column(db.String(40), nullable=False, default='Pending', server_default='Pending')
    student_name = db.Column(db.String(200))
    student_program = db.Column(db.String(160))
    student_year = db.Column(db.String(40))
    student_problem = db.Column(db.Text)
    submission_key = db.Column(db.String(64), unique=True)
    is_new = db.Column(db.Boolean, nullable=False, default=False, server_default=text('0'))
    equipment = db.relationship('CommunityEquipment')
    requester = db.relationship('CommunityUser')
    priority = db.relationship('CommunityMaintenancePriority')


class CommunityMaintenanceRecord(db.Model):
    __bind_key__ = 'community'
    __tablename__ = 'maintenance_records'
    maintenance_id = db.Column(db.Integer, primary_key=True)
    request_id = db.Column(db.Integer, db.ForeignKey('maintenance_requests.request_id'))
    equipment_id = db.Column(db.Integer, db.ForeignKey('equipment.equipment_id'), nullable=False)
    technician_id = db.Column(db.Integer, db.ForeignKey('users.user_id'), nullable=False)
    maintenance_type = db.Column(db.String(100), nullable=False)
    work_description = db.Column(db.Text, nullable=False)
    findings = db.Column(db.Text)
    action_taken = db.Column(db.Text)
    maintenance_date = db.Column(db.Date, nullable=False)
    completion_date = db.Column(db.Date)
    cost = db.Column(db.Float)
    request = db.relationship('CommunityMaintenanceRequest', backref='records')
    equipment = db.relationship('CommunityEquipment')
    technician = db.relationship('CommunityUser')


class CommunityMaintenanceSchedule(db.Model):
    __bind_key__ = 'community'
    __tablename__ = 'maintenance_schedules'
    schedule_id = db.Column(db.Integer, primary_key=True)
    equipment_id = db.Column(db.Integer, db.ForeignKey('equipment.equipment_id'), nullable=False)
    assigned_to = db.Column(db.Integer, db.ForeignKey('users.user_id'))
    maintenance_type = db.Column(db.String(100), nullable=False)
    schedule_date = db.Column(db.Date, nullable=False)
    frequency_days = db.Column(db.Integer)
    description = db.Column(db.Text)
    schedule_status = db.Column(db.String(40), nullable=False, default='Scheduled', server_default='Scheduled')
    equipment = db.relationship('CommunityEquipment')
    assignee = db.relationship('CommunityUser')


class LanCommand(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    pc_name = db.Column(db.String(64), nullable=False, index=True)
    command = db.Column(db.String(32), nullable=False)
    payload_json = db.Column(db.Text, nullable=False, default="{}")
    status = db.Column(db.String(16), nullable=False, default="queued", index=True)
    attempts = db.Column(db.Integer, nullable=False, default=0)
    created_at = db.Column(db.DateTime, default=datetime.now, index=True)
    sent_at = db.Column(db.DateTime, nullable=True)
    completed_at = db.Column(db.DateTime, nullable=True)
    result_message = db.Column(db.String(512), nullable=True)


@login_manager.user_loader
def load_user(user_id):
    return db.session.get(User, int(user_id))


def ensure_pc_lan_ip_column():
    try:
        cols = [row[1] for row in db.session.execute(text("PRAGMA table_info(pc)")).fetchall()]
    except Exception:
        db.create_all()
        cols = [row[1] for row in db.session.execute(text("PRAGMA table_info(pc)")).fetchall()]
    if "lan_ip" not in cols:
        db.session.execute(text("ALTER TABLE pc ADD COLUMN lan_ip VARCHAR(64)"))
        db.session.commit()
    if "lan_port" not in cols:
        db.session.execute(text("ALTER TABLE pc ADD COLUMN lan_port INTEGER"))
        db.session.commit()
    if "last_agent_seen_at" not in cols:
        db.session.execute(text("ALTER TABLE pc ADD COLUMN last_agent_seen_at DATETIME"))
        db.session.commit()
    if "online_since_at" not in cols:
        db.session.execute(text("ALTER TABLE pc ADD COLUMN online_since_at DATETIME"))
        db.session.commit()
    if "room" not in cols:
        db.session.execute(text("ALTER TABLE pc ADD COLUMN room VARCHAR(80)"))
        db.session.commit()
    for column, definition in (
        ("motherboard", "VARCHAR(255)"),
        ("ram_type", "VARCHAR(80)"),
        ("ram_capacity", "VARCHAR(80)"),
        ("error_logs", "TEXT"),
        ("hardware_scanned_at", "DATETIME"),
        ("agent_token_hash", "VARCHAR(64)"),
        ("mac_address", "VARCHAR(17)"),
    ):
        if column not in cols:
            db.session.execute(text(f"ALTER TABLE pc ADD COLUMN {column} {definition}"))
            db.session.commit()
    db.session.execute(text('CREATE UNIQUE INDEX IF NOT EXISTS uq_pc_agent_token_hash ON pc (agent_token_hash)'))
    db.session.execute(text('CREATE UNIQUE INDEX IF NOT EXISTS uq_pc_mac_address ON pc (mac_address)'))
    db.session.commit()


def ensure_equipment_transaction_columns():
    cols = [row[1] for row in db.session.execute(text("PRAGMA table_info(equipment_transaction)")).fetchall()]
    if "return_requested_at" not in cols:
        db.session.execute(text("ALTER TABLE equipment_transaction ADD COLUMN return_requested_at DATETIME"))
    if "return_confirmed_by_id" not in cols:
        db.session.execute(text("ALTER TABLE equipment_transaction ADD COLUMN return_confirmed_by_id INTEGER"))
    db.session.commit()


def remove_legacy_payment_schema():
    """Drop the retired wallet/payment storage from existing installations."""
    user_cols = [row[1] for row in db.session.execute(text("PRAGMA table_info(user)")).fetchall()]
    if "pondo" in user_cols:
        db.session.execute(text("ALTER TABLE user DROP COLUMN pondo"))
    session_cols = [row[1] for row in db.session.execute(text("PRAGMA table_info(session)")).fetchall()]
    if "cost" in session_cols:
        db.session.execute(text("ALTER TABLE session DROP COLUMN cost"))
    if "last_charged_at" in session_cols:
        db.session.execute(text("ALTER TABLE session DROP COLUMN last_charged_at"))
    db.session.execute(text("DROP TABLE IF EXISTS payment_transaction"))
    db.session.commit()


def remove_legacy_booking_schema():
    """Drop the retired PC booking storage from existing installations."""
    db.session.execute(text("DROP TABLE IF EXISTS booking"))
    db.session.commit()


def ensure_user_role_columns():
    """Small SQLite migration for installations created before staff roles existed."""
    cols = [row[1] for row in db.session.execute(text("PRAGMA table_info(user)")).fetchall()]
    if "is_admin" not in cols:
        db.session.execute(text("ALTER TABLE user ADD COLUMN is_admin BOOLEAN DEFAULT 0"))
    if "password_hash" not in cols:
        db.session.execute(text("ALTER TABLE user ADD COLUMN password_hash VARCHAR(255) NOT NULL DEFAULT ''"))
    if "role" not in cols:
        db.session.execute(text("ALTER TABLE user ADD COLUMN role VARCHAR(32) DEFAULT 'student'"))
    if "full_name" not in cols:
        db.session.execute(text("ALTER TABLE user ADD COLUMN full_name VARCHAR(160)"))
    if "is_active_staff" not in cols:
        db.session.execute(text("ALTER TABLE user ADD COLUMN is_active_staff BOOLEAN DEFAULT 1"))
    if "profile_picture" not in cols:
        db.session.execute(text("ALTER TABLE user ADD COLUMN profile_picture BLOB"))
    if "profile_picture_mime" not in cols:
        db.session.execute(text("ALTER TABLE user ADD COLUMN profile_picture_mime VARCHAR(32)"))
    if "cover_picture" not in cols:
        db.session.execute(text("ALTER TABLE user ADD COLUMN cover_picture BLOB"))
    if "cover_picture_mime" not in cols:
        db.session.execute(text("ALTER TABLE user ADD COLUMN cover_picture_mime VARCHAR(32)"))
    if "theme" not in cols:
        db.session.execute(text("ALTER TABLE user ADD COLUMN theme VARCHAR(16) NOT NULL DEFAULT 'light'"))
    if "font_family" not in cols:
        db.session.execute(text("ALTER TABLE user ADD COLUMN font_family VARCHAR(24) NOT NULL DEFAULT 'inter'"))
    if "font_size" not in cols:
        db.session.execute(text("ALTER TABLE user ADD COLUMN font_size VARCHAR(16) NOT NULL DEFAULT 'default'"))
    db.session.execute(text("UPDATE user SET is_admin = 1 WHERE username = 'admin' AND is_admin = 0"))
    db.session.execute(text("UPDATE user SET role = 'administrator' WHERE is_admin = 1 AND (role IS NULL OR role = 'student')"))
    # Very old databases had user accounts without password hashes. Give these
    # accounts unusable random passwords instead of making blank credentials valid.
    legacy_ids = db.session.execute(text("SELECT id FROM user WHERE password_hash IS NULL OR password_hash = ''")).scalars().all()
    for legacy_id in legacy_ids:
        db.session.execute(text("UPDATE user SET password_hash = :password_hash WHERE id = :user_id"),
            {'password_hash': generate_password_hash(uuid.uuid4().hex), 'user_id': legacy_id})
    db.session.commit()


def merge_staff_roles_into_technician():
    """Collapse the legacy IT staff and IT manager roles into one IT technician role.

    Management used to be a separate staff role with its own control centre. Its
    approval, return-verification, and inventory duties now belong to the IT
    technician, so both legacy role keys are migrated and the extra rows dropped.
    """
    db.session.execute(text("UPDATE user SET role = 'it_technician' WHERE role IN ('it_staff', 'it_manager')"))
    db.session.commit()

    technician = CommunityRole.query.filter_by(role_name='it_technician').first()
    if technician is None:
        technician = CommunityRole.query.filter(
            CommunityRole.role_name.in_(['it_staff', 'it_manager'])).order_by(CommunityRole.role_id).first()
        if technician is None:
            return
        technician.role_name = 'it_technician'
        technician.description = 'IT technician'
        db.session.flush()

    for legacy_name in ('it_staff', 'it_manager'):
        stale = CommunityRole.query.filter_by(role_name=legacy_name).first()
        if stale is None or stale.role_id == technician.role_id:
            continue
        CommunityUser.query.filter_by(role_id=stale.role_id).update(
            {'role_id': technician.role_id}, synchronize_session=False)
        db.session.delete(stale)
    db.session.commit()


def current_staff_or_redirect():
    if not getattr(current_user, "can_manage_equipment", False):
        flash("Your account does not have equipment technician access.", "error")
        return False
    return True


def can_view_student_maintenance(user):
    return bool(user and (user.is_admin or user.role in {
        'dean', 'it_technician', 'laboratory_custodian'
    }))


@app.template_global()
def new_student_maintenance_count():
    return CommunityMaintenanceRequest.query.filter_by(is_new=True).count()


@app.template_global()
def pending_borrowing_count():
    # All equipment-management roles share the approval queue, including
    # borrowing requests for instructor-owned equipment.
    return CommunityBorrowing.query.filter_by(borrowing_status='Pending').count()


@app.template_global()
def network_csrf_token():
    if '_network_csrf_token' not in session:
        session['_network_csrf_token'] = secrets.token_urlsafe(32)
    return session['_network_csrf_token']


def require_network_csrf():
    expected = session.get('_network_csrf_token', '')
    json_values = request.get_json(silent=True)
    submitted = (request.form.get('csrf_token', '')
        or request.headers.get('X-CSRF-Token', '')
        or (json_values.get('csrf_token', '') if isinstance(json_values, dict) else ''))
    if not expected or not secrets.compare_digest(expected.encode(), submitted.encode()):
        abort(400, description='Invalid form token. Reload the page and try again.')


def validate_gateway_network(cidr, gateway_ip):
    try:
        network = ipaddress.IPv4Network(cidr, strict=False)
        gateway = ipaddress.IPv4Address(gateway_ip)
    except ValueError:
        raise ValueError('Enter a valid IPv4 subnet and gateway address.') from None
    if not any(network.subnet_of(private) for private in PRIVATE_LAN_NETWORKS):
        raise ValueError('Use a private campus LAN subnet.')
    if network.prefixlen > 30 or gateway not in network or gateway in {network.network_address, network.broadcast_address}:
        raise ValueError('The gateway must be a usable address inside the subnet.')
    return network, str(gateway)


def default_gateway_cidr(gateway_ip):
    """Use the common /24 campus LAN when the administrator enters only a gateway."""
    gateway = ipaddress.IPv4Address(gateway_ip)
    return str(ipaddress.IPv4Network(f'{gateway}/24', strict=False))


def room_for_ip(value):
    ip = normalize_ipv4(value or "")
    if not ip:
        return None
    for network in RoomNetwork.query.all():
        try:
            if ipaddress.ip_address(ip) in ipaddress.ip_network(network.cidr, strict=False):
                return network.room
        except ValueError:
            continue
    return None


def ensure_core_seed_data():
    seeded = False

    if not User.query.filter_by(username="admin").first():
        admin = User(username="admin", is_admin=True, role="administrator", full_name="System Administrator")
        admin.set_password("admin123")
        db.session.add(admin)
        seeded = True

    dean = User.query.filter_by(username="dean").first()
    legacy_hr = User.query.filter_by(username="hr").first()
    if dean is None and legacy_hr is not None:
        legacy_hr.username = "dean"
        legacy_hr.role = "dean"
        legacy_hr.full_name = "Asset Head"
        legacy_hr.set_password("11452360")
        seeded = True
    elif dean is None:
        dean = User(username="dean", role="dean", full_name="Asset Head")
        dean.set_password("11452360")
        db.session.add(dean)
        seeded = True
    elif dean.role != "dean":
        dean.role = "dean"
        seeded = True
    if dean is not None and dean.full_name == "Dean":
        dean.full_name = "Asset Head"
        seeded = True
    if dean is not None and not dean.check_password("11452360"):
        dean.set_password("11452360")
        seeded = True
    if legacy_hr is not None and legacy_hr is not dean:
        legacy_hr.role = "student"
        legacy_hr.is_active_staff = False
        seeded = True

    if seeded:
        db.session.commit()
    return seeded


def ensure_community_reference_data():
    roles = {
        'administrator': 'System administrator', 'dean': 'Asset Head',
        'it_technician': 'IT technician',
        'laboratory_custodian': 'Laboratory custodian',
        'instructor': 'Instructor', 'student': 'Student'
    }
    for account_role in db.session.query(User.role).distinct().all():
        role_name = account_role[0]
        if role_name and role_name not in roles:
            roles[role_name] = role_name.replace('_', ' ').title()
    for role_name, description in roles.items():
        existing_role = CommunityRole.query.filter_by(role_name=role_name).first()
        if existing_role is None:
            db.session.add(CommunityRole(role_name=role_name, description=description))
        elif role_name == 'dean' and existing_role.description != description:
            existing_role.description = description
    for name, description in [('Available', 'Available for use'), ('Borrowed', 'Currently borrowed'),
                              ('Under Maintenance', 'Unavailable during maintenance'), ('Retired', 'Retired from service'),
                              ('Lost', 'Reported missing or lost')]:
        if not CommunityEquipmentStatus.query.filter_by(status_name=name).first():
            db.session.add(CommunityEquipmentStatus(status_name=name, description=description))
    for name in ('Good', 'Fair', 'Poor', 'Damaged'):
        if not CommunityEquipmentCondition.query.filter_by(condition_name=name).first():
            db.session.add(CommunityEquipmentCondition(condition_name=name))
    priorities = CommunityMaintenancePriority.query.all()
    existing_priority_names = {priority.priority_name for priority in priorities}
    used_severity_levels = {priority.severity_level for priority in priorities}
    for name, level in [('Low', 1), ('Medium', 2), ('High', 3), ('Critical', 4)]:
        # Existing installations may already use a default severity for a
        # custom priority name. Preserve that catalog entry and only seed a
        # default when both its name and severity are available.
        if name not in existing_priority_names and level not in used_severity_levels:
            db.session.add(CommunityMaintenancePriority(priority_name=name, severity_level=level))
            existing_priority_names.add(name)
            used_severity_levels.add(level)
    if not CommunityLaboratory.query.first():
        db.session.add(CommunityLaboratory(laboratory_name='General Storage', description='Default location; edit to match the campus laboratory.'))
    if not CommunityEquipmentCategory.query.first():
        db.session.add(CommunityEquipmentCategory(category_name='General Equipment'))
    db.session.flush()

    # Keep app login accounts and ERD audit/borrowing identities aligned by email.
    for account in User.query.all():
        ensure_community_user(account)
    db.session.flush()

    # Bring existing equipment into the normalized tables once, keyed by asset tag.
    status_lookup = {s.status_name.lower(): s for s in CommunityEquipmentStatus.query.all()}
    for old_item in Equipment.query.all():
        if CommunityEquipment.query.filter_by(equipment_code=old_item.asset_tag).first():
            continue
        category_name = (old_item.category or 'General Equipment').strip() or 'General Equipment'
        category = CommunityEquipmentCategory.query.filter_by(category_name=category_name).first()
        if category is None:
            category = CommunityEquipmentCategory(category_name=category_name)
            db.session.add(category)
            db.session.flush()
        lab_name = (old_item.room or 'General Storage').strip() or 'General Storage'
        laboratory = CommunityLaboratory.query.filter_by(laboratory_name=lab_name).first()
        if laboratory is None:
            laboratory = CommunityLaboratory(laboratory_name=lab_name)
            db.session.add(laboratory)
            db.session.flush()
        serial_number = old_item.serial_number
        if serial_number and CommunityEquipment.query.filter_by(serial_number=serial_number).first():
            serial_number = None
        record = CommunityEquipment(laboratory_id=laboratory.laboratory_id, category_id=category.category_id,
            equipment_code=old_item.asset_tag, equipment_name=old_item.name, serial_number=serial_number,
            condition_status=old_item.condition or 'Good',
            description='\n'.join(filter(None, [old_item.location_detail, old_item.notes])) or None)
        db.session.add(record)
        db.session.flush()
        status_name = 'Available' if old_item.status == 'available' else ('Borrowed' if old_item.status == 'borrowed' else 'Under Maintenance')
        actor = ensure_community_user(old_item.accountable_to) if old_item.accountable_to else CommunityUser.query.first()
        if actor:
            db.session.add(CommunityEquipmentStatusHistory(equipment_id=record.equipment_id,
                status_id=status_lookup[status_name.lower()].status_id, changed_by=actor.user_id,
                remarks='Imported from the previous equipment register.'))
        # Match the format used everywhere else, and never re-insert: equipment_id
        # is unique on the QR table, so a re-run would abort the whole migration.
        if CommunityEquipmentQRCode.query.filter_by(equipment_id=record.equipment_id).first() is None:
            db.session.add(CommunityEquipmentQRCode(equipment_id=record.equipment_id,
                qr_value=equipment_qr_value(record)))

    # Preserve previous loans, issue reports, and maintenance history when
    # moving an installation onto the normalized community equipment store.
    for old_loan in EquipmentTransaction.query.order_by(EquipmentTransaction.borrowed_at).all():
        item = CommunityEquipment.query.filter_by(equipment_code=old_loan.equipment.asset_tag).first()
        borrower = ensure_community_user(old_loan.borrower)
        if not item or not borrower:
            continue
        loan = CommunityBorrowing.query.filter_by(borrower_id=borrower.user_id, borrow_date=old_loan.borrowed_at).first()
        if loan is None:
            approver = ensure_community_user(old_loan.issued_by)
            loan = CommunityBorrowing(borrower_id=borrower.user_id,
                approved_by=approver.user_id if approver else None,
                borrow_date=old_loan.borrowed_at,
                expected_return_date=old_loan.due_at or (old_loan.borrowed_at + timedelta(days=14)),
                actual_return_date=old_loan.returned_at,
                borrowing_status='Returned' if old_loan.returned_at else 'Borrowed',
                purpose=old_loan.notes)
            db.session.add(loan)
            db.session.flush()
        line = CommunityBorrowingItem.query.filter_by(borrowing_id=loan.borrowing_id, equipment_id=item.equipment_id).first()
        if line is None:
            line = CommunityBorrowingItem(borrowing_id=loan.borrowing_id, equipment_id=item.equipment_id)
            db.session.add(line)
            db.session.flush()
        if old_loan.returned_at and old_loan.condition_in and not line.inspections:
            inspector = ensure_community_user(old_loan.return_confirmed_by or old_loan.issued_by)
            if inspector:
                db.session.add(CommunityReturnInspection(borrowing_item_id=line.borrowing_item_id,
                    inspected_by=inspector.user_id, condition_status=str(old_loan.condition_in).title(),
                    inspection_date=old_loan.returned_at, remarks=old_loan.notes))

    for old_request in EquipmentLoanRequest.query.filter(EquipmentLoanRequest.status.in_(['pending', 'declined'])).all():
        item = CommunityEquipment.query.filter_by(equipment_code=old_request.equipment.asset_tag).first()
        borrower = ensure_community_user(old_request.borrower)
        if not item or not borrower:
            continue
        if CommunityBorrowing.query.filter_by(borrower_id=borrower.user_id, borrow_date=old_request.requested_at).first():
            continue
        loan = CommunityBorrowing(borrower_id=borrower.user_id,
            approved_by=ensure_community_user(old_request.reviewed_by).user_id if old_request.reviewed_by else None,
            borrow_date=old_request.requested_at,
            expected_return_date=old_request.needed_until or (old_request.requested_at + timedelta(days=14)),
            borrowing_status='Pending' if old_request.status == 'pending' else 'Declined',
            purpose=old_request.purpose)
        db.session.add(loan)
        db.session.flush()
        db.session.add(CommunityBorrowingItem(borrowing_id=loan.borrowing_id, equipment_id=item.equipment_id))

    for old_issue in EquipmentIssue.query.all():
        item = CommunityEquipment.query.filter_by(equipment_code=old_issue.equipment.asset_tag).first()
        reporter = ensure_community_user(old_issue.reported_by)
        if not item or not reporter:
            continue
        if not CommunityIssue.query.filter_by(equipment_id=item.equipment_id, reported_by=reporter.user_id,
                issue_title=old_issue.issue_type.title(), issue_description=old_issue.description).first():
            db.session.add(CommunityIssue(equipment_id=item.equipment_id, reported_by=reporter.user_id,
                issue_title=old_issue.issue_type.title(), issue_description=old_issue.description,
                reported_at=old_issue.reported_at))

    for old_record in MaintenanceRecord.query.all():
        item = CommunityEquipment.query.filter_by(equipment_code=old_record.equipment.asset_tag).first()
        technician = ensure_community_user(old_record.performed_by)
        if not item or not technician:
            continue
        description = old_record.findings or 'Maintenance record imported from the previous register.'
        if not CommunityMaintenanceRecord.query.filter_by(equipment_id=item.equipment_id,
                technician_id=technician.user_id, work_description=description,
                maintenance_date=old_record.performed_at.date()).first():
            db.session.add(CommunityMaintenanceRecord(equipment_id=item.equipment_id,
                technician_id=technician.user_id, maintenance_type=old_record.activity_type,
                work_description=description, findings=old_record.findings,
                maintenance_date=old_record.performed_at.date(),
                completion_date=old_record.performed_at.date() if old_record.activity_type in {'repair','maintenance'} else None))
        if old_record.next_due_at and not CommunityMaintenanceSchedule.query.filter_by(
                equipment_id=item.equipment_id, schedule_date=old_record.next_due_at.date()).first():
            db.session.add(CommunityMaintenanceSchedule(equipment_id=item.equipment_id,
                assigned_to=technician.user_id, maintenance_type=old_record.activity_type,
                schedule_date=old_record.next_due_at.date(), description='Imported preventive maintenance due date.'))
    for (condition_name,) in db.session.query(CommunityEquipment.condition_status).distinct().all():
        condition_name = str(condition_name or 'Good').strip() or 'Good'
        if not CommunityEquipmentCondition.query.filter_by(condition_name=condition_name).first():
            db.session.add(CommunityEquipmentCondition(condition_name=condition_name))
    db.session.commit()


def ensure_community_user(account):
    if account is None:
        return None
    role_name = account.role or 'student'
    role = CommunityRole.query.filter_by(role_name=role_name).first()
    if role is None:
        role = CommunityRole(role_name=role_name, description=role_name.replace('_', ' ').title())
        db.session.add(role)
        db.session.flush()
    email = account.username.strip().lower()
    if '@' not in email:
        email = f'{email}@pypondo.local'
    identity = CommunityUser.query.filter_by(email=email).first()
    full_name = (account.full_name or account.username).strip().split(None, 1)
    first_name = full_name[0] if full_name else account.username
    last_name = full_name[1] if len(full_name) > 1 else ''
    if identity is None:
        identity = CommunityUser(role_id=role.role_id, first_name=first_name, last_name=last_name,
            email=email, password_hash=account.password_hash,
            account_status='Active' if account.is_active_staff else 'Inactive')
        db.session.add(identity)
        db.session.flush()
    else:
        identity.role_id = role.role_id
        identity.first_name, identity.last_name = first_name, last_name
        identity.password_hash = account.password_hash
        identity.account_status = 'Active' if account.is_active_staff else 'Inactive'
    return identity


def get_qr_scan_requester():
    """Return the inactive community identity required by maintenance request FKs."""
    email = 'qr-scan-submissions@techpulse.local'
    identity = CommunityUser.query.filter_by(email=email).first()
    if identity:
        return identity
    role = CommunityRole.query.filter_by(role_name='student').first()
    if role is None:
        role = CommunityRole(role_name='student', description='Student')
        db.session.add(role)
        db.session.flush()
    identity = CommunityUser(role_id=role.role_id, first_name='QR Scan',
        last_name='Student submissions', email=email,
        password_hash=generate_password_hash(secrets.token_urlsafe(48)),
        account_status='Inactive')
    db.session.add(identity)
    db.session.flush()
    return identity


def profile_recent_reports(user):
    """Return recent issue reports and a dashboard link for the profile page."""
    identity = ensure_community_user(user)
    if identity is None:
        return [], None
    if user.can_manage_equipment:
        reports = CommunityIssue.query.order_by(CommunityIssue.reported_at.desc()).limit(8).all()
        reports_url = url_for('equipment_dashboard', view='reports')
    elif user.can_borrow_equipment:
        reports = (
            CommunityIssue.query.filter_by(reported_by=identity.user_id)
            .order_by(CommunityIssue.reported_at.desc())
            .limit(8)
            .all()
        )
        reports_url = url_for('borrower_dashboard', view='reports')
    else:
        reports = []
        reports_url = None
    return reports, reports_url


app.register_blueprint(create_profile_blueprint(db, User, get_recent_reports=profile_recent_reports))


def community_audit(action, table_name, record_id=None, old_value=None, new_value=None, actor=None):
    identity = ensure_community_user(actor or current_user._get_current_object())
    db.session.add(CommunityAuditLog(user_id=identity.user_id if identity else None, action=action,
        table_name=table_name, record_id=record_id, old_value=old_value, new_value=new_value,
        ip_address=request.remote_addr if request else None))


def community_borrowing_summary(borrowing):
    """Name the borrower and the assets behind a borrowing, for audit entries.

    Audit rows only carry a record id otherwise, so the activity log cannot say
    who borrowed what without re-opening every borrowing.
    """
    if borrowing is None:
        return ''
    borrower = borrowing.borrower
    name = ' '.join(part for part in ((borrower.first_name, borrower.last_name) if borrower else ()) if part) \
        or (f'user #{borrowing.borrower_id}' if borrowing.borrower_id else 'unknown borrower')
    codes = ', '.join(line.equipment.equipment_code for line in borrowing.items if line.equipment) or 'no items'
    return f'{name} - {codes} (borrowing #{borrowing.borrowing_id})'


def community_notify(user_id, title, message, notification_type='equipment', reference_type=None, reference_id=None):
    db.session.add(CommunityNotification(user_id=user_id, notification_type=notification_type,
        title=title, message=message, reference_type=reference_type, reference_id=reference_id))


def change_community_equipment_status(item, status_name, actor, remarks=None):
    status = CommunityEquipmentStatus.query.filter_by(status_name=status_name).first()
    identity = ensure_community_user(actor)
    if status and identity:
        db.session.add(CommunityEquipmentStatusHistory(equipment_id=item.equipment_id,
            status_id=status.status_id, changed_by=identity.user_id, remarks=remarks))


def community_display_name(identity):
    if identity is None:
        return None
    return ' '.join(filter(None, [identity.first_name, identity.last_name])) or None


def register_instructor_equipment(account, values):
    """List an instructor-owned item in the borrowing catalog and mint its QR label.

    Shared by the web dashboard and the mobile API. Returns (item, None) on success or
    (None, message) when the listing was rejected.
    """
    identity = ensure_community_user(account)
    if identity is None:
        return None, 'Your community profile is missing. Contact an administrator.'
    local_code = re.sub(r'[^A-Z0-9-]+', '-', str(values.get('equipment_code') or '').strip().upper()).strip('-')
    name = str(values.get('equipment_name') or '').strip()
    if not local_code or not name:
        return None, 'An item code and name are required.'
    code = f'INS-{identity.user_id}-{local_code}'
    if CommunityEquipment.query.filter_by(equipment_code=code).first():
        return None, 'You already have an item with that code. Choose another item code.'
    serial_number = str(values.get('serial_number') or '').strip() or None
    if serial_number and CommunityEquipment.query.filter_by(serial_number=serial_number).first():
        return None, 'That serial number is already registered.'
    category_name = str(values.get('category') or '').strip() or 'Instructor Equipment'
    laboratory_name = str(values.get('laboratory') or '').strip() or f'Instructor {identity.user_id} Equipment'
    category = CommunityEquipmentCategory.query.filter_by(category_name=category_name).first()
    if category is None:
        category = CommunityEquipmentCategory(category_name=category_name)
        db.session.add(category)
        db.session.flush()
    laboratory = CommunityLaboratory.query.filter_by(laboratory_name=laboratory_name).first()
    if laboratory is None:
        laboratory = CommunityLaboratory(laboratory_name=laboratory_name)
        db.session.add(laboratory)
        db.session.flush()
    item = CommunityEquipment(
        laboratory_id=laboratory.laboratory_id, category_id=category.category_id,
        equipment_code=code, equipment_name=name,
        brand=str(values.get('brand') or '').strip() or None,
        model=str(values.get('model') or '').strip() or None,
        serial_number=serial_number,
        description=str(values.get('description') or '').strip() or None,
        owner_user_id=identity.user_id)
    db.session.add(item)
    db.session.flush()
    change_community_equipment_status(item, 'Available', account, 'Instructor registered lending item')
    db.session.add(CommunityEquipmentQRCode(equipment_id=item.equipment_id, qr_value=equipment_qr_value(item)))
    community_audit('Registered instructor lending item', 'equipment', item.equipment_id, new_value=code,
        actor=account)
    db.session.commit()
    return item, None


def review_borrowing_request(borrowing, decision, account, reason=None):
    """Approve or decline a pending borrowing request. Returns (outcome, message).

    Outcomes are 'approved', 'declined', 'invalid', 'forbidden' and 'unavailable' so the
    web route can pick a redirect while the mobile API returns JSON for the same rules.
    """
    if not borrowing or borrowing.borrowing_status != 'Pending' or decision not in {'approve', 'decline'}:
        return 'invalid', 'This request is no longer pending.'
    identity = ensure_community_user(account)
    # Borrowing approval is a staff responsibility for every catalog item,
    # including equipment listed by an instructor. The instructor owner may
    # monitor requests for their item but cannot approve their own loan.
    can_review = bool(account.is_admin or account.is_management)
    if not can_review:
        return 'forbidden', 'Only the administrator, Asset Head, IT technician, or laboratory custodian can approve or decline this request.'
    if decision == 'decline':
        reason = str(reason or '').strip()
        if not reason or len(reason) > 1000:
            return 'invalid', 'Enter a rejection reason (up to 1,000 characters).'
        borrowing.borrowing_status = 'Declined'
        borrowing.approved_by = identity.user_id
        borrowing.review_reason = reason
        community_notify(borrowing.borrower_id, 'Borrow request declined',
            f'Borrowing #{borrowing.borrowing_id} was declined.', reference_type='borrowings',
            reference_id=borrowing.borrowing_id)
        community_audit('Declined equipment borrowing', 'borrowings', borrowing.borrowing_id,
            actor=account, new_value=community_borrowing_summary(borrowing))
        db.session.commit()
        return 'declined', 'Borrowing request declined.'
    # Take a SQLite write lock while checking the latest status history. This
    # makes competing approvals serialize, so two custodians cannot loan the
    # same item by approving simultaneously.
    for line in borrowing.items:
        claimed = db.session.execute(text('''
            UPDATE equipment SET condition_status = condition_status
             WHERE equipment_id = :equipment_id
               AND (SELECT s.status_name
                      FROM equipment_status_history h
                      JOIN equipment_statuses s ON s.status_id = h.status_id
                     WHERE h.equipment_id = :equipment_id
                     ORDER BY h.changed_at DESC, h.status_history_id DESC
                     LIMIT 1) = 'Available'
        '''), {'equipment_id': line.equipment_id}, bind_arguments={'mapper': CommunityEquipment})
        if claimed.rowcount != 1:
            db.session.rollback()
            return 'unavailable', 'One or more items are no longer available.'
    borrowing.borrowing_status = 'Borrowed'
    borrowing.approved_by = identity.user_id
    for line in borrowing.items:
        change_community_equipment_status(line.equipment, 'Borrowed', account,
            f'Borrowing #{borrowing.borrowing_id} approved')
    approved_equipment_ids = [line.equipment_id for line in borrowing.items]
    competing_requests = CommunityBorrowing.query.filter(
        CommunityBorrowing.borrowing_id != borrowing.borrowing_id,
        CommunityBorrowing.borrowing_status == 'Pending',
        CommunityBorrowing.items.any(
            CommunityBorrowingItem.equipment_id.in_(approved_equipment_ids)),
    ).all()
    for competing in competing_requests:
        competing.borrowing_status = 'Declined'
        competing.approved_by = identity.user_id
        competing.review_reason = 'This equipment was approved for another pending request.'
        community_notify(competing.borrower_id, 'Borrow request closed',
            f'Borrowing #{competing.borrowing_id} was closed because the equipment was approved for another request.',
            reference_type='borrowings', reference_id=competing.borrowing_id)
        community_audit('Closed conflicting equipment borrowing', 'borrowings', competing.borrowing_id,
            actor=account, new_value=community_borrowing_summary(competing))
    community_notify(borrowing.borrower_id, 'Borrow request approved',
        f'Borrowing #{borrowing.borrowing_id} is approved.', reference_type='borrowings',
        reference_id=borrowing.borrowing_id)
    community_audit('Approved equipment borrowing', 'borrowings', borrowing.borrowing_id,
        actor=account, new_value=community_borrowing_summary(borrowing))
    db.session.commit()
    return 'approved', 'Borrowing request approved.'


def create_borrow_request(account, equipment_id, values):
    """Request an available catalog item. Returns (borrowing, None) or (None, message).

    Shared by the web borrow route and the mobile API so a phone cannot bypass the
    availability and purpose checks.
    """
    item = db.session.get(CommunityEquipment, equipment_id)
    raw_date = str(values.get('expected_return_date') or values.get('needed_until') or '').strip()
    try:
        expected = datetime.strptime(raw_date, '%Y-%m-%d')
    except ValueError:
        expected = None
    purpose = str(values.get('purpose') or '').strip()
    if (not item or not community_item_available(item) or not purpose):
        return None, 'Select an available item and provide a purpose.'
    if expected is None:
        return None, 'Choose a valid return date.'
    if expected.date() < datetime.now().date():
        return None, 'The return date cannot be a day before today.'
    identity = ensure_community_user(account)
    borrowing = CommunityBorrowing(borrower_id=identity.user_id, expected_return_date=expected,
        borrowing_status='Pending', purpose=purpose)
    db.session.add(borrowing)
    db.session.flush()
    db.session.add(CommunityBorrowingItem(borrowing_id=borrowing.borrowing_id, equipment_id=item.equipment_id))
    community_audit('Requested equipment borrowing', 'borrowings', borrowing.borrowing_id,
        new_value=item.equipment_code, actor=account)
    db.session.commit()
    return borrowing, None


def create_public_qr_borrow_request(qr_value, values, submission_key):
    """Create an account-free student borrowing request for a scanned QR item."""
    qr_value = str(qr_value or '').strip()
    full_name = str(values.get('full_name') or '').strip()
    program = str(values.get('program') or '').strip()
    year_level = str(values.get('year_level', values.get('year')) or '').strip()
    purpose = str(values.get('purpose') or '').strip()
    submission_key = str(submission_key or '').strip()
    if not qr_value or len(qr_value) > 255:
        return None, None, 'Scan a TechPulse equipment QR code first.', 400
    if not full_name or len(full_name) > 200:
        return None, None, 'Enter your full name (up to 200 characters).', 400
    if not program or len(program) > 160:
        return None, None, 'Enter your program (up to 160 characters).', 400
    if not year_level or len(year_level) > 40:
        return None, None, 'Enter your year level (up to 40 characters).', 400
    if not purpose or len(purpose) > 4000:
        return None, None, 'Enter a purpose (up to 4,000 characters).', 400
    if not submission_key or len(submission_key) > 64:
        return None, None, 'This form expired. Reload the scanned equipment page and try again.', 400

    qr = CommunityEquipmentQRCode.query.filter_by(qr_value=qr_value, is_active=True).first()
    if not qr or not qr.equipment:
        return None, None, 'This equipment QR code is unknown or has been deactivated.', 404
    if community_item_retired(qr.equipment):
        return None, None, 'This equipment is retired and cannot accept student requests.', 409
    existing_details = CommunityBorrowingStudentDetails.query.filter_by(
        submission_key=submission_key).first()
    if existing_details:
        existing = existing_details.borrowing
        if any(line.equipment_id == qr.equipment.equipment_id for line in existing.items):
            return existing, None, None, 200
        return None, None, 'This form token belongs to a different scanned item. Scan it again.', 400
    raw_date = str(values.get('expected_return_date') or '').strip()
    try:
        expected = datetime.strptime(raw_date, '%Y-%m-%d')
    except ValueError:
        expected = None
    if expected is None:
        return None, None, 'Choose a valid expected return date.', 400
    if expected.date() < datetime.now().date():
        return None, None, 'The return date cannot be a day before today.', 400
    if not community_item_available(qr.equipment):
        return None, None, 'This equipment is not available for borrowing.', 409

    requester = get_qr_scan_requester()
    borrowing = CommunityBorrowing(
        borrower_id=requester.user_id,
        expected_return_date=expected,
        borrowing_status='Pending',
        purpose=purpose,
    )
    db.session.add(borrowing)
    db.session.flush()
    db.session.add(CommunityBorrowingStudentDetails(
        borrowing_id=borrowing.borrowing_id,
        full_name=full_name,
        program=program,
        year_level=year_level,
        submission_key=submission_key,
    ))
    db.session.add(CommunityBorrowingItem(
        borrowing_id=borrowing.borrowing_id, equipment_id=qr.equipment.equipment_id))
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        existing_details = CommunityBorrowingStudentDetails.query.filter_by(
            submission_key=submission_key).first()
        if existing_details:
            return existing_details.borrowing, None, None, 200
        raise
    return borrowing, qr, None, 201


def initialize_database():
    """Initialize both the cafe database and the community ERD database."""
    db.create_all()
    if db.session.get(SystemState, 1) is None:
        db.session.add(SystemState(id=1, lockdown=False))
        db.session.commit()
    community_engine = db.engines['community']
    with community_engine.begin() as connection:
        equipment_columns = {row[1] for row in connection.exec_driver_sql('PRAGMA table_info(equipment)').fetchall()}
        if 'owner_user_id' not in equipment_columns:
            connection.exec_driver_sql('ALTER TABLE equipment ADD COLUMN owner_user_id INTEGER REFERENCES users(user_id)')
        if 'condition_status' not in equipment_columns:
            connection.exec_driver_sql("ALTER TABLE equipment ADD COLUMN condition_status VARCHAR(80) NOT NULL DEFAULT 'Good'")
        connection.exec_driver_sql('CREATE INDEX IF NOT EXISTS ix_equipment_owner_user_id ON equipment (owner_user_id)')
        request_columns = {row[1] for row in connection.exec_driver_sql('PRAGMA table_info(maintenance_requests)').fetchall()}
        request_additions = (
            ('student_name', 'VARCHAR(200)'),
            ('student_program', 'VARCHAR(160)'),
            ('student_year', 'VARCHAR(40)'),
            ('student_problem', 'TEXT'),
            ('submission_key', 'VARCHAR(64)'),
            ('is_new', 'BOOLEAN NOT NULL DEFAULT 0'),
        )
        for column, definition in request_additions:
            if column not in request_columns:
                connection.exec_driver_sql(f'ALTER TABLE maintenance_requests ADD COLUMN {column} {definition}')
        connection.exec_driver_sql('CREATE UNIQUE INDEX IF NOT EXISTS uq_maintenance_submission_key ON maintenance_requests (submission_key)')
        connection.exec_driver_sql('CREATE INDEX IF NOT EXISTS ix_maintenance_is_new ON maintenance_requests (is_new)')
        borrowing_columns = {row[1] for row in connection.exec_driver_sql('PRAGMA table_info(borrowings)').fetchall()}
        borrowing_additions = (
            # ``student_*`` and ``submission_key`` moved to the dedicated
            # borrowing_student_details table. Keep only this legacy review
            # column for installations that predate the normalized schema.
            ('review_reason', 'TEXT'),
        )
        for column, definition in borrowing_additions:
            if column not in borrowing_columns:
                connection.exec_driver_sql(f'ALTER TABLE borrowings ADD COLUMN {column} {definition}')
        legacy_student_columns = {
            'student_name', 'student_program', 'student_year', 'submission_key'
        }
        if legacy_student_columns.issubset(borrowing_columns):
            connection.exec_driver_sql('''
                INSERT OR IGNORE INTO borrowing_student_details
                    (borrowing_id, full_name, program, year_level, submission_key)
                SELECT borrowing_id, student_name, student_program, student_year, submission_key
                  FROM borrowings
                 WHERE student_name IS NOT NULL
                   AND student_program IS NOT NULL
                   AND student_year IS NOT NULL
            ''')
    ensure_pc_lan_ip_column()
    ensure_equipment_transaction_columns()
    ensure_user_role_columns()
    remove_legacy_payment_schema()
    remove_legacy_booking_schema()
    merge_staff_roles_into_technician()
    ensure_core_seed_data()
    ensure_auth_database()
    ensure_community_reference_data()
    app._schema_ready = True


def normalize_agent_port(value):
    try:
        port = int(str(value).strip())
    except Exception:
        return None
    if port < 1 or port > 65535:
        return None
    return port


def normalize_ipv4(value):
    try:
        ip = ipaddress.ip_address(value.strip())
    except Exception:
        return None
    if ip.version != 4:
        return None
    if ip.is_loopback or ip.is_multicast or ip.is_unspecified:
        return None
    return str(ip)


def normalize_ipv6(value):
    raw = value.strip()
    if raw.startswith("[") and raw.endswith("]"):
        raw = raw[1:-1]
    raw = raw.split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(raw)
    except Exception:
        return None
    if ip.version != 6:
        return None
    if ip.is_loopback or ip.is_multicast or ip.is_unspecified:
        return None
    return str(ip)


def build_unique_agent_pc_name(raw_name):
    base = re.sub(r"[^A-Za-z0-9_-]", "", str(raw_name or "").strip()) or "PC-AUTO"
    base = base[:20] or "PC-AUTO"

    if not PC.query.filter_by(name=base).first():
        return base

    # Reserve room for a short numeric suffix within the 20-char name limit.
    stem = base[:16] or "PC-AUTO"
    for idx in range(1, 1000):
        candidate = f"{stem}-{idx}"
        if not PC.query.filter_by(name=candidate).first():
            return candidate

    return f"PC-{uuid.uuid4().hex[:8]}"[:20]


def normalize_lan_ip(value):
    if value is None:
        return None
    text_value = str(value).strip()
    if not text_value:
        return None
    return normalize_ipv4(text_value) or normalize_ipv6(text_value)


def extract_ips_from_text(text):
    found = []
    for token in re.split(r"[\s,]+", text):
        candidate = token.strip("[](){}<>;")
        if not candidate:
            continue
        ip = normalize_lan_ip(candidate)
        if ip and ip not in found:
            found.append(ip)
    return found


def run_cached_network_command(cache_key, command_args, ttl_seconds):
    now = time.time()
    with NETWORK_CMD_CACHE_LOCK:
        cached = NETWORK_CMD_CACHE.get(cache_key)
        if cached and (now - cached["timestamp"] < ttl_seconds):
            return cached["output"]

    try:
        output = subprocess.check_output(
            command_args,
            text=True,
            encoding="utf-8",
            errors="ignore",
            **hidden_subprocess_kwargs()
        )
    except Exception:
        output = ""

    with NETWORK_CMD_CACHE_LOCK:
        NETWORK_CMD_CACHE[cache_key] = {"timestamp": now, "output": output}
    return output


def get_local_ipv4_addresses():
    output = run_cached_network_command("ipconfig", ["ipconfig"], ttl_seconds=8)
    if not output:
        return []

    ips = []
    for value in re.findall(r"(?im)^\s*[^:\r\n]*IPv4[^:\r\n]*:\s*([0-9.]+)\s*$", output):
        ip = normalize_ipv4(value)
        if not ip:
            continue
        if ip.startswith("169.254."):
            continue
        if ip not in ips:
            ips.append(ip)
    return ips


def get_local_ipv6_addresses():
    output = run_cached_network_command("ipconfig", ["ipconfig"], ttl_seconds=8)
    if not output:
        return []

    ips = []
    for value in re.findall(r"(?im)^\s*[^:\r\n]*IPv6[^:\r\n]*:\s*([0-9a-fA-F:%]+)\s*$", output):
        ip = normalize_ipv6(value)
        if not ip:
            continue
        if ip not in ips:
            ips.append(ip)
    return ips


def get_default_gateway_ips():
    output = run_cached_network_command("ipconfig", ["ipconfig"], ttl_seconds=8)
    if not output:
        return []

    lines = output.splitlines()
    gateways = []

    for i, line in enumerate(lines):
        if "Default Gateway" not in line:
            continue

        _, _, remainder = line.partition(":")
        for ip in extract_ips_from_text(remainder):
            if ip not in gateways:
                gateways.append(ip)

        if remainder.strip():
            continue

        j = i + 1
        while j < len(lines):
            next_line = lines[j]
            if not next_line.strip():
                break
            if ":" in next_line and "Default Gateway" not in next_line:
                break
            for ip in extract_ips_from_text(next_line):
                if ip not in gateways:
                    gateways.append(ip)
            j += 1

    return gateways


def parse_ipv4_interfaces():
    output = run_cached_network_command("ipconfig", ["ipconfig"], ttl_seconds=8)
    if not output:
        return []

    interfaces = []
    current = {}

    def flush_current():
        if current.get("ipv4") and current.get("subnet_mask"):
            interfaces.append({
                "name": current.get("name", "Unknown"),
                "ipv4": current["ipv4"],
                "subnet_mask": current["subnet_mask"],
                "default_gateway": current.get("default_gateway")
            })

    for raw_line in output.splitlines():
        line = raw_line.rstrip()

        if line and not raw_line.startswith(" "):
            flush_current()
            current = {"name": line.strip().rstrip(":")}
            continue

        if "IPv4 Address" in line:
            _, _, value = line.partition(":")
            ip = normalize_ipv4(value.strip())
            if ip:
                current["ipv4"] = ip
            continue

        if "Subnet Mask" in line:
            _, _, value = line.partition(":")
            mask = normalize_ipv4(value.strip())
            if mask:
                current["subnet_mask"] = mask
            continue

        if "Default Gateway" in line:
            _, _, value = line.partition(":")
            gateway = None
            for ip in extract_ips_from_text(value):
                if ":" in ip:
                    continue
                gateway = ip
                break
            if gateway:
                current["default_gateway"] = gateway
            continue

    flush_current()
    return interfaces


def build_primary_ipv4_network_summary():
    interfaces = parse_ipv4_interfaces()
    if not interfaces:
        return None

    primary = None
    for iface in interfaces:
        if iface.get("default_gateway"):
            primary = iface
            break
    if primary is None:
        primary = interfaces[0]

    try:
        network = ipaddress.IPv4Network(f"{primary['ipv4']}/{primary['subnet_mask']}", strict=False)
    except Exception:
        return None

    total_addresses = int(network.num_addresses)
    if network.prefixlen >= 31:
        total_usable = total_addresses
    else:
        total_usable = max(total_addresses - 2, 0)

    used = set()
    local_ip = normalize_ipv4(primary.get("ipv4", ""))
    gateway_ip = normalize_ipv4(primary.get("default_gateway", "") or "")

    if local_ip and ipaddress.IPv4Address(local_ip) in network:
        used.add(local_ip)
    if gateway_ip and ipaddress.IPv4Address(gateway_ip) in network:
        used.add(gateway_ip)

    for ip in discover_lan_ipv4_neighbors():
        try:
            if ipaddress.IPv4Address(ip) in network:
                used.add(ip)
        except Exception:
            continue

    used_count = len(used)
    available_count = max(total_usable - used_count, 0)

    return {
        "interface": primary.get("name"),
        "local_ipv4": local_ip,
        "subnet_mask": primary.get("subnet_mask"),
        "gateway_ipv4": gateway_ip,
        "network": str(network.network_address),
        "broadcast": str(network.broadcast_address),
        "cidr": str(network),
        "prefixlen": int(network.prefixlen),
        "total_usable_hosts": total_usable,
        "used_ipv4_count": used_count,
        "available_ipv4_count": available_count,
        "used_ipv4": sorted(used, key=lambda value: tuple(int(part) for part in value.split(".")))
    }


def ping_ipv4_host(ip, timeout_ms=200):
    try:
        # Use Popen to track the process for cleanup on exit
        proc = subprocess.Popen(
            ["ping", "-n", "1", "-w", str(timeout_ms), ip],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **hidden_subprocess_kwargs()
        )
        with PING_LOCK:
            ACTIVE_PING_PROCESSES.add(proc)
        try:
            return proc.wait() == 0
        finally:
            with PING_LOCK:
                ACTIVE_PING_PROCESSES.discard(proc)
    except Exception:
        return False


def reverse_dns_name(ip):
    ttl = int(os.getenv("LAN_DNS_CACHE_TTL_SECONDS", "300"))
    now = time.time()
    with HOSTNAME_CACHE_LOCK:
        cached = HOSTNAME_CACHE.get(ip)
        if cached and (now - cached["timestamp"] < ttl):
            return cached["hostname"]

    try:
        host, _, _ = socket.gethostbyaddr(ip)
        value = host
    except Exception:
        value = None

    with HOSTNAME_CACHE_LOCK:
        HOSTNAME_CACHE[ip] = {"timestamp": now, "hostname": value}
    return value


def netbios_name(ip, timeout_seconds=0.5):
    try:
        result = subprocess.run(
            ["nbtstat", "-A", ip],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="ignore",
            timeout=timeout_seconds,
            **hidden_subprocess_kwargs()
        )
    except Exception:
        return None

    if result.returncode != 0:
        return None

    match = re.search(r"(?im)^\s*([^\s<]+)\s+<00>\s+UNIQUE\s*$", result.stdout)
    if match:
        return match.group(1).strip()
    return None


def short_host_name(value):
    if not value:
        return None
    return str(value).split(".", 1)[0].strip() or None


def get_saved_room_network(value):
    try:
        network_id = int(value)
    except (TypeError, ValueError):
        abort(400, description='Select a saved gateway.')
    room_network = db.session.get(RoomNetwork, network_id)
    if room_network is None:
        abort(404, description='The selected gateway does not exist.')
    return room_network


def build_saved_ipv4_network_summary(room_network):
    network, gateway = validate_gateway_network(room_network.cidr, room_network.gateway_ip or '')
    for other in RoomNetwork.query.filter(RoomNetwork.id != room_network.id).all():
        try:
            other_network = ipaddress.IPv4Network(other.cidr, strict=False)
        except ValueError:
            continue
        if network.overlaps(other_network):
            raise ValueError('This saved subnet overlaps another room network; ask an administrator to correct the mappings.')
    interfaces = parse_ipv4_interfaces()
    local_ips = [iface['ipv4'] for iface in interfaces if normalize_ipv4(iface.get('ipv4', ''))]
    local_ip = next((ip for ip in local_ips if ipaddress.IPv4Address(ip) in network), None)
    return {
        'network_id': room_network.id,
        'room': room_network.room,
        'cidr': str(network),
        'gateway_ipv4': gateway,
        'local_ipv4': local_ip,
        'local_ipv4_addresses': local_ips,
        'subnet_mask': str(network.netmask),
    }


def is_network_client_ip(value, summary):
    ip = normalize_ipv4(value or '')
    if not ip:
        return False
    address = ipaddress.IPv4Address(ip)
    network = ipaddress.IPv4Network(summary['cidr'], strict=False)
    excluded = set(summary.get('local_ipv4_addresses', [])) | {summary.get('local_ipv4'), summary.get('gateway_ipv4')}
    return address in network and address not in {network.network_address, network.broadcast_address} and ip not in excluded


def gateway_scan_key(summary):
    return (summary.get('network_id'), summary['cidr'], summary.get('gateway_ipv4'),
        summary.get('local_ipv4'), tuple(sorted(summary.get('local_ipv4_addresses', []))))


def _quick_gateway_scan_result(summary):
    gateway_ip = summary.get("gateway_ipv4")
    local_ip = summary.get("local_ipv4")

    clients = []
    mapped_pc_by_ip = {pc.lan_ip: pc.name for pc in PC.query.filter(PC.lan_ip.isnot(None)).all()}
    for ip in discover_lan_ipv4_neighbors():
        if not is_network_client_ip(ip, summary):
            continue
        clients.append({
            "ip": ip,
            "hostname": "unknown",
            "source_pc_name": "unknown",
            "mapped_pc_name": mapped_pc_by_ip.get(ip),
            "room": summary.get('room') or room_for_ip(ip)
        })

    clients = sorted(clients, key=lambda row: tuple(int(part) for part in row["ip"].split(".")))
    return {
        "ok": True,
        "network": summary["cidr"],
        "gateway_ipv4": gateway_ip,
        "local_ipv4": local_ip,
        "client_count": len(clients),
        "clients": clients,
        "stale": True,
        "mode": "quick"
    }


def _full_gateway_scan(summary):
    network = ipaddress.IPv4Network(summary["cidr"], strict=False)
    max_hosts = int(os.getenv("LAN_SCAN_MAX_HOSTS", "254"))
    workers = int(os.getenv("LAN_SCAN_WORKERS", "48"))
    timeout_ms = int(os.getenv("LAN_SCAN_PING_TIMEOUT_MS", "150"))
    dns_workers = int(os.getenv("LAN_SCAN_DNS_WORKERS", "24"))
    enable_netbios = str(os.getenv("LAN_SCAN_ENABLE_NETBIOS", "0")).strip().lower() in {"1", "true", "yes"}
    nbt_timeout = float(os.getenv("LAN_SCAN_NBTSTAT_TIMEOUT_SECONDS", "0.5"))
    gateway_ip = summary.get("gateway_ipv4")
    local_ip = summary.get("local_ipv4")

    excluded = set(summary.get('local_ipv4_addresses', [])) | {local_ip, gateway_ip}
    excluded_count = sum(bool(ip and ipaddress.IPv4Address(ip) in network
        and ipaddress.IPv4Address(ip) not in {network.network_address, network.broadcast_address}) for ip in excluded)
    host_count = max(0, network.num_addresses - 2 - excluded_count)
    if host_count > max_hosts:
        result = {
            "ok": False,
            "error": f"network too large to scan safely ({host_count} hosts, max {max_hosts})",
            "network": summary["cidr"],
            "gateway_ipv4": gateway_ip,
            "clients": [],
            "stale": False,
            "mode": "full"
        }
        return result

    host_pool = [str(ip) for ip in network.hosts() if is_network_client_ip(str(ip), summary)]
    active_ips = {ip for ip in discover_lan_ipv4_neighbors() if is_network_client_ip(ip, summary)}
    with ThreadPoolExecutor(max_workers=max(1, workers)) as executor:
        futures = {executor.submit(ping_ipv4_host, ip, timeout_ms): ip for ip in host_pool}
        for future in as_completed(futures):
            ip = futures[future]
            try:
                if future.result():
                    active_ips.add(ip)
            except Exception:
                continue

    active_ips.discard(local_ip)
    active_ips.discard(gateway_ip)

    mapped_pc_by_ip = {pc.lan_ip: pc.name for pc in PC.query.filter(PC.lan_ip.isnot(None)).all()}
    ordered_ips = sorted(active_ips, key=lambda value: tuple(int(part) for part in value.split(".")))
    resolved = {}

    def resolve_one(ip):
        dns_name = reverse_dns_name(ip)
        nb_name = None
        if enable_netbios:
            try:
                nb_name = netbios_name(ip, timeout_seconds=nbt_timeout)
            except Exception:
                nb_name = None
        return ip, dns_name, nb_name

    with ThreadPoolExecutor(max_workers=max(1, dns_workers)) as executor:
        futures = {executor.submit(resolve_one, ip): ip for ip in ordered_ips}
        for future in as_completed(futures):
            ip = futures[future]
            try:
                resolved_ip, dns_name, nb_name = future.result()
                resolved[resolved_ip] = (dns_name, nb_name)
            except Exception:
                resolved[ip] = (None, None)

    clients = []
    for ip in ordered_ips:
        dns_name, nb_name = resolved.get(ip, (None, None))
        source_pc_name = nb_name or short_host_name(dns_name) or "unknown"
        clients.append({
            "ip": ip,
            "hostname": dns_name or "unknown",
            "source_pc_name": source_pc_name,
            "device_name": source_pc_name,
            "mapped_pc_name": mapped_pc_by_ip.get(ip),
            "room": summary.get('room') or room_for_ip(ip)
        })

    return {
        "ok": True,
        "network": summary["cidr"],
        "gateway_ipv4": gateway_ip,
        "local_ipv4": local_ip,
        "client_count": len(clients),
        "clients": clients,
        "stale": False,
        "mode": "full"
    }


def _store_gateway_scan_cache(summary, result):
    with LAN_SCAN_LOCK:
        LAN_SCAN_CACHE[gateway_scan_key(summary)] = {
            'timestamp': time.time(), 'result': result, 'scan_in_progress': False,
        }


def _run_gateway_scan_background(summary):
    try:
        with app.app_context():
            result = _full_gateway_scan(summary)
    except Exception:
        app.logger.exception('Gateway discovery failed for %s', summary['cidr'])
        result = {'ok': False, 'error': 'discovery failed; refresh to try again', 'clients': [], 'stale': False}
    _store_gateway_scan_cache(summary, result)


def _trigger_gateway_scan_background(summary):
    key = gateway_scan_key(summary)
    with LAN_SCAN_LOCK:
        entry = LAN_SCAN_CACHE.setdefault(key, {})
        if entry.get('scan_in_progress') or not LAN_SCAN_SLOTS.acquire(blocking=False):
            return
        entry['scan_in_progress'] = True

    def scan():
        try:
            _run_gateway_scan_background(summary)
        finally:
            LAN_SCAN_SLOTS.release()

    threading.Thread(target=scan, daemon=True).start()


def get_gateway_client_scan(force=False, non_blocking=False, summary=None):
    if summary is None:
        summary = build_primary_ipv4_network_summary()
    if not summary:
        return {"ok": False, "error": "no active IPv4 router network detected", "clients": []}

    key = gateway_scan_key(summary)
    ttl = int(os.getenv("LAN_SCAN_TTL_SECONDS", "45"))
    now = time.time()
    with LAN_SCAN_LOCK:
        entry = LAN_SCAN_CACHE.get(key, {})
        cached = entry.get('result')
        cached_age = now - float(entry.get('timestamp', 0))

    if not force and cached is not None and cached_age < ttl and not cached.get('stale'):
        return cached

    if non_blocking:
        if cached is None:
            quick_result = _quick_gateway_scan_result(summary)
            with LAN_SCAN_LOCK:
                entry = LAN_SCAN_CACHE.setdefault(key, {})
                if entry.get('result') is None:
                    entry.update(timestamp=time.time(), result=quick_result)
                cached = entry['result']
        _trigger_gateway_scan_background(summary)
        return dict(cached, stale=True)

    result = _full_gateway_scan(summary)
    _store_gateway_scan_cache(summary, result)
    return result


def get_local_lan_addresses():
    addresses = []
    for ip in get_local_ipv4_addresses() + get_local_ipv6_addresses():
        if ip not in addresses:
            addresses.append(ip)
    return addresses


def discover_lan_ipv4_neighbors():
    output = run_cached_network_command("arp_a", ["arp", "-a"], ttl_seconds=5)
    if not output:
        return []

    local_ips = set(get_local_ipv4_addresses())
    found = []
    for match in re.findall(r"(\d+\.\d+\.\d+\.\d+)", output):
        ip = normalize_ipv4(match)
        if not ip:
            continue
        if ip in local_ips or ip.endswith(".0") or ip.endswith(".255") or ip.startswith("169.254."):
            continue
        if ip not in found:
            found.append(ip)
    return found


def discover_lan_ipv6_neighbors():
    output = run_cached_network_command(
        "netsh_ipv6_neighbors",
        ["netsh", "interface", "ipv6", "show", "neighbors"],
        ttl_seconds=10
    )
    if not output:
        return []

    local_ips = set(get_local_ipv6_addresses())
    found = []
    for token in re.split(r"\s+", output):
        ip = normalize_ipv6(token)
        if not ip or ip in local_ips:
            continue
        if ip not in found:
            found.append(ip)
    return found


def discover_lan_addresses():
    local_ips = set(get_local_lan_addresses())
    found = []

    for ip in get_default_gateway_ips():
        if ip in local_ips:
            continue
        if ip not in found:
            found.append(ip)

    for ip in discover_lan_ipv4_neighbors() + discover_lan_ipv6_neighbors():
        if ip in local_ips:
            continue
        if ip not in found:
            found.append(ip)

    return found


def discover_lan_ips():
    return [ip for ip in discover_lan_addresses() if ":" not in ip]


def get_gateway_ipv4_set():
    gateways = set()
    for ip in get_default_gateway_ips():
        if ":" in ip:
            continue
        normalized = normalize_ipv4(ip)
        if normalized:
            gateways.add(normalized)
    return gateways


def get_assignable_pc_ipv4_addresses(online_only=False):
    local_ipv4 = set(get_local_ipv4_addresses())
    gateway_ipv4 = get_gateway_ipv4_set()
    assignable = []
    dns_only = str(os.getenv("LAN_ASSIGN_DNS_ONLY", "0")).strip().lower() in {"1", "true", "yes"}

    if online_only:
        scan = get_gateway_client_scan(force=True, non_blocking=False)
    else:
        scan = get_gateway_client_scan(non_blocking=True)

    candidate_ips = []
    if isinstance(scan, dict) and scan.get("ok"):
        for row in scan.get("clients", []):
            ip = row.get("ip")
            if not ip:
                continue
            if dns_only:
                name = str(row.get("source_pc_name", "")).strip().lower()
                if not name or name == "unknown":
                    continue
            if ip not in candidate_ips:
                candidate_ips.append(ip)

    if not online_only:
        for ip in discover_lan_ipv4_neighbors():
            if ip not in candidate_ips:
                candidate_ips.append(ip)

    for ip in candidate_ips:
        if not ip:
            continue
        if ip in local_ipv4:
            continue
        if ip in gateway_ipv4:
            continue
        if ip not in assignable:
            assignable.append(ip)

    return assignable


def clear_undetected_pc_ips(detected_ips):
    detected_set = set(detected_ips or [])
    gateway_ipv4 = get_gateway_ipv4_set()
    cleared = []
    pcs = PC.query.order_by(PC.id.asc()).all()

    for pc in pcs:
        if not pc.lan_ip:
            continue
        if pc.lan_ip in gateway_ipv4:
            cleared.append({"pc_id": pc.id, "pc_name": pc.name, "old_ip": pc.lan_ip, "reason": "gateway_ip"})
            pc.lan_ip = None
            continue
        if pc.lan_ip in detected_set:
            continue
        cleared.append({"pc_id": pc.id, "pc_name": pc.name, "old_ip": pc.lan_ip, "reason": "not_detected"})
        pc.lan_ip = None

    return cleared


def load_lan_targets():
    raw_targets = os.getenv("LAN_PC_TARGETS", "").strip()
    if not raw_targets:
        return {}

    try:
        parsed = json.loads(raw_targets)
    except json.JSONDecodeError:
        return {}

    if not isinstance(parsed, dict):
        return {}

    normalized = {}
    for pc_name, target in parsed.items():
        if not isinstance(pc_name, str) or not isinstance(target, str):
            continue
        value = target.strip()
        if not value:
            continue
        if not value.startswith("http://") and not value.startswith("https://"):
            value = f"http://{value}"
        normalized[pc_name] = value.rstrip("/")
    return normalized


def get_lan_agent_token():
    return str(LAN_AGENT_CONFIG.get('enrollment_key') or os.getenv('LAN_AGENT_ENROLLMENT_KEY', '')).strip()


def agent_request_allowed():
    if not request.is_secure:
        return False
    allowed_cidr = str(LAN_AGENT_CONFIG.get('allowed_subnet') or '').strip()
    try:
        return ipaddress.ip_address(request.remote_addr or '') in ipaddress.ip_network(allowed_cidr, strict=False)
    except ValueError:
        return False


def authenticated_lan_pc():
    token = request.headers.get('X-Agent-Token', '').strip()
    if not token or not agent_request_allowed():
        return None
    token_hash = hashlib.sha256(token.encode('utf-8')).hexdigest()
    return PC.query.filter_by(agent_token_hash=token_hash).first()


def resolve_pc_targets(pc_name):
    targets = load_lan_targets()
    target = targets.get(pc_name)
    if target:
        return [target]

    pc = PC.query.filter_by(name=pc_name).first()
    if not pc or not pc.lan_ip:
        return []

    ports = []
    if pc.lan_port:
        ports.append(pc.lan_port)

    default_port = normalize_agent_port(os.getenv("LAN_AGENT_DEFAULT_PORT", "5001"))
    if default_port:
        ports.append(default_port)

    for fallback in (5001, 5000):
        if fallback not in ports:
            ports.append(fallback)

    host = pc.lan_ip
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return [f"http://{host}:{port}" for port in ports]


def request_pc_diagnostics(ip, port=None):
    """Return the last hardware snapshot saved by that PC's authenticated agent."""
    host = str(ip or '').strip()
    if not normalize_ipv4(host):
        return {'ok': False, 'error': 'invalid PC IP address'}
    pc = PC.query.filter_by(lan_ip=host).first()
    if not pc:
        return {'ok': False, 'error': 'The device is not a registered agent PC.'}
    try:
        event_logs = json.loads(pc.error_logs or '[]')
    except (TypeError, ValueError):
        event_logs = []
    return {'ok': bool(pc.hardware_scanned_at), 'stored': True,
        'motherboard': pc.motherboard, 'ram_type': pc.ram_type,
        'ram_capacity': pc.ram_capacity, 'error_logs': event_logs,
        'error': 'No agent hardware snapshot has been received yet.' if not pc.hardware_scanned_at else None}


def remote_windows_control_fallback(pc_name, command):
    if command not in {"restart", "shutdown", "lock"}:
        return False, "No fallback path for this command"

    pc = PC.query.filter_by(name=pc_name).first()
    if not pc or not pc.lan_ip or ":" in pc.lan_ip:
        return False, "Fallback requires PC IPv4 address"

    unc_host = f"\\\\{pc.lan_ip}"
    if command == "lock":
        cmd_line = "wmic /node:" + pc.lan_ip + " process call create \"rundll32.exe user32.dll,LockWorkStation\""
    else:
        shutdown_flag = "/r" if command == "restart" else "/s"
        cmd_line = f"shutdown /m {unc_host} {shutdown_flag} /t 0 /f"

    try:
        control = subprocess.run(
            ["cmd", "/c", cmd_line],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="ignore",
            **hidden_subprocess_kwargs()
        )
    except Exception as exc:
        return False, f"Fallback failed: {exc}"

    output = (control.stdout or "").strip()
    error = (control.stderr or "").strip()
    details = " | ".join(part for part in [output, error] if part).strip()

    if command == "lock":
        if control.returncode == 0 and "ReturnValue = 0" in (output + "\n" + error):
            return True, f"Fallback lock sent via cmd using {pc.lan_ip}"
        return False, f"Fallback lock failed via cmd for {pc.lan_ip}: {details or 'access denied or RPC unavailable'}"

    if control.returncode == 0:
        return True, f"Fallback {command} sent via cmd using {pc.lan_ip}"
    return False, f"Fallback {command} failed via cmd for {pc.lan_ip}: {details or 'access denied or RPC unavailable'}"


def get_agent_status_note(pc_name):
    pc = PC.query.filter_by(name=pc_name).first()
    if not pc:
        return "agent status: unknown PC"
    if not pc.last_agent_seen_at:
        return "agent status: never seen"
    age_seconds = int(max((datetime.now() - pc.last_agent_seen_at).total_seconds(), 0))
    if age_seconds < 60:
        return f"agent status: last seen {age_seconds}s ago"
    return f"agent status: last seen {age_seconds // 60}m ago"


def get_agent_online_window_seconds():
    return 45


def is_pc_online(pc, now_dt=None, online_window_seconds=None):
    if not pc or not pc.last_agent_seen_at:
        return False
    if now_dt is None:
        now_dt = datetime.now()
    if online_window_seconds is None:
        online_window_seconds = get_agent_online_window_seconds()
    return (now_dt - pc.last_agent_seen_at).total_seconds() <= online_window_seconds


def ping_pc(ip_address):
    if not normalize_ipv4(ip_address or ''):
        return False
    try:
        result = subprocess.run(['ping', '-n', '1', '-w', '750', ip_address],
            capture_output=True, timeout=1.5, **hidden_subprocess_kwargs())
        return result.returncode == 0
    except Exception:
        return False


def get_pc_lan_status(pc, now_dt=None):
    if is_pc_online(pc, now_dt, 45):
        return 'Online'
    if pc.last_agent_seen_at:
        return 'Offline'
    return 'Reachable - agent not installed' if ping_pc(pc.lan_ip) else 'Not installed'


def get_pc_statuses(pcs, now_dt=None):
    now_dt = now_dt or datetime.now()
    statuses = {pc.id: ('Online' if is_pc_online(pc, now_dt, 45) else
                        ('Offline' if pc.last_agent_seen_at else 'Not installed')) for pc in pcs}
    ping_targets = [pc for pc in pcs if statuses[pc.id] == 'Not installed' and pc.lan_ip]
    if ping_targets:
        with ThreadPoolExecutor(max_workers=min(32, len(ping_targets))) as pool:
            results = list(pool.map(lambda pc: ping_pc(pc.lan_ip), ping_targets))
        for pc, reachable in zip(ping_targets, results):
            if reachable:
                statuses[pc.id] = 'Reachable - agent not installed'
    return statuses


def send_wake_packet(mac_address, target_ip=None):
    mac = re.sub(r'[^0-9A-Fa-f]', '', str(mac_address or ''))
    if not re.fullmatch(r'[0-9A-Fa-f]{12}', mac):
        return False
    packet = bytes.fromhex('FF' * 6 + mac * 16)
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as wake_socket:
            wake_socket.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            wake_socket.sendto(packet, ('255.255.255.255', 9))
        return True
    except OSError:
        return False


def mark_pc_agent_seen(pc, seen_at=None):
    if not pc:
        return
    if seen_at is None:
        seen_at = datetime.now()

    last_seen = pc.last_agent_seen_at
    online_window_seconds = get_agent_online_window_seconds()
    within_same_online_window = bool(
        last_seen and (seen_at - last_seen).total_seconds() <= online_window_seconds
    )
    if not pc.online_since_at:
        pc.online_since_at = last_seen if within_same_online_window else seen_at
    elif not within_same_online_window:
        pc.online_since_at = seen_at

    pc.last_agent_seen_at = seen_at


def format_duration_compact(total_seconds):
    total_seconds = int(max(total_seconds or 0, 0))
    days, remainder = divmod(total_seconds, 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes, seconds = divmod(remainder, 60)

    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m {seconds}s"
    return f"{seconds}s"


def get_pc_usage_state(pc, now_dt=None, online_window_seconds=None):
    if now_dt is None:
        now_dt = datetime.now()
    if online_window_seconds is None:
        online_window_seconds = get_agent_online_window_seconds()

    active_session = Session.query.filter_by(pc_id=pc.id, end_time=None).order_by(Session.start_time.desc()).first()
    online_now = is_pc_online(pc, now_dt, online_window_seconds)
    return {
        "active_session": active_session,
        "online_now": online_now,
        "in_use": bool(pc.is_occupied or active_session or online_now)
    }


def enqueue_lan_command(pc_name, command, payload=None, note=None):
    payload_data = payload if isinstance(payload, dict) else {}
    existing = LanCommand.query.filter(
        LanCommand.pc_name == pc_name,
        LanCommand.command == command,
        LanCommand.status.in_(["queued", "sent"])
    ).order_by(LanCommand.created_at.asc()).first()
    if existing is not None:
        return existing, False

    queued = LanCommand(
        pc_name=pc_name,
        command=command,
        payload_json=json.dumps(payload_data),
        status="queued"
    )
    db.session.add(queued)
    db.session.flush()
    db.session.add(AdminLog(
        admin_name="system",
        action=f"Queued LAN command #{queued.id} for {pc_name}: {command}" + (f" ({note})" if note else "")
    ))
    db.session.commit()
    return queued, True


def pick_next_lan_command_for_names(candidate_names):
    if not candidate_names:
        return None

    now = datetime.now()
    retry_after_seconds = int(os.getenv("LAN_COMMAND_RETRY_AFTER_SECONDS", "20"))

    cmd = LanCommand.query.filter(
        LanCommand.pc_name.in_(candidate_names),
        LanCommand.status == "queued"
    ).order_by(LanCommand.created_at.asc()).first()

    if cmd is None:
        sent_cmd = LanCommand.query.filter(
            LanCommand.pc_name.in_(candidate_names),
            LanCommand.status == "sent"
        ).order_by(LanCommand.sent_at.asc()).first()
        if sent_cmd and sent_cmd.sent_at:
            if (now - sent_cmd.sent_at).total_seconds() >= retry_after_seconds:
                cmd = sent_cmd

    if cmd is None:
        return None

    cmd.status = "sent"
    cmd.sent_at = now
    cmd.attempts = int(cmd.attempts or 0) + 1
    db.session.commit()
    return cmd


def send_lan_command(pc_name, command, payload=None):
    queued, created = enqueue_lan_command(pc_name, command, payload, note='agent pull')
    return True, (f'Queued command #{queued.id} for the LAN agent' if created
                  else f'Existing pending command #{queued.id} retained')


def get_client_ip_from_request():
    forwarded_for = request.headers.get("X-Forwarded-For", "").strip()
    if forwarded_for:
        first_ip = forwarded_for.split(",")[0].strip()
        ip = normalize_lan_ip(first_ip)
        if ip:
            return ip

    real_ip = request.headers.get("X-Real-IP", "").strip()
    if real_ip:
        ip = normalize_lan_ip(real_ip)
        if ip:
            return ip

    remote_addr = (request.remote_addr or "").strip()
    return normalize_lan_ip(remote_addr)


def get_request_server_port(default_port=5000):
    host = (request.host or "").strip()
    if host:
        if host.startswith("[") and "]:" in host:
            _, _, port_text = host.rpartition("]:")
            try:
                return int(port_text)
            except Exception:
                pass
        elif host.count(":") == 1:
            _, _, port_text = host.rpartition(":")
            try:
                return int(port_text)
            except Exception:
                pass

    try:
        return int(os.getenv("APP_PORT", str(default_port)))
    except Exception:
        return default_port


def split_host_and_port(value):
    host_value = str(value or "").strip()
    if not host_value:
        return "", None

    if host_value.startswith("["):
        end_idx = host_value.find("]")
        if end_idx != -1:
            host = host_value[1:end_idx].strip()
            remainder = host_value[end_idx + 1:]
            if remainder.startswith(":"):
                try:
                    return host, int(remainder[1:])
                except Exception:
                    return host, None
            return host, None

    if host_value.count(":") == 1:
        host, _, port_text = host_value.rpartition(":")
        if host and port_text.isdigit():
            try:
                return host.strip(), int(port_text)
            except Exception:
                return host.strip(), None

    return host_value, None


def format_host_for_url(host):
    value = str(host or "").strip()
    if ":" in value and not value.startswith("["):
        return f"[{value}]"
    return value


def get_primary_local_ipv4():
    interfaces = parse_ipv4_interfaces()
    for interface in interfaces:
        ip = normalize_ipv4(interface.get("ipv4", ""))
        if ip and interface.get("default_gateway"):
            return ip

    local_ipv4 = get_local_ipv4_addresses()
    return local_ipv4[0] if local_ipv4 else None


QR_QUIET_ZONE_MODULES = 4
QR_FOREGROUND = '#000000'
QR_BACKGROUND = '#ffffff'


def build_qr_code(value, *, box_size=10, error_correction=None,
                  border=QR_QUIET_ZONE_MODULES):
    """Build every TechPulse QR matrix with the required four-module margin."""
    import qrcode

    qr = qrcode.QRCode(
        box_size=box_size,
        border=max(QR_QUIET_ZONE_MODULES, int(border)),
        error_correction=error_correction,
    )
    qr.add_data(value)
    qr.make(fit=True)
    return qr


def local_qr_data_url(value, *, box_size=8, border=QR_QUIET_ZONE_MODULES):
    """Render a QR code locally as a data URI.

    Never delegate this to an outside service: the payloads here embed the
    server's LAN host, port, and public tunnel address.
    """
    try:
        import qrcode
        from qrcode.constants import ERROR_CORRECT_M
    except ImportError:
        return ''
    # Keep the legacy optional border argument, but never allow less than the
    # four modules needed for reliable scanning.
    qr = build_qr_code(value, box_size=box_size, error_correction=ERROR_CORRECT_M,
                       border=border)
    buffer = io.BytesIO()
    qr.make_image(fill_color=QR_FOREGROUND, back_color=QR_BACKGROUND).save(buffer, format='PNG')
    return 'data:image/png;base64,' + base64.b64encode(buffer.getvalue()).decode('ascii')


def build_target_descriptor(base_url, *, host=None, port=None, display_address=None):
    normalized_base_url = str(base_url or "").strip().rstrip("/")
    if not normalized_base_url:
        return None

    try:
        parsed = http_parse.urlsplit(normalized_base_url)
    except Exception:
        return None

    normalized_host = str(host or parsed.hostname or "").strip()
    if not normalized_host:
        return None

    pairing_url = f"{normalized_base_url}/api/mobile/pairing"
    visible_address = str(display_address or "").strip()
    if not visible_address:
        if parsed.port:
            visible_address = f"{format_host_for_url(normalized_host)}:{parsed.port}"
        else:
            visible_address = normalized_base_url

    return {
        "ip": normalized_host,
        "address": visible_address,
        "base_url": normalized_base_url,
        "pairing_url": pairing_url,
        "qr_image_url": local_qr_data_url(pairing_url),
    }


def get_public_server_targets(port=None):
    if port is None:
        port = get_request_server_port()

    targets = []
    seen = set()

    def add_target(host_value, override_port=None):
        normalized_host = str(host_value or "").strip()
        if not normalized_host:
            return
        target_port = int(override_port or port)
        key = (normalized_host.lower(), target_port)
        if key in seen:
            return
        formatted_host = format_host_for_url(normalized_host)
        base_url = f"http://{formatted_host}:{target_port}"
        target = build_target_descriptor(
            base_url,
            host=normalized_host,
            port=target_port,
            display_address=f"{formatted_host}:{target_port}",
        )
        if target:
            targets.append(target)
            seen.add(key)

    configured_base_url = str(os.getenv("PYPONDO_PUBLIC_BASE_URL", "")).strip()
    if configured_base_url:
        try:
            parsed = http_parse.urlsplit(configured_base_url)
            configured_host = (parsed.hostname or "").strip()
            configured_port = parsed.port
            key = (configured_host.lower(), int(configured_port or 0))
            if configured_host and key not in seen:
                target = build_target_descriptor(
                    configured_base_url,
                    host=configured_host,
                    port=configured_port,
                    display_address=configured_base_url.rstrip("/"),
                )
                if target:
                    targets.append(target)
                    seen.add(key)
        except Exception:
            pass

    forwarded_host = request.headers.get("X-Forwarded-Host", "").strip()
    if forwarded_host:
        first_host = forwarded_host.split(",")[0].strip()
        host_only, forwarded_port = split_host_and_port(first_host)
        add_target(host_only, forwarded_port or port)

    request_host = (request.host or "").strip()
    if request_host:
        host_only, request_port = split_host_and_port(request_host)
        add_target(host_only, request_port or port)

    return targets


def get_mobile_pairing_targets(port=None):
    if port is None:
        port = get_request_server_port()

    targets = []
    seen = set()

    def add_target(host_value, override_port=None):
        normalized_host = str(host_value or "").strip()
        if not normalized_host:
            return
        target_port = int(override_port or port)
        key = (normalized_host.lower(), target_port)
        if key in seen:
            return
        formatted_host = format_host_for_url(normalized_host)
        base_url = f"http://{formatted_host}:{target_port}"
        target = build_target_descriptor(
            base_url,
            host=normalized_host,
            port=target_port,
            display_address=f"{formatted_host}:{target_port}",
        )
        if target:
            targets.append(target)
            seen.add(key)

    for target in get_public_server_targets(port):
        target_port = 0
        try:
            parsed = http_parse.urlsplit(target.get("base_url", ""))
            target_port = int(parsed.port or 0)
        except Exception:
            target_port = 0
        key = (str(target.get("ip", "")).strip().lower(), target_port)
        if key not in seen:
            targets.append(target)
            seen.add(key)

    ordered_ips = []
    primary_ipv4 = get_primary_local_ipv4()
    if primary_ipv4:
        ordered_ips.append(primary_ipv4)

    for ip in get_local_lan_addresses():
        normalized = normalize_lan_ip(ip)
        if normalized and normalized not in ordered_ips:
            ordered_ips.append(normalized)

    fallback_ip = get_client_ip_from_request()
    if fallback_ip and fallback_ip not in ordered_ips:
        ordered_ips.append(fallback_ip)

    for ip in ordered_ips:
        add_target(ip, port)

    return targets


def build_public_server_payload():
    server_port = get_request_server_port()
    pairing_targets = get_mobile_pairing_targets(server_port)
    primary_target = pairing_targets[0] if pairing_targets else None

    # If the primary target is loopback or an unspecified bind address, prefer
    # the machine's LAN IPv4 so mobile devices can reach the server.
    try:
        if primary_target and str(primary_target.get("ip", "") or "").strip().lower() in {
            "127.0.0.1", "localhost", "0.0.0.0", "::", "::1"
        }:
            local_ipv4 = get_primary_local_ipv4()
            if local_ipv4 and local_ipv4 not in ("127.0.0.1", "localhost"):
                host = format_host_for_url(local_ipv4)
                base = f"http://{host}:{server_port}"
                primary_target = {
                    "ip": local_ipv4,
                    "address": f"{host}:{server_port}",
                    "base_url": base,
                    "pairing_url": f"{base}/api/mobile/pairing",
                }
                pairing_targets[0] = primary_target
    except Exception:
        # Keep existing primary_target on any error
        pass

    if primary_target is None:
        fallback_ip = get_client_ip_from_request() or "127.0.0.1"
        fallback_host = format_host_for_url(fallback_ip)
        fallback_base_url = f"http://{fallback_host}:{server_port}"
        primary_target = {
            "ip": fallback_ip,
            "address": f"{fallback_host}:{server_port}",
            "base_url": fallback_base_url,
            "pairing_url": f"{fallback_base_url}/api/mobile/pairing",
        }
        pairing_targets = [primary_target]

    return {
        "ok": True,
        "app_version": APP_VERSION,
        "server_hostname": socket.gethostname(),
        "server_ip": primary_target["ip"],
        "server_port": server_port,
        "server_address": primary_target["address"],
        "server_base_url": primary_target["base_url"],
        "server_ips": [target["ip"] for target in pairing_targets],
        "server_addresses": [target["address"] for target in pairing_targets],
        "server_urls": [target["base_url"] for target in pairing_targets],
        "pairing_url": primary_target["pairing_url"],
    }


def finalize_session(session):
    if not session or session.end_time is not None:
        return
    session.end_time = datetime.now()
    pc = db.session.get(PC, session.pc_id) if session.pc_id is not None else None
    if pc:
        pc.is_occupied = False


def get_latest_bundle_path(prefix):
    cache_dir = os.path.join(basedir, "package_cache")
    if not os.path.isdir(cache_dir):
        return None

    candidates = []
    for file_name in os.listdir(cache_dir):
        if not file_name.startswith(prefix) or not file_name.endswith(".zip"):
            continue
        full_path = os.path.join(cache_dir, file_name)
        try:
            mtime = os.path.getmtime(full_path)
        except OSError:
            continue
        candidates.append((mtime, full_path))

    if not candidates:
        return None
    return max(candidates, key=lambda row: row[0])[1]


def get_desktop_download_artifact():
    dist_exe = os.path.join(basedir, "dist", "Techpuls.exe")
    if os.path.exists(dist_exe):
        return dist_exe, "Techpuls.exe"

    dist_zip = os.path.join(basedir, "dist", "Techpuls-windows.zip")
    if os.path.exists(dist_zip):
        return dist_zip, "Techpuls-windows.zip"

    all_in_one_zip = get_latest_bundle_path("all_in_one_bundle-")
    if all_in_one_zip:
        return all_in_one_zip, "techpuls-app-bundle.zip"

    return None


def get_android_build_kit_files():
    files = []
    candidates = [
        ("main.py", "main.py"),
        ("buildozer.spec", "buildozer.spec"),
        ("buildozer_shim.py", "buildozer_shim.py"),
        ("build_android.bat", "build_android.bat"),
        ("build_android_safe.bat", "build_android_safe.bat"),
        ("build_android.ps1", "build_android.ps1"),
        ("build_android_wsl.sh", "build_android_wsl.sh"),
        ("MOBILE_README.md", "MOBILE_README.md"),
        (os.path.join("assets", "pypondo-icon-256.png"), os.path.join("assets", "pypondo-icon-256.png")),
        (os.path.join("assets", "pypondo.ico"), os.path.join("assets", "pypondo.ico")),
    ]

    for relative_path, archive_name in candidates:
        full_path = os.path.join(basedir, relative_path)
        if os.path.exists(full_path):
            files.append((full_path, archive_name.replace("\\", "/")))
    return files


def build_android_build_kit_notes():
    return "\n".join([
        "Techpuls Android Build Kit",
        "=========================",
        "",
        "This bundle contains the mobile Kivy app source and Android build scripts.",
        "",
        "Quick build path from Windows PowerShell:",
        "1. Install WSL Ubuntu and reboot if needed: wsl --install -d Ubuntu",
        "2. From Windows in this folder, run: build_android_safe.bat",
        "3. Or run: powershell -ExecutionPolicy Bypass -File .\\build_android.ps1",
        "4. Do not run build_android_wsl.sh directly from PowerShell.",
        "",
        "Quick build path from Linux/WSL shell:",
        "1. Open Ubuntu or another Linux shell in this folder.",
        "2. Run: chmod +x build_android_wsl.sh && ./build_android_wsl.sh",
        "",
        "The generated APK will be placed in bin/ and can then be copied back",
        "into the main Techpuls project under PythonProject/bin/ so the admin",
        "dashboard can serve it directly as DOWNLOAD APK.",
        "",
        f"Expected APK filename pattern: pypondo_mobile-{APP_VERSION}-debug.apk",
    ])


def add_android_build_kit_to_archive(archive, root_prefix="Techpuls-Android-build-kit"):
    normalized_root = str(root_prefix or "").strip("/\\")
    for full_path, archive_name in get_android_build_kit_files():
        target_name = archive_name if not normalized_root else f"{normalized_root}/{archive_name}"
        archive.write(full_path, arcname=target_name)

    notes_name = "README_FIRST.txt" if not normalized_root else f"{normalized_root}/README_FIRST.txt"
    archive.writestr(notes_name, build_android_build_kit_notes())


def build_android_build_kit_bundle():
    bundle_stream = io.BytesIO()
    with zipfile.ZipFile(bundle_stream, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        add_android_build_kit_to_archive(archive)
    bundle_stream.seek(0)
    return bundle_stream


def build_combined_download_bundle(desktop_artifact, apk_path=None):
    desktop_path, desktop_name = desktop_artifact
    bundle_stream = io.BytesIO()

    with zipfile.ZipFile(bundle_stream, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.write(desktop_path, arcname=desktop_name)
        if apk_path:
            archive.write(apk_path, arcname="Techpuls-Android.apk")
        else:
            add_android_build_kit_to_archive(archive)

    bundle_stream.seek(0)
    return bundle_stream


def apk_path_is_valid(apk_path):
    if not os.path.isfile(apk_path):
        return False
    if os.path.getsize(apk_path) < 512 * 1024:
        return False

    try:
        with zipfile.ZipFile(apk_path, 'r') as apk:
            names = apk.namelist()
            if 'AndroidManifest.xml' not in names or 'classes.dex' not in names:
                return False
            with apk.open('AndroidManifest.xml') as manifest_file:
                header = manifest_file.read(16)
                if header.startswith(b'<?xml') or b'<manifest' in header:
                    return False
    except (zipfile.BadZipFile, OSError):
        return False

    return True


def get_latest_apk_path():
    candidates = []

    for folder in (os.path.join(basedir, "bin"), os.path.join(basedir, "package_cache")):
        if not os.path.isdir(folder):
            continue
        for file_name in os.listdir(folder):
            if not file_name.lower().endswith(".apk"):
                continue
            full_path = os.path.join(folder, file_name)
            if not apk_path_is_valid(full_path):
                continue
            try:
                mtime = os.path.getmtime(full_path)
            except OSError:
                continue
            candidates.append((mtime, full_path))

    if not candidates:
        return None
    return max(candidates, key=lambda row: row[0])[1]


def is_android_apk_ready():
    return bool(get_latest_apk_path())


def is_kiosk_mode_enabled():
    return str(os.getenv("PYPONDO_KIOSK_MODE", "0")).strip().lower() in {"1", "true", "yes"}


def post_login_endpoint_for_user(user):
    if (getattr(user, "is_management", False)
            or getattr(user, "can_manage_equipment", False)
            or getattr(user, "can_borrow_equipment", False)):
        return "role_dashboard"
    return "index"


def resolve_safe_next_url():
    return resolve_safe_next_url_from_value(request.args.get("next"))


def resolve_safe_next_url_from_value(next_url):
    """Accept only a same-site relative path, excluding logout targets."""
    next_url = (next_url or "").strip()
    if (not next_url or next_url.startswith("//") or "\\" in next_url
            or any(ord(char) < 32 for char in next_url)):
        return None
    try:
        parsed = http_parse.urlsplit(next_url)
    except ValueError:
        return None
    if parsed.scheme or parsed.netloc or not parsed.path.startswith("/"):
        return None
    decoded_path = http_parse.unquote(parsed.path)
    if (decoded_path.startswith("//") or "\\" in decoded_path
            or decoded_path.rstrip("/").casefold() == "/logout"):
        return None
    return http_parse.urlunsplit(("", "", parsed.path, parsed.query, ""))


@login_manager.unauthorized_handler
def redirect_unauthorized_user():
    """Send unauthenticated users to login with a safe local return path."""
    target = request.full_path
    if target.endswith("?"):
        target = target[:-1]
    safe_target = resolve_safe_next_url_from_value(target)
    if safe_target:
        return redirect(url_for("login", next=safe_target))
    return redirect(url_for("login"))


def get_request_data():
    data = request.get_json(silent=True)
    if isinstance(data, dict):
        return data
    if request.form:
        return request.form
    if request.args:
        return request.args
    return {}


def get_request_value(name, default=None):
    payload = get_request_data()
    if hasattr(payload, "get"):
        return payload.get(name, default)
    return default


MOBILE_API_TOKEN_MAX_AGE = 30 * 24 * 60 * 60


def create_mobile_api_token(user):
    serializer = URLSafeTimedSerializer(app.config['SECRET_KEY'], salt='pypondo-mobile-api')
    return serializer.dumps({"user_id": user.id})


def get_mobile_user_from_token():
    """Resolve the signed-in mobile account from its Bearer token.

    This is the only identity source for /api/mobile routes. Reading `user_id` off the
    request instead let any device fetch or change somebody else's account.
    """
    authorization = request.headers.get('Authorization', '')
    scheme, separator, token = authorization.partition(' ')
    if not separator or scheme.lower() != 'bearer' or not token.strip():
        return None, (jsonify({"ok": False, "error": "Sign in to use the mobile app."}), 401)

    serializer = URLSafeTimedSerializer(app.config['SECRET_KEY'], salt='pypondo-mobile-api')
    try:
        payload = serializer.loads(token.strip(), max_age=MOBILE_API_TOKEN_MAX_AGE)
    except SignatureExpired:
        return None, (jsonify({"ok": False, "error": "Your mobile session has expired. Sign in again."}), 401)
    except BadSignature:
        return None, (jsonify({"ok": False, "error": "Your mobile session is invalid. Sign in again."}), 401)

    try:
        user_id = int(payload.get("user_id"))
    except (AttributeError, TypeError, ValueError):
        return None, (jsonify({"ok": False, "error": "Your mobile session is invalid. Sign in again."}), 401)

    user = db.session.get(User, user_id)
    if not user or not user.is_active:
        return None, (jsonify({"ok": False, "error": "Your mobile session is no longer valid. Sign in again."}), 401)
    if user.is_admin:
        return None, (jsonify({"ok": False, "error": "Admin accounts are not supported by the mobile client"}), 403)

    # A client that still sends user_id must not be able to drive a different account.
    requested_user_id = str(get_request_value("user_id") or '').strip()
    if requested_user_id and requested_user_id != str(user.id):
        return None, (jsonify({"ok": False, "error": "The signed-in account does not match the requested user."}), 403)
    return user, None


def get_mobile_equipment_user_from_token():
    """Equipment access supports borrower and authorized staff scanner flows."""
    user, error = get_mobile_user_from_token()
    if error:
        return None, error
    if not (user.can_manage_equipment or user.can_borrow_equipment):
        return None, (jsonify({"ok": False, "error": "Your account is not authorized to scan equipment."}), 403)
    return user, None


def get_mobile_updates_feed():
    newest_timestamp = None
    for relative_path in ("app.py", "desktop_app.py", "main.py"):
        target = os.path.join(basedir, relative_path)
        if not os.path.exists(target):
            continue
        try:
            candidate = datetime.fromtimestamp(os.path.getmtime(target)).isoformat()
        except OSError:
            continue
        if newest_timestamp is None or candidate > newest_timestamp:
            newest_timestamp = candidate

    timestamp = newest_timestamp or datetime.now().isoformat()
    return [
        {
            "version": APP_VERSION,
            "update_type": "major",
            "title": "Techpuls core system ready",
            "description": "Admin, desktop, and mobile equipment flows are available from the same server.",
            "timestamp": timestamp
        },
        {
            "version": APP_VERSION,
            "update_type": "feature",
            "title": "Mobile QR equipment lookup",
            "description": "Scan equipment labels to view item details, current condition, and recorded malfunction reports. Server pairing QR codes remain available from the admin dashboard.",
            "timestamp": timestamp
        },
        {
            "version": APP_VERSION,
            "update_type": "minor",
            "title": "LAN monitoring active",
            "description": "Client discovery, PC mapping, and live session monitoring remain available in the admin dashboard.",
            "timestamp": timestamp
        }
    ]


@app.before_request
def bootstrap_schema():
    if not getattr(app, "_schema_ready", False):
        initialize_database()


@app.after_request
def prevent_authenticated_page_caching(response):
    """Keep protected HTML, login, and logout responses out of browser caches."""
    if (response.mimetype == "text/html"
            and (session.get("_user_id") or request.endpoint in {"login", "logout"})):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response


@app.before_request
def enforce_system_lockdown():
    """Keep the application unavailable to regular users during maintenance."""
    if request.endpoint in {
        "static", "login", "logout", "handle_not_found", "system_maintenance",
        "auth_google_start", "auth_google_callback",
    }:
        return None
    if not getattr(app, "_schema_ready", False):
        return None
    state = db.session.get(SystemState, 1)
    if not state or not state.lockdown or (current_user.is_authenticated and current_user.is_admin):
        return None
    if request.path.startswith('/api/'):
        return jsonify({"ok": False, "error": "System maintenance is in progress. Only administrators can sign in."}), 503
    if not current_user.is_authenticated:
        target = request.full_path[:-1] if request.full_path.endswith("?") else request.full_path
        return redirect(url_for("login", next=target))
    return redirect(url_for("system_maintenance"))


def system_lockdown_is_active():
    """Return the persisted maintenance state when the schema is available."""
    if not getattr(app, "_schema_ready", False):
        return False
    state = db.session.get(SystemState, 1)
    return bool(state and state.lockdown)


@app.before_request
def limit_profile_picture_request_body():
    if request.method == "POST" and request.path in {"/profile", "/api/mobile/profile"}:
        request.max_content_length = MAX_PROFILE_IMAGE_BYTES + MAX_PROFILE_UPLOAD_OVERHEAD_BYTES


@app.errorhandler(RequestEntityTooLarge)
def handle_oversized_profile_picture_request(error):
    if request.path not in {"/profile", "/api/mobile/profile"}:
        return error.get_response()

    app.logger.warning(
        "Profile picture request rejected",
        extra={"endpoint": request.path, "reason": "request_too_large"},
    )
    if request.path == "/api/mobile/profile":
        return jsonify({"ok": False, "error": "Profile picture requests must be 2 MB or smaller."}), 413
    flash("Profile picture requests must be 2 MB or smaller.", "error")
    return redirect(url_for("profile.profile_page"))


def _wants_json_error():
    return request.path.startswith('/api/') or request.accept_mimetypes.best == 'application/json'


@app.errorhandler(404)
def handle_not_found(error):
    record_system_error(
        f"Route not found: {request.path}",
        level="WARNING",
        source="flask.404",
        path=request.path,
    )
    if _wants_json_error():
        return jsonify({'ok': False, 'error': 'The requested resource was not found.'}), 404
    return render_template('error.html', code=404,
        title='Page not found',
        message='We could not find what you were looking for. It may have been removed, '
                'or the QR code on this label may have been deactivated.'), 404


@app.errorhandler(500)
def handle_server_error(error):
    app.logger.exception('Unhandled request failure: %s', getattr(error, 'code', error))
    if _wants_json_error():
        return jsonify({'ok': False, 'error': 'The server could not complete the request.'}), 500
    # Do not echo exception text to the client; it is in the server log above.
    if request.path == '/borrower':
        return render_template('error.html', code=500,
            title='Equipment dashboard unavailable',
            message='Your equipment dashboard could not load. Please try again; the issue has been recorded for the equipment team.'), 500
    return render_template('error.html', code=500,
        title='Something went wrong',
        message='The server hit an unexpected problem. The details were recorded in the '
                'server log, so the equipment team can look into it.'), 500


# --- Auth Routes ---

@app.route('/register', methods=['GET', 'POST'])
def register():
    if current_user.is_authenticated: return redirect(url_for('index'))
    if request.method == 'POST':
        username = request.form['username']
        password = request.form['password']
        if User.query.filter_by(username=username).first() or AuthUser.query.filter_by(username=username).first():
            flash('Username taken.', 'error')
            return redirect(url_for('register'))
        new_user = User(username=username)
        new_user.set_password(password)
        db.session.add(new_user)
        db.session.flush()
        upsert_auth_credentials(new_user)
        db.session.commit()
        flash('Account created!', 'success')
        return redirect(url_for('login'))
    return render_template('register.html')


@app.route('/api/server-info')
def api_server_info():
    """Public API endpoint for clients to discover admin server information."""
    return jsonify(build_public_server_payload()), 200


@app.route('/api/health')
def api_health():
    return jsonify({
        "ok": True,
        "status": "healthy",
        "app_version": APP_VERSION
    }), 200


@app.route('/api/mobile/pairing')
def api_mobile_pairing():
    payload = build_public_server_payload()
    payload["pairing_mode"] = "lan_qr"
    return jsonify(payload), 200


@app.route('/mobile/pairing')
@login_required
def mobile_pairing_page():
    if not current_user.is_admin:
        abort(403)
    targets = get_mobile_pairing_targets()
    return render_template('mobile_pairing.html', pairing_targets=targets,
        pairing_primary=targets[0] if targets else None,
        public_tunnel=get_public_tunnel_snapshot())


def serialize_mobile_equipment(item, status_name=None):
    """Everything a phone needs to show an equipment record, not just its name."""
    latest = status_name if status_name is not None else community_latest_equipment_statuses(
        [item.equipment_id]).get(item.equipment_id)
    return {
        "equipment_id": item.equipment_id,
        "equipment_code": item.equipment_code,
        "equipment_name": item.equipment_name,
        "category": item.category.category_name if item.category else None,
        "laboratory": item.laboratory.laboratory_name if item.laboratory else None,
        "brand": item.brand,
        "model": item.model,
        "serial_number": item.serial_number,
        "description": item.description,
        "status": latest or "Unknown",
        "is_available": latest == 'Available',
        "owner": community_display_name(item.owner),
    }


def mobile_equipment_history(equipment_id, limit=5):
    rows = CommunityEquipmentStatusHistory.query.filter_by(equipment_id=equipment_id).order_by(
        CommunityEquipmentStatusHistory.changed_at.desc(),
        CommunityEquipmentStatusHistory.status_history_id.desc()
    ).limit(limit).all()
    return [{
        "status": row.status.status_name if row.status else None,
        "changed_at": row.changed_at.strftime('%Y-%m-%d %H:%M') if row.changed_at else None,
        "remarks": row.remarks,
        "changed_by": community_display_name(row.actor),
    } for row in rows]


@app.route('/api/equipment/scan')
def api_equipment_scan():
    """Resolve a public equipment label for the account-free mobile scanner."""
    qr_value = str(request.args.get('qr', '')).strip()
    if not qr_value or len(qr_value) > 255:
        return jsonify({"ok": False, "error": "Scan a Techpuls equipment QR code."}), 400

    qr = CommunityEquipmentQRCode.query.filter_by(qr_value=qr_value, is_active=True).first()
    if not qr or not qr.equipment:
        return jsonify({"ok": False, "error": "This equipment QR code is unknown or has been deactivated."}), 404

    item = qr.equipment
    details = serialize_mobile_equipment(item)
    if (session.get('student_scan_qr_value') != qr.qr_value
            or not session.get('student_scan_submission_key')):
        session['student_scan_submission_key'] = secrets.token_urlsafe(32)
        session['student_scan_qr_value'] = qr.qr_value
    return jsonify({"ok": True, "equipment": {
        "equipment_id": item.equipment_id,
        "equipment_code": item.equipment_code,
        "equipment_name": item.equipment_name,
        "category": details.get("category"),
        "status": details.get("status"),
    }, "csrf_token": network_csrf_token(),
        "submission_key": session['student_scan_submission_key']}), 200


def save_public_equipment_scan(qr_value, full_name, program, year_level, problem, submission_key):
    """Save a public QR scan and its linked maintenance request atomically."""
    qr_value = str(qr_value or '').strip()
    full_name = str(full_name or '').strip()
    program = str(program or '').strip()
    year_level = str(year_level or '').strip()
    problem = str(problem or '').strip()
    submission_key = str(submission_key or '').strip()

    if not qr_value or len(qr_value) > 255:
        return None, None, 'Scan a Techpuls equipment QR code first.', 400
    if not full_name or len(full_name) > 200:
        return None, None, 'Enter your full name (up to 200 characters).', 400
    if not program or len(program) > 160:
        return None, None, 'Enter your program (up to 160 characters).', 400
    if not year_level or len(year_level) > 40:
        return None, None, 'Enter your year level (up to 40 characters).', 400
    if not problem or len(problem) > 4000:
        return None, None, 'Describe the problem (up to 4,000 characters).', 400
    if not submission_key or len(submission_key) > 64:
        return None, None, 'This form expired. Reload the scanned equipment page and try again.', 400

    existing_request = CommunityMaintenanceRequest.query.filter_by(submission_key=submission_key).first()
    if existing_request:
        return existing_request, None, None, 200

    qr = CommunityEquipmentQRCode.query.filter_by(qr_value=qr_value, is_active=True).first()
    if not qr or not qr.equipment:
        return None, None, 'This equipment QR code is unknown or has been deactivated.', 404
    if community_item_retired(qr.equipment):
        return None, None, 'This equipment is retired and cannot accept student requests.', 409

    submission = CommunityEquipmentScanSubmission(
        equipment_id=qr.equipment.equipment_id,
        full_name=full_name,
        program=program,
        year_level=year_level,
    )
    priority = CommunityMaintenancePriority.query.order_by(
        CommunityMaintenancePriority.severity_level.desc()).first()
    if priority is None:
        return None, None, 'Maintenance is not configured yet. Please contact staff.', 503
    requester = get_qr_scan_requester()
    maintenance_request = CommunityMaintenanceRequest(
        equipment_id=qr.equipment.equipment_id,
        requested_by=requester.user_id,
        priority_id=priority.priority_id,
        request_description=problem,
        requested_at=datetime.now(),
        request_status='Pending',
        student_name=full_name,
        student_program=program,
        student_year=year_level,
        student_problem=problem,
        submission_key=submission_key,
        is_new=True,
    )
    db.session.add(submission)
    db.session.add(maintenance_request)
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        existing_request = CommunityMaintenanceRequest.query.filter_by(submission_key=submission_key).first()
        if existing_request:
            return existing_request, None, None, 200
        raise
    return maintenance_request, qr, None, 201


@app.route('/api/equipment/scan-submissions', methods=['POST'])
def api_equipment_scan_submission():
    """Create an account-free pending borrowing request from a student QR scan."""
    require_network_csrf()
    values = request.get_json(silent=True)
    if not isinstance(values, dict):
        values = request.form
    submission_key = str(values.get('submission_key') or '').strip()
    prior_details = CommunityBorrowingStudentDetails.query.filter_by(
        submission_key=submission_key).first() if submission_key else None
    prior_request = prior_details.borrowing if prior_details else None
    expected_key = str(session.get('student_scan_submission_key') or '')
    if not prior_request and (not expected_key or not secrets.compare_digest(expected_key, submission_key)):
        return jsonify({"ok": False, "error": "This form expired. Scan the equipment again and try again."}), 400
    scanned_qr_value = str(session.get('student_scan_qr_value') or '')
    if not scanned_qr_value:
        return jsonify({"ok": False, "error": "Scan the equipment again before submitting."}), 400
    borrowing, _qr, error_message, status_code = create_public_qr_borrow_request(
        scanned_qr_value, values, values.get('submission_key'))
    if error_message:
        return jsonify({"ok": False, "error": error_message}), status_code
    session['student_scan_submitted_borrowing_id'] = borrowing.borrowing_id
    session['student_scan_submission_key'] = secrets.token_urlsafe(32)
    return jsonify({
        "ok": True,
        "borrowing_id": borrowing.borrowing_id,
        "reference": f'BR-{borrowing.borrowing_id:06d}',
        "status": borrowing.borrowing_status,
        "message": "Waiting for custodian approval.",
    }), status_code


@app.route('/mobile/equipment/<qr_value>', methods=['GET', 'POST'])
def mobile_equipment_link(qr_value):
    """Open a phone-friendly equipment page directly from a printed QR label."""
    qr = CommunityEquipmentQRCode.query.filter_by(qr_value=qr_value, is_active=True).first()
    if not qr or not qr.equipment:
        return render_template('mobile_equipment_scan.html', equipment=None,
            error_message='This equipment QR code is unknown or has been deactivated.',
            today=datetime.now().date()), 404
    if community_item_retired(qr.equipment):
        return render_template('mobile_equipment_scan.html', equipment=None,
            error_message='This equipment is retired and cannot be requested or reported.',
            today=datetime.now().date()), 404

    form_values = {
        'full_name': str(request.form.get('full_name', '')).strip(),
        'program': str(request.form.get('program', '')).strip(),
        'year_level': str(request.form.get('year_level', '')).strip(),
        'purpose': str(request.form.get('purpose', '')).strip(),
        'expected_return_date': str(request.form.get('expected_return_date', '')).strip(),
    }
    if (session.get('student_scan_qr_value') != qr.qr_value
            or not session.get('student_scan_submission_key')):
        session['student_scan_submission_key'] = secrets.token_urlsafe(32)
        session['student_scan_qr_value'] = qr.qr_value
    if request.method == 'POST':
        require_network_csrf()
        submission_key = str(request.form.get('submission_key', '')).strip()
        prior_details = CommunityBorrowingStudentDetails.query.filter_by(
            submission_key=submission_key).first() if submission_key else None
        prior_request = prior_details.borrowing if prior_details else None
        expected_key = str(session.get('student_scan_submission_key') or '')
        if not prior_request and (not expected_key or not secrets.compare_digest(expected_key, submission_key)):
            borrowing = None
            error_message = 'This form expired. Reload the scanned equipment page and try again.'
            status_code = 400
        else:
            borrowing, _saved_qr, error_message, status_code = create_public_qr_borrow_request(
                qr.qr_value, form_values, submission_key)
        if error_message:
            return render_template('mobile_equipment_scan.html', equipment=qr.equipment,
                equipment_details=serialize_mobile_equipment(qr.equipment), qr_value=qr.qr_value,
                form_values=form_values, error_message=error_message,
                csrf_token=network_csrf_token(), submission_key=session['student_scan_submission_key'],
                today=datetime.now().date()), status_code
        session['student_scan_submitted_borrowing_id'] = borrowing.borrowing_id
        session['student_scan_submission_key'] = secrets.token_urlsafe(32)
        return redirect(url_for('mobile_equipment_link', qr_value=qr.qr_value,
            submitted=borrowing.borrowing_id), code=303)

    return render_template('mobile_equipment_scan.html', equipment=qr.equipment,
        equipment_details=serialize_mobile_equipment(qr.equipment), qr_value=qr.qr_value,
        form_values=form_values,
        csrf_token=network_csrf_token(),
        today=datetime.now().date(),
        submission_key=session['student_scan_submission_key'],
        saved_reference=(f"BR-{int(request.args.get('submitted')):06d}"
            if str(request.args.get('submitted', '')).isdigit()
            and int(request.args.get('submitted')) == session.get('student_scan_submitted_borrowing_id') else None))


def serialize_mobile_borrowing(borrowing):
    return {
        "borrowing_id": borrowing.borrowing_id,
        "borrower": community_display_name(borrowing.borrower),
        "status": borrowing.borrowing_status,
        "purpose": borrowing.purpose,
        "requested_on": borrowing.borrow_date.strftime('%Y-%m-%d %H:%M') if borrowing.borrow_date else None,
        "expected_return": borrowing.expected_return_date.strftime('%Y-%m-%d') if borrowing.expected_return_date else None,
        "items": [serialize_mobile_equipment(line.equipment) for line in borrowing.items if line.equipment],
    }


@app.route('/api/mobile/equipment/scan')
def api_mobile_equipment_scan():
    user, error = get_mobile_equipment_user_from_token()
    if error:
        return error

    qr_value = str(request.args.get('qr', '')).strip()
    if not qr_value or len(qr_value) > 255:
        return jsonify({"ok": False, "error": "Scan a Techpuls equipment QR code."}), 400

    qr = CommunityEquipmentQRCode.query.filter_by(qr_value=qr_value, is_active=True).first()
    if not qr or not qr.equipment:
        return jsonify({"ok": False, "error": "This equipment QR code is unknown or has been deactivated."}), 404

    item = qr.equipment
    if user.can_borrow_equipment and community_item_retired(item):
        return jsonify({"ok": False, "error": "Retired equipment is not available to borrowers."}), 404
    equipment = serialize_mobile_equipment(item)
    equipment["history"] = mobile_equipment_history(item.equipment_id)
    equipment["can_request"] = bool(user.can_borrow_equipment and equipment["is_available"])
    return jsonify({"ok": True, "equipment": equipment}), 200


@app.route('/api/mobile/equipment/mine')
def api_mobile_equipment_mine():
    """The mobile view of the instructor's own lending items."""
    user, error = get_mobile_equipment_user_from_token()
    if error:
        return error
    if user.role != 'instructor':
        return jsonify({"ok": True, "equipment": []}), 200
    identity = ensure_community_user(user)
    items = CommunityEquipment.query.filter_by(owner_user_id=identity.user_id).order_by(
        CommunityEquipment.equipment_name).all()
    statuses = community_latest_equipment_statuses([item.equipment_id for item in items])
    return jsonify({"ok": True, "equipment": [
        serialize_mobile_equipment(item, statuses.get(item.equipment_id)) for item in items]}), 200


@app.route('/api/mobile/equipment', methods=['POST'])
def api_mobile_equipment_register():
    user, error = get_mobile_equipment_user_from_token()
    if error:
        return error
    if user.role != 'instructor':
        return jsonify({"ok": False, "error": "Only instructors can list lending items."}), 403
    item, message = register_instructor_equipment(user, get_request_data())
    if item is None:
        return jsonify({"ok": False, "error": message}), 400
    qr = CommunityEquipmentQRCode.query.filter_by(equipment_id=item.equipment_id).first()
    equipment = serialize_mobile_equipment(item)
    equipment["qr_value"] = qr.qr_value if qr else None
    # Rendered locally: the label never leaves for an external QR service.
    equipment["qr_image_url"] = local_qr_data_url(qr.qr_value) if qr else ''
    return jsonify({"ok": True, "equipment": equipment,
        "message": "Your item is listed in the borrowing catalog."}), 201


@app.route('/api/mobile/equipment/requests')
def api_mobile_equipment_requests():
    user, error = get_mobile_equipment_user_from_token()
    if error:
        return error
    identity = ensure_community_user(user)
    open_statuses = ('Pending', 'Borrowed', 'Return Requested', 'Overdue')
    rows = CommunityBorrowing.query.join(CommunityBorrowingItem).join(
        CommunityEquipment, CommunityEquipment.equipment_id == CommunityBorrowingItem.equipment_id
    ).filter(CommunityEquipment.owner_user_id == identity.user_id).filter(
        CommunityBorrowing.borrowing_status.in_(list(open_statuses))
    ).distinct().order_by(CommunityBorrowing.borrow_date.desc()).all()
    return jsonify({"ok": True,
        "requests": [serialize_mobile_borrowing(borrowing) for borrowing in rows],
        "pending_count": sum(1 for borrowing in rows if borrowing.borrowing_status == 'Pending')}), 200


@app.route('/api/mobile/equipment/requests/<int:borrowing_id>/review', methods=['POST'])
def api_mobile_equipment_review(borrowing_id):
    user, error = get_mobile_equipment_user_from_token()
    if error:
        return error
    borrowing = db.session.get(CommunityBorrowing, borrowing_id)
    decision = str(get_request_value('decision') or '').strip().lower()
    outcome, message = review_borrowing_request(borrowing, decision, user, get_request_value('reason'))
    succeeded = outcome in {'approved', 'declined'}
    status_code = 200 if succeeded else {'invalid': 400, 'forbidden': 403}.get(outcome, 409)
    return jsonify({"ok": succeeded, "outcome": outcome, "message": message}), status_code


@app.route('/api/mobile/equipment/<int:equipment_id>/request', methods=['POST'])
def api_mobile_equipment_borrow_request(equipment_id):
    user, error = get_mobile_equipment_user_from_token()
    if error:
        return error
    if not user.can_borrow_equipment:
        return jsonify({"ok": False, "error": "Your account cannot request equipment."}), 403
    borrowing, message = create_borrow_request(user, equipment_id, get_request_data())
    if borrowing is None:
        return jsonify({"ok": False, "error": message}), 400
    return jsonify({"ok": True, "borrowing_id": borrowing.borrowing_id,
        "message": "Borrow request sent for approval."}), 201


@app.route('/api/mobile/equipment/<int:equipment_id>/issue', methods=['POST'])
def api_mobile_equipment_issue(equipment_id):
    """Submit a mobile equipment concern for authorized staff verification."""
    user, error = get_mobile_equipment_user_from_token()
    if error:
        return error
    item = db.session.get(CommunityEquipment, equipment_id)
    title = str(get_request_value('issue_title', '')).strip()
    description = str(get_request_value('issue_description', '')).strip()
    if not item or not title or not description:
        return jsonify({"ok": False, "error": "Issue title and description are required."}), 400
    identity = ensure_community_user(user)
    issue = CommunityIssue(
        equipment_id=item.equipment_id,
        reported_by=identity.user_id,
        issue_title=title,
        issue_description=description,
    )
    db.session.add(issue)
    db.session.flush()
    change_community_equipment_status(item, 'Under Maintenance', user, f'Issue reported: {title}')
    community_audit('Reported equipment issue', 'issues', issue.issue_id, new_value=title, actor=identity)
    db.session.commit()
    return jsonify({"ok": True, "message": "Issue report submitted for verification."}), 201


@app.route('/api/mobile/login', methods=['POST'])
def api_mobile_login():
    if system_lockdown_is_active():
        return jsonify({"ok": False, "error": "System maintenance is in progress. Only administrators can sign in."}), 503
    username = str(get_request_value("username", "")).strip()
    password = str(get_request_value("password", "")).strip()
    if not username or not password:
        return jsonify({"ok": False, "error": "Username and password are required"}), 400

    user = authenticate_credentials(username, password)
    if not user:
        return jsonify({"ok": False, "error": "Invalid credentials"}), 401
    if user.is_admin:
        return jsonify({"ok": False, "error": "Admin accounts are not supported by the mobile client"}), 403
    if user.role not in {"student", "instructor"}:
        return jsonify({"ok": False, "error": "The mobile borrower app is available only to students and instructors."}), 403

    return jsonify({
        "ok": True,
        "user_id": user.id,
        "username": user.username,
        "full_name": user.full_name or user.username,
        "role": user.role or "student",
        "can_manage_equipment": bool(user.can_manage_equipment),
        "can_borrow_equipment": bool(user.can_borrow_equipment),
        "access_token": create_mobile_api_token(user),
        "app_version": APP_VERSION
    }), 200


@app.route('/api/mobile/register', methods=['POST'])
def api_mobile_register():
    """Create a borrower account in the server's main and dedicated auth databases."""
    username = str(get_request_value("username", "")).strip()
    full_name = str(get_request_value("full_name", "")).strip()
    password = str(get_request_value("password", ""))
    role = str(get_request_value("role", "student")).strip().lower()

    if not re.fullmatch(r"[A-Za-z0-9_.-]{3,80}", username):
        return jsonify({"ok": False, "error": "Username must be 3-80 letters, numbers, dots, underscores, or hyphens."}), 400
    if len(full_name) < 2 or len(full_name) > 160:
        return jsonify({"ok": False, "error": "Enter your full name."}), 400
    if len(password) < 8:
        return jsonify({"ok": False, "error": "Password must be at least 8 characters."}), 400
    if role not in {"student", "instructor"}:
        return jsonify({"ok": False, "error": "Borrower accounts can only be students or instructors."}), 400
    if User.query.filter_by(username=username).first() or AuthUser.query.filter_by(username=username).first():
        return jsonify({"ok": False, "error": "That username is already in use."}), 409

    try:
        user = User(username=username, full_name=full_name, role=role)
        user.set_password(password)
        db.session.add(user)
        db.session.flush()
        upsert_auth_credentials(user)
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return jsonify({"ok": False, "error": "That username is already in use."}), 409

    return jsonify({
        "ok": True,
        "user_id": user.id,
        "username": user.username,
        "full_name": user.full_name,
        "role": user.role,
        "can_manage_equipment": False,
        "can_borrow_equipment": True,
        "access_token": create_mobile_api_token(user),
        "app_version": APP_VERSION,
        "message": "Borrower account created."
    }), 201


@app.route('/api/mobile/pcs', methods=['GET'])
def api_mobile_pcs():
    now_dt = datetime.now()
    pcs = PC.query.order_by(PC.id.asc()).all()
    payload = []
    for pc in pcs:
        usage_state = get_pc_usage_state(pc, now_dt=now_dt)
        payload.append({
            "id": pc.id,
            "name": pc.name,
            "is_occupied": usage_state["in_use"],
            "lan_ip": pc.lan_ip,
            "online": usage_state["online_now"]
        })
    return jsonify({"ok": True, "pcs": payload}), 200


@app.route('/api/mobile/updates', methods=['GET'])
def api_mobile_updates():
    return jsonify({"ok": True, "updates": get_mobile_updates_feed()}), 200


@app.route('/api/mobile/profile', methods=['GET', 'POST'])
def api_mobile_profile():
    user, error = get_mobile_user_from_token()
    if error:
        return error

    if request.method == 'GET':
        return jsonify({
            "ok": True,
            "profile": {
                "user_id": user.id,
                "username": user.username,
                "full_name": user.full_name or user.username,
                "role": user.role or "student",
                "has_profile_picture": bool(user.profile_picture and user.profile_picture_mime),
            }
        }), 200

    payload = request.get_json(silent=True) if request.is_json else request.form
    payload = payload or {}
    action = str(payload.get('action') or '').strip()
    if action == 'change_password':
        current_password = str(payload.get('current_password') or '')
        new_password = str(payload.get('new_password') or '')
        if not user.check_password(current_password):
            return jsonify({"ok": False, "error": "Current password is incorrect."}), 400
        if len(new_password) < 8:
            return jsonify({"ok": False, "error": "New password must be at least 8 characters."}), 400
        if new_password == current_password:
            return jsonify({"ok": False, "error": "Choose a password different from your current one."}), 400
        user.set_password(new_password)
        db.session.commit()
        return jsonify({"ok": True, "message": "Password updated."}), 200

    if action == 'upload_picture':
        if not user.check_password(str(request.form.get('current_password') or '')):
            app.logger.warning(
                "Mobile profile picture upload rejected",
                extra={"user_id": user.id, "reason": "password_mismatch"},
            )
            return jsonify({"ok": False, "error": "Enter your current password to change your profile picture."}), 400
        image = request.files.get('profile_picture')
        try:
            image_data, image_type, upload_error = read_profile_image(image)
        except OSError as error:
            app.logger.error(
                "Mobile profile picture upload could not be read",
                extra={
                    "user_id": user.id,
                    "reason": "read_error",
                    "error_type": type(error).__name__,
                },
            )
            return jsonify({"ok": False, "error": "The uploaded picture could not be read. Please try again."}), 500
        if upload_error in {"missing", "too_large", "invalid_type"}:
            app.logger.warning(
                "Mobile profile picture upload rejected",
                extra={"user_id": user.id, "reason": upload_error},
            )
        if upload_error == "too_large":
            return jsonify({"ok": False, "error": "Profile pictures must be 2 MB or smaller."}), 400
        if upload_error in {"missing", "invalid_type"}:
            return jsonify({"ok": False, "error": "Upload a valid JPG, PNG, or WebP image."}), 400
        user.profile_picture = image_data
        user.profile_picture_mime = image_type
        try:
            db.session.commit()
        except SQLAlchemyError as error:
            db.session.rollback()
            app.logger.error(
                "Mobile profile picture upload could not be saved",
                extra={
                    "user_id": user.id,
                    "reason": "database_error",
                    "error_type": type(error).__name__,
                },
            )
            return jsonify({"ok": False, "error": "The picture could not be saved. Please try again."}), 500
        return jsonify({"ok": True, "message": "Profile picture updated."}), 200

    if action == 'remove_picture':
        if not user.check_password(str(request.form.get('current_password') or '')):
            return jsonify({"ok": False, "error": "Enter your current password to remove your profile picture."}), 400
        user.profile_picture = None
        user.profile_picture_mime = None
        db.session.commit()
        return jsonify({"ok": True, "message": "Profile picture removed."}), 200

    return jsonify({"ok": False, "error": "Unsupported profile action."}), 400


@app.route('/favicon.ico')
def favicon():
    favicon_path = os.path.join(assets_dir, 'pypondo.ico')
    if os.path.exists(favicon_path):
        return send_file(favicon_path, mimetype='image/x-icon', max_age=86400)
    return '', 404


@app.route('/app-icon.png')
def app_icon():
    icon_path = os.path.join(assets_dir, 'pypondo-icon-256.png')
    if os.path.exists(icon_path):
        return send_file(icon_path, mimetype='image/png', max_age=86400)
    return '', 404


def complete_login(user):
    """Sign a verified user in and route them to their dashboard."""
    login_user(user)
    safe_next = resolve_safe_next_url()
    if safe_next:
        return redirect(safe_next)
    return redirect(url_for(post_login_endpoint_for_user(user)))


@app.route('/login', methods=['GET', 'POST'])
def login():
    lockdown = system_lockdown_is_active()
    if current_user.is_authenticated:
        if lockdown and not current_user.is_admin:
            logout_user()
            flash('System maintenance is in progress. Only administrators can sign in.', 'error')
            return render_template('login.html', kiosk_mode=is_kiosk_mode_enabled(), google_oauth_enabled=google_oauth_enabled)
        return redirect(url_for(post_login_endpoint_for_user(current_user)))
    if request.method == 'POST':
        username = request.form['username']
        password = request.form['password']
        user = authenticate_credentials(username, password)
        if user and lockdown and not user.is_admin:
            flash('System maintenance is in progress. Only administrators can sign in.', 'error')
        elif user:
            return complete_login(user)
        else:
            flash('Invalid credentials', 'error')
    return render_template('login.html', kiosk_mode=is_kiosk_mode_enabled(), google_oauth_enabled=google_oauth_enabled)


@app.route('/logout', methods=['GET', 'POST'])
def logout():
    # Keep old links and browser prefetches harmless; only explicit POST signs out.
    if request.method != 'POST':
        if current_user.is_authenticated:
            return redirect(url_for(post_login_endpoint_for_user(current_user)))
        return redirect(url_for('login'))

    active_session = None
    if current_user.is_authenticated:
        active_session = Session.query.filter_by(user_id=current_user.id, end_time=None).order_by(Session.start_time.desc()).first()
    if active_session:
        finalize_session(active_session)
        db.session.commit()
    logout_user()
    session.clear()
    response = redirect(url_for('login'))
    response.delete_cookie(
        app.config.get('SESSION_COOKIE_NAME', 'session'),
        path=app.config.get('SESSION_COOKIE_PATH') or '/',
        domain=app.config.get('SESSION_COOKIE_DOMAIN'),
    )
    return response


def google_oauth_redirect_uri():
    """Callback URL registered in Google Cloud Console (overridable for tunnels)."""
    return GOOGLE_REDIRECT_URI or (request.url_root.rstrip('/') + url_for('auth_google_callback'))


def derive_unique_username(email):
    """Build a free username from the email local part (user, user2, user3, ...)."""
    base = re.sub(r'[^a-z0-9._-]', '', email.split('@', 1)[0].lower())[:64] or 'user'
    candidate = base
    suffix = 1
    while User.query.filter_by(username=candidate).first() or AuthUser.query.filter_by(username=candidate).first():
        suffix += 1
        candidate = f'{base}{suffix}'
    return candidate


def create_google_user(email, display_name, google_sub):
    """Create a student account (cafe db) plus its credential row (auth db) for a Google sign-in."""
    username = derive_unique_username(email)
    user = User(
        username=username,
        full_name=(display_name or username).strip()[:160] or username,
        role='student',
    )
    # Google-only accounts never sign in with a password; the mirror still needs
    # a non-null hash, so store an unusable random value.
    user.password_hash = generate_password_hash(secrets.token_urlsafe(24))
    db.session.add(user)
    db.session.flush()
    db.session.add(AuthUser(
        id=user.id,
        username=username,
        email=email,
        google_sub=google_sub,
        provider='google',
    ))
    return user


@app.route('/auth/google')
def auth_google_start():
    if not google_oauth_enabled:
        flash('Google sign-in is not configured on this server.', 'error')
        return redirect(url_for('login'))
    state = secrets.token_urlsafe(32)
    session['google_oauth_state'] = state
    params = http_parse.urlencode({
        'client_id': GOOGLE_CLIENT_ID,
        'redirect_uri': google_oauth_redirect_uri(),
        'response_type': 'code',
        'scope': 'openid email profile',
        'state': state,
        'prompt': 'select_account',
    })
    return redirect(f'{GOOGLE_AUTH_ENDPOINT}?{params}')


@app.route('/auth/google/callback')
def auth_google_callback():
    expected_state = session.pop('google_oauth_state', None)
    if not expected_state or request.args.get('state') != expected_state:
        flash('Google sign-in could not be verified. Please try again.', 'error')
        return redirect(url_for('login'))
    if current_user.is_authenticated:
        return redirect(url_for(post_login_endpoint_for_user(current_user)))
    code = request.args.get('code')
    if not code:
        flash('Google sign-in was cancelled.', 'error')
        return redirect(url_for('login'))
    try:
        token_response = requests.post(GOOGLE_TOKEN_ENDPOINT, data={
            'code': code,
            'client_id': GOOGLE_CLIENT_ID,
            'client_secret': GOOGLE_CLIENT_SECRET,
            'redirect_uri': google_oauth_redirect_uri(),
            'grant_type': 'authorization_code',
        }, timeout=10)
        access_token = token_response.json().get('access_token')
    except (requests.RequestException, ValueError):
        access_token = None
    if not access_token:
        flash('Google sign-in failed. Please try again.', 'error')
        return redirect(url_for('login'))
    try:
        profile_response = requests.get(
            GOOGLE_USERINFO_ENDPOINT,
            headers={'Authorization': f'Bearer {access_token}'},
            timeout=10,
        )
        google_profile = profile_response.json()
    except (requests.RequestException, ValueError):
        flash('Google sign-in failed: could not read your Google profile.', 'error')
        return redirect(url_for('login'))
    email = str(google_profile.get('email') or '').strip().lower()
    google_sub = str(google_profile.get('sub') or '').strip()
    if not google_sub or not email or not google_profile.get('email_verified'):
        flash('Your Google account does not share a verified email address.', 'error')
        return redirect(url_for('login'))

    account = AuthUser.query.filter_by(google_sub=google_sub).first()
    if account is None:
        account = AuthUser.query.filter_by(email=email).first()
    if account is None:
        user = create_google_user(email, str(google_profile.get('name') or ''), google_sub)
    else:
        if not account.google_sub:
            account.google_sub = google_sub
        user = db.session.get(User, account.id)
    if user is None or not user.is_active:
        db.session.rollback()
        flash('This account is inactive.', 'error')
        return redirect(url_for('login'))
    if system_lockdown_is_active() and not user.is_admin:
        db.session.rollback()
        flash('System maintenance is in progress. Only administrators can sign in.', 'error')
        return redirect(url_for('login'))
    db.session.commit()
    return complete_login(user)


# --- Main Routes ---

@app.route('/client')
@login_required
def client_entry():
    flash('The PC-cafe client has been retired. Use equipment borrowing instead.', 'info')
    return redirect(url_for(post_login_endpoint_for_user(current_user)))


@app.route('/client/desktop')
@login_required
def client_desktop():
    flash('PC-cafe sessions have been retired.', 'info')
    return redirect(url_for(post_login_endpoint_for_user(current_user)))


def landing_equipment_stats():
    total = CommunityEquipment.query.count()
    statuses = community_latest_equipment_statuses()
    available = sum(status == 'Available' for status in statuses.values())
    borrowed = sum(status == 'Borrowed' for status in statuses.values())
    return {
        'equipment_total': total,
        'equipment_available': available,
        'equipment_needs_attention': max(0, total - available - borrowed),
        'equipment_reports': CommunityIssue.query.count(),
    }


@app.route('/landing')
def landing():
    if current_user.is_authenticated:
        return redirect(url_for('index'))
    return render_template('landing.html', **landing_equipment_stats())


@app.route('/')
def index():
    if not current_user.is_authenticated:
        return render_template('landing.html', **landing_equipment_stats())
    # Keep the legacy system console reachable from the admin sidebar. Other
    # roles use the role dashboard as their home page.
    if (not current_user.is_admin and (getattr(current_user, 'is_management', False)
            or getattr(current_user, 'can_manage_equipment', False)
            or getattr(current_user, 'can_borrow_equipment', False))):
        return redirect(url_for('role_dashboard'))

    pcs = PC.query.all()
    android_apk_ready = is_android_apk_ready() if current_user.is_admin else False
    users = User.query.all() if current_user.is_admin else [current_user]
    active_sessions = Session.query.filter_by(end_time=None).order_by(Session.start_time.asc()).all()
    local_ips = get_local_lan_addresses() if current_user.is_admin else []
    mobile_pairing_targets = get_mobile_pairing_targets() if current_user.is_admin else []
    mobile_pairing_primary = mobile_pairing_targets[0] if mobile_pairing_targets else None
    public_tunnel = get_public_tunnel_snapshot() if current_user.is_admin else None
    lan_summary = build_primary_ipv4_network_summary() if current_user.is_admin else None
    gateway_scan = get_gateway_client_scan(non_blocking=True) if current_user.is_admin else None
    discovered_ips = [row.get("ip") for row in (gateway_scan.get("clients", []) if isinstance(gateway_scan, dict) else [])] if current_user.is_admin else []
    assigned_ips = {pc.lan_ip for pc in pcs if pc.lan_ip}
    online_window_seconds = get_agent_online_window_seconds()
    now_dt = datetime.now()
    pending_statuses = {"queued", "sent"}
    pending_counts = {}
    active_session_by_pc = {}
    active_session_user_by_id = {}
    for session in active_sessions:
        active_session_by_pc.setdefault(session.pc_id, session)
    if active_sessions:
        session_user_ids = sorted({session.user_id for session in active_sessions if session.user_id})
        for user in User.query.filter(User.id.in_(session_user_ids)).all():
            active_session_user_by_id[user.id] = user

    for pc in pcs:
        active_session = active_session_by_pc.get(pc.id)
        online_now = is_pc_online(pc, now_dt, online_window_seconds)
        effective_in_use = bool(pc.is_occupied or active_session or online_now)
        usage_started_at = None
        usage_source = None
        if active_session:
            usage_started_at = active_session.start_time
            usage_source = "session"
        elif online_now:
            usage_started_at = pc.online_since_at or pc.last_agent_seen_at
            usage_source = "online"
        elif pc.is_occupied:
            usage_source = "occupied"

        pc.dashboard_session = active_session
        pc.dashboard_session_user = active_session_user_by_id.get(active_session.user_id) if active_session else None
        pc.dashboard_session_username = (
            active_session_user_by_id.get(active_session.user_id).username
            if active_session and active_session_user_by_id.get(active_session.user_id) else None
        )
        pc.dashboard_online = online_now
        pc.dashboard_in_use = effective_in_use
        pc.dashboard_usage_source = usage_source
        pc.dashboard_usage_started_text = usage_started_at.strftime('%Y-%m-%d %H:%M:%S') if usage_started_at else None
        pc.dashboard_usage_duration_text = (
            format_duration_compact((now_dt - usage_started_at).total_seconds())
            if usage_started_at else None
        )

    if current_user.is_admin:
        for cmd in LanCommand.query.filter(LanCommand.status.in_(list(pending_statuses))).all():
            pending_counts[cmd.pc_name] = pending_counts.get(cmd.pc_name, 0) + 1

    agent_status = []
    if current_user.is_admin:
        mapped_ips = set()
        for pc in pcs:
            last_seen = pc.last_agent_seen_at
            is_online = is_pc_online(pc, now_dt, online_window_seconds)
            if last_seen:
                age_seconds = int(max((now_dt - last_seen).total_seconds(), 0))
                if age_seconds < 60:
                    seen_text = f"{age_seconds}s ago"
                else:
                    seen_text = f"{age_seconds // 60}m ago"
            else:
                seen_text = "never"
            agent_status.append({
                "pc_name": pc.name,
                "lan_ip": pc.lan_ip,
                "online": is_online,
                "seen_text": seen_text,
                "online_since_at": pc.online_since_at.isoformat() if pc.online_since_at else None,
                "queue_count": pending_counts.get(pc.name, 0)
            })
            if pc.lan_ip:
                mapped_ips.add(pc.lan_ip)

        for ip in discovered_ips:
            if ip in mapped_ips:
                continue
            agent_status.append({
                "pc_name": f"Unmapped-{ip}",
                "lan_ip": ip,
                "online": False,
                "seen_text": "never",
                "queue_count": 0
            })

    pc_status_chart = [
        {"label": "Ready", "value": sum(not pc.dashboard_in_use for pc in pcs), "color": "#36c98f"},
        {"label": "In use", "value": sum(pc.dashboard_in_use for pc in pcs), "color": "#ff7184"},
        {"label": "Online", "value": sum(pc.dashboard_online for pc in pcs), "color": "#58a8ff"},
    ]

    return render_template(
        'index.html',
        pcs=pcs,
        pc_status_chart=pc_status_chart,
        users=users,
        sessions=active_sessions,
        local_ips=local_ips,
        mobile_pairing_targets=mobile_pairing_targets,
        mobile_pairing_primary=mobile_pairing_primary,
        public_tunnel=public_tunnel,
        discovered_ips=discovered_ips,
        lan_summary=lan_summary,
        gateway_scan=gateway_scan,
        assigned_ips=assigned_ips,
        agent_status=agent_status,
        android_apk_ready=android_apk_ready,
        android_download_label="Download APK" if android_apk_ready else "Download build kit",
        android_download_note=(
            "Android APK is ready for direct download."
            if android_apk_ready else
            "APK is not built yet. This downloads the Android build kit with WSL/Linux build scripts."
        ),
        combined_download_label="Download desktop + phone" if android_apk_ready else "Download desktop + Android kit"
    )


def community_latest_equipment_statuses(equipment_ids=None):
    latest_timestamps = db.session.query(
        CommunityEquipmentStatusHistory.equipment_id.label('equipment_id'),
        db.func.max(CommunityEquipmentStatusHistory.changed_at).label('latest_changed_at')
    ).group_by(CommunityEquipmentStatusHistory.equipment_id)
    if equipment_ids is not None:
        if not equipment_ids:
            return {}
        latest_timestamps = latest_timestamps.filter(CommunityEquipmentStatusHistory.equipment_id.in_(equipment_ids))
    latest_timestamps = latest_timestamps.subquery()
    latest_ids = db.session.query(
        db.func.max(CommunityEquipmentStatusHistory.status_history_id).label('latest_status_id')
    ).join(latest_timestamps,
        (CommunityEquipmentStatusHistory.equipment_id == latest_timestamps.c.equipment_id)
        & (CommunityEquipmentStatusHistory.changed_at == latest_timestamps.c.latest_changed_at)
    ).group_by(CommunityEquipmentStatusHistory.equipment_id).subquery()
    rows = db.session.query(
        CommunityEquipmentStatusHistory.equipment_id,
        CommunityEquipmentStatus.status_name
    ).join(latest_ids,
        CommunityEquipmentStatusHistory.status_history_id == latest_ids.c.latest_status_id
    ).join(CommunityEquipmentStatus,
        CommunityEquipmentStatus.status_id == CommunityEquipmentStatusHistory.status_id
    ).all()
    return {equipment_id: status_name for equipment_id, status_name in rows}


@app.template_filter('status_badge_class')
def status_badge_class(status_name):
    """Map a status/condition label to a badge color class.

    Mirrors the mobile app's statusPillClass so both surfaces agree:
    green for available/healthy, amber for borrowed or pending, red for
    maintenance or damaged, neutral gray otherwise.
    """
    value = str(status_name or '').lower()
    if re.search(r'maintenance|repair|broken|faulty|damaged|missing|poor|inactive|cancelled|rejected', value):
        return 'status-danger'
    if re.search(r'borrow|loan|occupied|in use|reserved|busy|fair|pending|overdue|awaiting|requested', value):
        return 'status-warn'
    if re.search(r'availab|free|online|ready|active|good|paid|returned', value):
        return 'status-ok'
    return 'status-neutral'


@app.template_filter('system_error_summary')
def system_error_summary(error):
    """Return the first log line with the final exception type and message."""
    message = str(getattr(error, 'message', '') or 'Application error').strip().splitlines()[0]
    error_traceback = str(getattr(error, 'traceback', '') or '')
    exception_lines = [
        line.strip() for line in error_traceback.splitlines()
        if re.match(r'^[\w.]+(?:Error|Exception|Failure)(?::|$)', line.strip())
    ]
    if exception_lines:
        exception = exception_lines[-1]
        if exception not in message:
            message = f'{message} – {exception}'
    return message


@app.route('/equipment')
@login_required
def equipment_dashboard():
    if not current_staff_or_redirect():
        return redirect(url_for('index'))
    dashboard_tabs = [
        {'key': 'inventory', 'label': 'Inventory'},
        {'key': 'maintenance', 'label': 'Maintenance Requests' if current_user.role == 'it_technician' else 'Maintenance'},
        {'key': 'reports', 'label': 'Reports'},
        {'key': 'catalogs', 'label': 'Catalogs'}
    ]
    if current_user.is_management:
        dashboard_tabs.insert(1, {'key': 'approvals', 'label': 'Borrowing approvals'})
    if current_user.is_admin or current_user.is_dean:
        dashboard_tabs.append({'key': 'users', 'label': 'User access'})
    allowed_views = {tab['key'] for tab in dashboard_tabs}
    dashboard_view = request.args.get('view', 'inventory')
    if dashboard_view not in allowed_views:
        dashboard_view = 'inventory'
    can_view_student_details = can_view_student_maintenance(current_user._get_current_object())
    if dashboard_view == 'maintenance' and not can_view_student_details:
        flash('Only maintenance staff, IT technicians, and administrators can view student maintenance reports.', 'error')
        return redirect(url_for('equipment_dashboard', view='inventory'))
    identity = ensure_community_user(current_user._get_current_object())
    page_number = request.args.get('page', 1, type=int)
    equipment_page = None
    equipment = []
    equipment_total = CommunityEquipment.query.count()
    if dashboard_view in {'inventory', 'maintenance'}:
        equipment_page = CommunityEquipment.query.order_by(CommunityEquipment.equipment_name).paginate(
            page=max(1, page_number), per_page=24, error_out=False)
        equipment = equipment_page.items

    equipment_status = community_latest_equipment_statuses(
        [item.equipment_id for item in equipment] if equipment else [])
    pending_borrowings = []
    active_borrowings = []
    borrowing_history = []
    return_inspections = []
    borrower_search = (request.args.get('q') or '').strip()

    def by_borrower_name(query):
        """Restrict a borrowing query to borrowers whose name matches the search box.

        Matches first name, last name or the joined full name so one box finds a
        person however the register spells them.
        """
        if not borrower_search:
            return query
        term = f'%{borrower_search}%'
        return query.join(CommunityUser, CommunityUser.user_id == CommunityBorrowing.borrower_id).filter(db.or_(
            CommunityUser.first_name.ilike(term),
            CommunityUser.last_name.ilike(term),
            (CommunityUser.first_name + ' ' + CommunityUser.last_name).ilike(term),
            CommunityBorrowing.student_details.has(
                CommunityBorrowingStudentDetails.full_name.ilike(term))))

    if dashboard_view == 'approvals':
        pending_query = CommunityBorrowing.query.filter_by(borrowing_status='Pending')
        pending_borrowings = by_borrower_name(pending_query).order_by(
            CommunityBorrowing.borrow_date.desc()).limit(200).all()
        active_borrowings = by_borrower_name(CommunityBorrowing.query.filter(
            CommunityBorrowing.borrowing_status.in_(['Borrowed', 'Return Requested', 'Overdue'])
        )).order_by(CommunityBorrowing.expected_return_date).limit(200).all()
        borrowing_history = by_borrower_name(CommunityBorrowing.query).order_by(
            CommunityBorrowing.borrow_date.desc()).limit(200).all()
        inspection_query = CommunityReturnInspection.query.join(
            CommunityBorrowingItem,
            CommunityBorrowingItem.borrowing_item_id == CommunityReturnInspection.borrowing_item_id
        ).join(CommunityBorrowing,
               CommunityBorrowing.borrowing_id == CommunityBorrowingItem.borrowing_id)
        if borrower_search:
            matching_borrowers = CommunityUser.query.filter(db.or_(
                CommunityUser.first_name.ilike(f'%{borrower_search}%'),
                CommunityUser.last_name.ilike(f'%{borrower_search}%'),
                (CommunityUser.first_name + ' ' + CommunityUser.last_name).ilike(f'%{borrower_search}%')
            )).with_entities(CommunityUser.user_id)
            inspection_query = inspection_query.filter(CommunityBorrowing.borrower_id.in_(matching_borrowers))
        return_inspections = inspection_query.order_by(
            CommunityReturnInspection.inspection_date.desc()).limit(200).all()

    maintenance_total = CommunityMaintenanceRequest.query.count() if dashboard_view == 'approvals' else 0
    requests = []
    schedules = []
    technicians = []
    maintenance_records = []
    if dashboard_view == 'maintenance':
        maintenance_query = CommunityMaintenanceRequest.query
        request_status_filter = str(request.args.get('status', '')).strip()
        if request_status_filter in {'Pending', 'In Progress', 'Completed'}:
            maintenance_query = maintenance_query.filter_by(request_status=request_status_filter)
        requested_from = str(request.args.get('from_date', '')).strip()
        requested_to = str(request.args.get('to_date', '')).strip()
        try:
            if requested_from:
                maintenance_query = maintenance_query.filter(
                    CommunityMaintenanceRequest.requested_at >= datetime.strptime(requested_from, '%Y-%m-%d'))
        except ValueError:
            requested_from = ''
        try:
            if requested_to:
                maintenance_query = maintenance_query.filter(
                    CommunityMaintenanceRequest.requested_at < datetime.strptime(requested_to, '%Y-%m-%d') + timedelta(days=1))
        except ValueError:
            requested_to = ''
        if borrower_search:
            term = f'%{borrower_search}%'
            maintenance_query = maintenance_query.join(
                CommunityEquipment, CommunityEquipment.equipment_id == CommunityMaintenanceRequest.equipment_id
            ).filter(db.or_(
                CommunityMaintenanceRequest.student_name.ilike(term),
                CommunityEquipment.equipment_code.ilike(term),
                CommunityEquipment.equipment_name.ilike(term),
                CommunityEquipment.serial_number.ilike(term),
            ))
        requests = maintenance_query.order_by(
            CommunityMaintenanceRequest.is_new.desc(),
            CommunityMaintenanceRequest.requested_at.desc(),
            CommunityMaintenanceRequest.request_id.desc()).all()
        if current_user.can_manage_maintenance_schedules:
            schedules = CommunityMaintenanceSchedule.query.filter(
                CommunityMaintenanceSchedule.schedule_status.in_(['Scheduled', 'Completed'])
            ).order_by(CommunityMaintenanceSchedule.schedule_date.desc()).limit(100).all()
            technicians = CommunityUser.query.join(
                CommunityRole, CommunityRole.role_id == CommunityUser.role_id
            ).filter(
                CommunityRole.role_name == 'it_technician',
                CommunityUser.account_status == 'Active'
            ).order_by(CommunityUser.first_name, CommunityUser.last_name).all()
        elif current_user.role == 'it_technician':
            schedules = CommunityMaintenanceSchedule.query.filter(
                CommunityMaintenanceSchedule.assigned_to == identity.user_id,
                CommunityMaintenanceSchedule.schedule_status.in_(['Scheduled', 'Completed'])
            ).order_by(CommunityMaintenanceSchedule.schedule_date.desc()).limit(100).all()
        maintenance_records = CommunityMaintenanceRecord.query.order_by(
            CommunityMaintenanceRecord.maintenance_date.desc()).limit(40).all()
    elif dashboard_view == 'catalogs':
        catalog_request_query = CommunityMaintenanceRequest.query.filter(
            CommunityMaintenanceRequest.request_status.in_(['Pending', 'In Progress'])
        )
        if not can_view_student_details:
            catalog_request_query = catalog_request_query.filter(CommunityMaintenanceRequest.student_name.is_(None))
        requests = catalog_request_query.order_by(CommunityMaintenanceRequest.due_date.asc(),
                   CommunityMaintenanceRequest.requested_at.desc()).limit(300).all()

    issues = CommunityIssue.query.order_by(CommunityIssue.reported_at.desc()).limit(100).all() if dashboard_view == 'reports' else []
    audit_logs = CommunityAuditLog.query.order_by(CommunityAuditLog.created_at.desc()).limit(50).all() if dashboard_view == 'reports' else []
    notifications = []
    categories = CommunityEquipmentCategory.query.order_by(CommunityEquipmentCategory.category_name).all() if dashboard_view in {'inventory', 'catalogs'} else []
    laboratories = CommunityLaboratory.query.order_by(CommunityLaboratory.laboratory_name).all() if dashboard_view in {'inventory', 'catalogs'} else []
    statuses = CommunityEquipmentStatus.query.order_by(CommunityEquipmentStatus.status_id).all() if dashboard_view in {'inventory', 'catalogs'} else []
    conditions = CommunityEquipmentCondition.query.order_by(CommunityEquipmentCondition.condition_id).all() if dashboard_view in {'inventory', 'catalogs', 'maintenance'} else []
    priorities = CommunityMaintenancePriority.query.order_by(CommunityMaintenancePriority.severity_level).all() if dashboard_view in {'maintenance', 'catalogs'} else []
    community_users = CommunityUser.query.order_by(CommunityUser.first_name, CommunityUser.last_name).all() if dashboard_view == 'users' else []
    history = CommunityEquipmentStatusHistory.query.order_by(
        CommunityEquipmentStatusHistory.changed_at.desc()).limit(50).all() if dashboard_view == 'reports' else []
    scan_submissions = (
        CommunityEquipmentScanSubmission.query.order_by(
            CommunityEquipmentScanSubmission.submitted_at.desc()).limit(200).all()
        if dashboard_view == 'reports' and can_view_student_details else []
    )
    return render_template('community_equipment.html', equipment=equipment,
        categories=categories, laboratories=laboratories, statuses=statuses, conditions=conditions, priorities=priorities,
        pending_borrowings=pending_borrowings, active_borrowings=active_borrowings,
        maintenance_requests=requests, schedules=schedules, issues=issues,
        maintenance_status_filter=request.args.get('status', ''),
        maintenance_from_date=request.args.get('from_date', ''), maintenance_to_date=request.args.get('to_date', ''),
        borrowing_history=borrowing_history, return_inspections=return_inspections,
        community_users=community_users, maintenance_records=maintenance_records,
        technicians=technicians,
        notifications=notifications, audit_logs=audit_logs,
        history=history, scan_submissions=scan_submissions,
        equipment_status=equipment_status, is_manager=True, role=current_user.role,
        dashboard_view=dashboard_view, dashboard_tabs=dashboard_tabs,
        borrower_search=borrower_search, now=datetime.now(),
        equipment_total=equipment_total, equipment_page=equipment_page,
        maintenance_total=maintenance_total,
        can_view_student_details=can_view_student_details)


@app.route('/dashboard')
@login_required
def role_dashboard():
    if not (current_user.is_management or current_user.can_manage_equipment or current_user.can_borrow_equipment):
        return redirect(url_for('index'))

    identity = ensure_community_user(current_user._get_current_object())
    role = current_user.role or 'student'
    equipment_count = CommunityEquipment.query.count()
    status_by_equipment = community_latest_equipment_statuses()
    available_count = sum(status == 'Available' for status in status_by_equipment.values())
    borrowed_count = sum(status == 'Borrowed' for status in status_by_equipment.values())
    attention_count = max(0, equipment_count - available_count - borrowed_count)

    pending_count = CommunityBorrowing.query.filter_by(borrowing_status='Pending').count()
    issue_count_query = CommunityIssue.query
    if current_user.can_borrow_equipment and not current_user.can_manage_equipment:
        issue_count_query = issue_count_query.filter_by(reported_by=identity.user_id)
    recent_issues = issue_count_query.order_by(CommunityIssue.reported_at.desc()).limit(5).all()
    issue_count = issue_count_query.count()
    my_borrowing_count = CommunityBorrowing.query.filter_by(borrower_id=identity.user_id).count()
    unread_count = CommunityNotification.query.filter_by(user_id=identity.user_id, read_at=None).count()

    role_titles = {
        'administrator': 'Administrator dashboard', 'dean': 'Asset Head dashboard',
        'it_technician': 'IT Technician dashboard',
        'laboratory_custodian': 'Laboratory Custodian dashboard',
        'instructor': 'Instructor dashboard', 'student': 'Student dashboard'
    }
    if current_user.is_management:
        cards = [
            {'title': 'Borrow approvals', 'description': f'{pending_count} requests waiting for review.', 'url': url_for('equipment_dashboard', view='approvals'), 'action': 'Review requests'},
            {'title': 'Equipment and inventory', 'description': f'{equipment_count} registered items · {available_count} available.', 'url': url_for('equipment_dashboard', view='inventory'), 'action': 'Open inventory'},
            {'title': 'Issue reports', 'description': f'{issue_count} reports in the queue.', 'url': url_for('equipment_dashboard', view='reports'), 'action': 'Review reports'},
            {'title': 'Catalogs and settings', 'description': 'Manage equipment categories, locations, and status options.', 'url': url_for('equipment_dashboard', view='catalogs'), 'action': 'Open catalogs'},
            {'title': 'Equipment report', 'description': 'Download the current inventory summary.', 'url': url_for('download_equipment_report'), 'action': 'Download CSV'}
        ]
        if can_view_student_maintenance(current_user._get_current_object()):
            cards.insert(3, {'title': 'Maintenance', 'description': 'Review student equipment problems and maintenance requests.', 'url': url_for('equipment_dashboard', view='maintenance'), 'action': 'Open maintenance'})
        if current_user.is_admin:
            cards.append({'title': 'User access', 'description': 'Review staff and student roles and account status.', 'url': url_for('equipment_dashboard', view='users'), 'action': 'Manage access'})
        if current_user.is_dean or current_user.is_admin:
            cards.append({'title': 'Campus PC monitoring', 'description': 'View registered PCs and available remote actions.', 'url': url_for('dean_dashboard'), 'action': 'Open PC monitor'})
            cards.append({'title': 'Asset Head Analytics', 'description': 'Review equipment borrowing records and laboratory activity.', 'url': url_for('dean_analytics'), 'action': 'View analytics'})
    elif role == 'instructor':
        instructor_identity = identity
        owned_item_count = CommunityEquipment.query.filter_by(owner_user_id=instructor_identity.user_id).count()
        instructor_pending_count = CommunityBorrowing.query.join(CommunityBorrowingItem).join(
            CommunityEquipment, CommunityEquipment.equipment_id == CommunityBorrowingItem.equipment_id
        ).filter(CommunityEquipment.owner_user_id == instructor_identity.user_id,
                 CommunityBorrowing.borrowing_status == 'Pending').distinct().count()
        cards = [
            {'title': 'My lending items', 'description': f'{owned_item_count} items registered to you.', 'url': url_for('borrower_dashboard', view='instructor_items'), 'action': 'Manage my items'},
            {'title': 'Requests for my items', 'description': f'{instructor_pending_count} requests waiting for your approval.', 'url': url_for('borrower_dashboard', view='instructor_requests'), 'action': 'Review requests'},
            {'title': 'Equipment catalog', 'description': f'{available_count} items are available to borrow.', 'url': url_for('borrower_dashboard', view='equipment'), 'action': 'Browse equipment'},
            {'title': 'My borrowing requests', 'description': f'{my_borrowing_count} requests or loans on record.', 'url': url_for('borrower_dashboard', view='borrowings'), 'action': 'View my requests'}
        ]
    else:
        cards = [
            {'title': 'Browse equipment', 'description': f'{available_count} items are available to borrow.', 'url': url_for('borrower_dashboard', view='equipment'), 'action': 'Browse items'},
            {'title': 'My borrowing requests', 'description': f'{my_borrowing_count} requests or loans on record.', 'url': url_for('borrower_dashboard', view='borrowings'), 'action': 'View my requests'},
            {'title': 'Report equipment issue', 'description': 'Tell the equipment team about damage or a problem.', 'url': url_for('borrower_dashboard', view='equipment'), 'action': 'Choose equipment'},
            {'title': 'My issue reports', 'description': f'{issue_count} reports submitted by you.', 'url': url_for('borrower_dashboard', view='reports'), 'action': 'View reports'}
        ]

    now = datetime.now()
    active_borrowing_statuses = ('Borrowed', 'Return Requested', 'Overdue')
    borrowed_items_query = CommunityBorrowingItem.query.join(
        CommunityBorrowing, CommunityBorrowing.borrowing_id == CommunityBorrowingItem.borrowing_id
    ).filter(CommunityBorrowing.borrowing_status.in_(active_borrowing_statuses))
    overdue_items_query = CommunityBorrowingItem.query.join(
        CommunityBorrowing, CommunityBorrowing.borrowing_id == CommunityBorrowingItem.borrowing_id
    ).filter(
        CommunityBorrowing.borrowing_status.in_(active_borrowing_statuses),
        CommunityBorrowing.expected_return_date < now,
    )
    if not current_user.can_manage_equipment:
        borrowed_items_query = borrowed_items_query.filter(CommunityBorrowing.borrower_id == identity.user_id)
        overdue_items_query = overdue_items_query.filter(CommunityBorrowing.borrower_id == identity.user_id)
    dashboard_borrowed_count = borrowed_items_query.count()
    dashboard_overdue_count = overdue_items_query.count()

    if current_user.is_management:
        dashboard_pending_count = pending_count
        pending_attention_url = url_for('equipment_dashboard', view='approvals')
        pending_attention_label = 'Review borrowing approvals'
    elif role == 'instructor':
        dashboard_pending_count = CommunityBorrowing.query.join(CommunityBorrowingItem).join(
            CommunityEquipment, CommunityEquipment.equipment_id == CommunityBorrowingItem.equipment_id
        ).filter(
            CommunityEquipment.owner_user_id == identity.user_id,
            CommunityBorrowing.borrowing_status == 'Pending',
        ).distinct().count()
        pending_attention_url = url_for('borrower_dashboard', view='instructor_requests')
        pending_attention_label = 'Review requests for your items'
    else:
        dashboard_pending_count = 0
        pending_attention_url = None
        pending_attention_label = None

    can_view_student_details = can_view_student_maintenance(current_user._get_current_object())
    open_maintenance_count = None
    new_maintenance_count = None
    if can_view_student_details:
        open_maintenance_count = CommunityMaintenanceRequest.query.filter(
            CommunityMaintenanceRequest.request_status.in_(['Pending', 'In Progress'])
        ).count()
        new_maintenance_count = CommunityMaintenanceRequest.query.filter_by(is_new=True).count()

    can_view_pc_status = bool(current_user.is_admin or current_user.is_dean)
    pcs_online_count = None
    if can_view_pc_status:
        pcs_online_count = sum(is_pc_online(pc, now) for pc in PC.query.all())

    summary_metrics = [
        {'label': 'Total equipment', 'value': equipment_count, 'note': 'Registered equipment', 'icon': 'fa-boxes-stacked'},
        {'label': 'Available', 'value': available_count, 'note': 'Current equipment status', 'icon': 'fa-circle-check', 'tone': 'success'},
        {'label': 'Borrowed', 'value': dashboard_borrowed_count, 'note': 'Active loans' if current_user.can_manage_equipment else 'Your active loans', 'icon': 'fa-right-left', 'tone': 'teal'},
        {'label': 'Overdue', 'value': dashboard_overdue_count, 'note': 'Past the expected return date', 'icon': 'fa-clock', 'tone': 'danger'},
    ]
    if open_maintenance_count is not None:
        summary_metrics.append({'label': 'Open maintenance', 'value': open_maintenance_count, 'note': 'Pending or in progress', 'icon': 'fa-screwdriver-wrench', 'tone': 'warning', 'url': url_for('equipment_dashboard', view='maintenance')})
    if pcs_online_count is not None:
        summary_metrics.append({'label': 'PCs online', 'value': pcs_online_count, 'note': 'Agent seen in the last 45 seconds', 'icon': 'fa-desktop', 'tone': 'success', 'url': url_for('dean_dashboard')})

    status_counts = {}
    for status_name in status_by_equipment.values():
        status_counts[status_name] = status_counts.get(status_name, 0) + 1
    known_statuses = {'Available', 'Borrowed', 'Under Maintenance'}
    status_chart = [
        {'label': 'Available', 'value': status_counts.get('Available', 0), 'tone': 'success'},
        {'label': 'Borrowed', 'value': status_counts.get('Borrowed', 0), 'tone': 'teal'},
        {'label': 'Under maintenance', 'value': status_counts.get('Under Maintenance', 0), 'tone': 'danger'},
    ]
    other_recorded = sum(value for name, value in status_counts.items() if name not in known_statuses)
    if other_recorded:
        status_chart.append({'label': 'Other recorded status', 'value': other_recorded, 'tone': 'neutral'})
    unrecorded_status = max(0, equipment_count - len(status_by_equipment))
    if unrecorded_status:
        status_chart.append({'label': 'No status recorded', 'value': unrecorded_status, 'tone': 'neutral'})
    status_chart_max = max([row['value'] for row in status_chart] or [0]) or 1

    dashboard_activity = []
    recent_borrowings_query = CommunityBorrowing.query
    if not current_user.can_manage_equipment:
        recent_borrowings_query = recent_borrowings_query.filter_by(borrower_id=identity.user_id)
    recent_dashboard_borrowings = recent_borrowings_query.order_by(
        CommunityBorrowing.borrow_date.desc()).limit(8).all()
    for borrowing in recent_dashboard_borrowings:
        item_codes = ', '.join(line.equipment.equipment_code for line in borrowing.items if line.equipment) or 'No equipment listed'
        dashboard_activity.append({
            'type': 'Borrowing', 'detail': f'{item_codes} · request #{borrowing.borrowing_id}',
            'status': borrowing.borrowing_status,
            'tone': 'danger' if borrowing.borrowing_status == 'Overdue' else ('warning' if borrowing.borrowing_status in {'Pending', 'Return Requested'} else 'neutral'),
            'timestamp': borrowing.borrow_date,
        })
    for issue in recent_issues:
        dashboard_activity.append({
            'type': 'Issue report', 'detail': f'{issue.equipment.equipment_code} · {issue.issue_title}',
            'status': 'Reported', 'tone': 'teal', 'timestamp': issue.reported_at,
        })
    if can_view_student_details:
        for maintenance_request in CommunityMaintenanceRequest.query.order_by(
                CommunityMaintenanceRequest.requested_at.desc()).limit(8).all():
            dashboard_activity.append({
                'type': 'Maintenance request',
                'detail': f'{maintenance_request.equipment.equipment_code} · request MR-{maintenance_request.request_id:06d}',
                'status': maintenance_request.request_status,
                'tone': 'success' if maintenance_request.request_status == 'Resolved' else ('warning' if maintenance_request.request_status == 'Pending' else 'teal'),
                'timestamp': maintenance_request.requested_at,
            })
    dashboard_activity.sort(key=lambda row: row['timestamp'], reverse=True)
    dashboard_activity = dashboard_activity[:10]

    needs_attention = []
    if dashboard_pending_count:
        needs_attention.append({
            'label': 'Pending approvals', 'count': dashboard_pending_count,
            'detail': 'Requests are waiting for review.', 'url': pending_attention_url,
            'action': pending_attention_label, 'tone': 'warning',
        })
    if dashboard_overdue_count:
        needs_attention.append({
            'label': 'Overdue items', 'count': dashboard_overdue_count,
            'detail': 'Items passed their expected return date.',
            'url': url_for('equipment_dashboard', view='approvals') if current_user.can_manage_equipment else url_for('borrower_dashboard', view='borrowings'),
            'action': 'Review overdue items', 'tone': 'danger',
        })
    if new_maintenance_count:
        needs_attention.append({
            'label': 'New maintenance requests', 'count': new_maintenance_count,
            'detail': 'New QR reports are waiting for staff review.',
            'url': url_for('equipment_dashboard', view='maintenance'),
            'action': 'Open Maintenance', 'tone': 'teal',
        })

    return render_template('role_dashboard.html',
        dashboard_title=role_titles.get(role, 'Equipment dashboard'),
        dashboard_role=('Asset Head' if role == 'dean' else role.replace('_', ' ').title()), cards=cards,
        equipment_count=equipment_count, available_count=available_count,
        attention_count=attention_count, pending_count=pending_count,
        issue_count=issue_count, my_borrowing_count=my_borrowing_count,
        unread_count=unread_count, recent_issues=recent_issues,
        is_management=current_user.is_management,
        is_admin=current_user.is_admin,
        public_tunnel=get_public_tunnel_snapshot() if current_user.is_admin else None,
        can_manage_equipment=current_user.can_manage_equipment,
        summary_metrics=summary_metrics, needs_attention=needs_attention,
        dashboard_activity=dashboard_activity, status_chart=status_chart,
        status_chart_max=status_chart_max,
        can_view_student_details=can_view_student_details,
        can_view_pc_status=can_view_pc_status)


@app.route('/borrower')
@login_required
def borrower_dashboard():
    if not current_user.can_borrow_equipment:
        return redirect(url_for('index'))
    dashboard_tabs = [
        {'key': 'equipment', 'label': 'Equipment'},
        {'key': 'borrowings', 'label': 'My borrowing'},
        {'key': 'reports', 'label': 'My reports'},
        {'key': 'notifications', 'label': 'Notifications'}
    ]
    instructor_mode = current_user.role == 'instructor'
    if instructor_mode:
        dashboard_tabs.extend([
            {'key': 'instructor_items', 'label': 'My lending items'},
            {'key': 'instructor_requests', 'label': 'Requests for my items'}
        ])
    allowed_views = {tab['key'] for tab in dashboard_tabs}
    dashboard_view = request.args.get('view', 'equipment')
    if dashboard_view not in allowed_views:
        dashboard_view = 'equipment'
    identity = ensure_community_user(current_user._get_current_object())
    # Only the latest status event determines whether an asset can be requested.
    visible_equipment = borrower_visible_equipment_query()
    equipment_total = (visible_equipment.filter(CommunityEquipment.owner_user_id == identity.user_id).count()
                       if instructor_mode and dashboard_view == 'instructor_items'
                       else visible_equipment.count())
    equipment_page = None
    catalog_items = []
    if dashboard_view == 'equipment':
        equipment_page = visible_equipment.order_by(CommunityEquipment.equipment_name).paginate(
            page=max(1, request.args.get('page', 1, type=int)), per_page=24, error_out=False)
        catalog_items = equipment_page.items
    elif instructor_mode and dashboard_view == 'instructor_items':
        equipment_page = visible_equipment.filter(CommunityEquipment.owner_user_id == identity.user_id).order_by(
            CommunityEquipment.equipment_name).paginate(
                page=max(1, request.args.get('page', 1, type=int)), per_page=24, error_out=False)
        catalog_items = equipment_page.items
    equipment_status = community_latest_equipment_statuses(
        [item.equipment_id for item in catalog_items] if catalog_items else [])
    borrowing_query = CommunityBorrowing.query.filter_by(borrower_id=identity.user_id)
    my_borrowing_total = borrowing_query.count()
    borrowings = borrowing_query.order_by(CommunityBorrowing.borrow_date.desc()).all() if dashboard_view == 'borrowings' else []
    owner_borrowings_query = CommunityBorrowing.query.join(CommunityBorrowingItem).join(
        CommunityEquipment, CommunityEquipment.equipment_id == CommunityBorrowingItem.equipment_id
    ).filter(CommunityEquipment.owner_user_id == identity.user_id).distinct()
    pending_borrowings = owner_borrowings_query.filter(CommunityBorrowing.borrowing_status == 'Pending').order_by(
        CommunityBorrowing.borrow_date.desc()).all() if instructor_mode and dashboard_view == 'instructor_requests' else []
    active_borrowings = owner_borrowings_query.filter(
        CommunityBorrowing.borrowing_status.in_(['Borrowed', 'Return Requested', 'Overdue'])
    ).order_by(CommunityBorrowing.expected_return_date).all() if instructor_mode and dashboard_view == 'instructor_requests' else []
    issues_query = CommunityIssue.query.filter_by(reported_by=identity.user_id)
    my_issue_total = issues_query.count()
    my_issues = issues_query.order_by(CommunityIssue.reported_at.desc()).limit(50).all() if dashboard_view == 'reports' else []
    notifications = CommunityNotification.query.filter_by(user_id=identity.user_id).order_by(
        CommunityNotification.created_at.desc()).limit(20).all() if dashboard_view == 'notifications' else []
    return render_template('community_equipment.html', equipment=catalog_items,
        categories=[], laboratories=[], statuses=[], priorities=[],
        maintenance_requests=[], schedules=[], issues=my_issues, maintenance_records=[], notifications=notifications, audit_logs=[], history=[],
        my_borrowings=borrowings, borrowing_history=[], return_inspections=[], community_users=[],
        equipment_status=equipment_status, is_manager=False, role=current_user.role,
        borrower_search='', now=datetime.now(),
        instructor_mode=instructor_mode, pending_borrowings=pending_borrowings,
        active_borrowings=active_borrowings,
        instructor_identity_id=identity.user_id,
        dashboard_view=dashboard_view, dashboard_tabs=dashboard_tabs,
        equipment_total=equipment_total, equipment_page=equipment_page,
        my_borrowing_total=my_borrowing_total, my_issue_total=my_issue_total)


def community_item_available(item):
    latest = CommunityEquipmentStatusHistory.query.filter_by(equipment_id=item.equipment_id).order_by(
        CommunityEquipmentStatusHistory.changed_at.desc(), CommunityEquipmentStatusHistory.status_history_id.desc()).first()
    return bool(latest and latest.status.status_name == 'Available')


def community_item_retired(item):
    latest = CommunityEquipmentStatusHistory.query.filter_by(equipment_id=item.equipment_id).order_by(
        CommunityEquipmentStatusHistory.changed_at.desc(),
        CommunityEquipmentStatusHistory.status_history_id.desc()).first()
    return bool(latest and latest.status.status_name == 'Retired')


def borrower_visible_equipment_query():
    """Equipment available to borrower-facing pages; retired assets stay staff-only."""
    latest_history = db.session.query(
        CommunityEquipmentStatusHistory.equipment_id.label('equipment_id'),
        db.func.max(CommunityEquipmentStatusHistory.status_history_id).label('status_history_id'),
    ).group_by(CommunityEquipmentStatusHistory.equipment_id).subquery()
    latest_status = db.session.query(
        CommunityEquipmentStatusHistory.equipment_id.label('equipment_id'),
        CommunityEquipmentStatus.status_name.label('status_name'),
    ).join(latest_history,
        CommunityEquipmentStatusHistory.status_history_id == latest_history.c.status_history_id
    ).join(CommunityEquipmentStatus,
        CommunityEquipmentStatus.status_id == CommunityEquipmentStatusHistory.status_id
    ).subquery()
    return CommunityEquipment.query.outerjoin(
        latest_status, latest_status.c.equipment_id == CommunityEquipment.equipment_id
    ).filter(db.or_(latest_status.c.status_name.is_(None), latest_status.c.status_name != 'Retired'))


@app.route('/community/equipment', methods=['POST'])
@login_required
def community_add_equipment():
    if current_user.role != 'laboratory_custodian':
        abort(403, description="You don't have permission to add equipment.")
    if not current_staff_or_redirect():
        abort(403, description="You don't have permission to register equipment.")
    code = str(request.form.get('equipment_code', '')).strip().upper()
    name = str(request.form.get('equipment_name', '')).strip()
    category_name = str(request.form.get('category', '')).strip() or 'General Equipment'
    lab_name = str(request.form.get('laboratory', '')).strip() or 'General Storage'
    if not code or not name:
        flash('Equipment code and name are required.', 'error')
        return redirect(url_for('equipment_dashboard'))
    if CommunityEquipment.query.filter_by(equipment_code=code).first():
        flash('That equipment code is already registered.', 'error')
        return redirect(url_for('equipment_dashboard'))
    initial_status_name = str(request.form.get('initial_status', 'Available')).strip() or 'Available'
    initial_status = CommunityEquipmentStatus.query.filter_by(status_name=initial_status_name).first()
    if initial_status is None:
        flash('Choose an initial condition/status configured by IT management.', 'error')
        return redirect(url_for('equipment_dashboard'))
    condition_name = str(request.form.get('condition_status', '')).strip()
    condition = CommunityEquipmentCondition.query.filter_by(condition_name=condition_name).first()
    if condition is None:
        flash('Choose an item condition configured by IT management.', 'error')
        return redirect(url_for('equipment_dashboard'))
    serial_number = str(request.form.get('serial_number', '')).strip() or None
    if serial_number and CommunityEquipment.query.filter_by(serial_number=serial_number).first():
        flash('That serial number is already registered.', 'error')
        return redirect(url_for('equipment_dashboard'))
    category = CommunityEquipmentCategory.query.filter_by(category_name=category_name).first()
    if category is None:
        category = CommunityEquipmentCategory(category_name=category_name)
        db.session.add(category)
        db.session.flush()
    laboratory = CommunityLaboratory.query.filter_by(laboratory_name=lab_name).first()
    if laboratory is None:
        laboratory = CommunityLaboratory(laboratory_name=lab_name)
        db.session.add(laboratory)
        db.session.flush()
    try:
        acquired = datetime.strptime(request.form.get('acquisition_date', ''), '%Y-%m-%d').date() or None
    except ValueError:
        acquired = None
    try:
        cost = float(request.form.get('acquisition_cost', '') or 0) or None
        if cost is not None and cost < 0: raise ValueError()
    except ValueError:
        flash('Acquisition cost must be zero or greater.', 'error')
        return redirect(url_for('equipment_dashboard'))
    item = CommunityEquipment(laboratory_id=laboratory.laboratory_id, category_id=category.category_id,
        equipment_code=code, equipment_name=name,
        brand=str(request.form.get('brand', '')).strip() or None,
        model=str(request.form.get('model', '')).strip() or None,
        serial_number=serial_number,
        acquisition_date=acquired, acquisition_cost=cost,
        description=str(request.form.get('description', '')).strip() or None,
        condition_status=condition.condition_name)
    db.session.add(item)
    db.session.flush()
    community_audit('Registered equipment', 'equipment', item.equipment_id, new_value=code)
    change_community_equipment_status(item, initial_status.status_name,
        current_user._get_current_object(), 'Initial registration')
    db.session.add(CommunityEquipmentQRCode(equipment_id=item.equipment_id,
        qr_value=equipment_qr_value(item)))
    db.session.commit()
    flash('Equipment and initial status history saved.', 'success')
    return redirect(url_for('community_equipment_qr', equipment_id=item.equipment_id))


@app.route('/community/catalog/<catalog_type>', methods=['POST'])
@login_required
def community_save_catalog(catalog_type):
    if not current_user.can_manage_equipment:
        return redirect(url_for('index'))
    catalogs = {
        'category': (CommunityEquipmentCategory, 'category_id', 'category_name'),
        'laboratory': (CommunityLaboratory, 'laboratory_id', 'laboratory_name'),
        'status': (CommunityEquipmentStatus, 'status_id', 'status_name'),
        'condition': (CommunityEquipmentCondition, 'condition_id', 'condition_name'),
        'priority': (CommunityMaintenancePriority, 'priority_id', 'priority_name')
    }
    spec = catalogs.get(catalog_type)
    if not spec:
        return redirect(url_for('equipment_dashboard'))
    model, id_field, name_field = spec
    name = str(request.form.get('name', '')).strip()
    record_id = request.form.get('record_id', type=int)
    record = db.session.get(model, record_id) if record_id else None
    if record_id and not record:
        flash('Catalog entry was not found.', 'error')
        return redirect(url_for('equipment_dashboard'))
    if not record and not name:
        flash('A name is required for a new catalog entry.', 'error')
        return redirect(url_for('equipment_dashboard'))
    other = model.query.filter(getattr(model, name_field) == name).first() if name else None
    if other and other is not record:
        flash('That catalog name already exists.', 'error')
        return redirect(url_for('equipment_dashboard'))
    if record is None:
        if catalog_type == 'category': record = CommunityEquipmentCategory(category_name=name)
        elif catalog_type == 'laboratory': record = CommunityLaboratory(laboratory_name=name)
        elif catalog_type == 'status': record = CommunityEquipmentStatus(status_name=name)
        elif catalog_type == 'condition': record = CommunityEquipmentCondition(condition_name=name)
        else:
            severity = request.form.get('severity_level', type=int)
            if not severity or severity < 1 or CommunityMaintenancePriority.query.filter_by(severity_level=severity).first():
                flash('Priority severity must be a unique positive number.', 'error')
                return redirect(url_for('equipment_dashboard'))
            record = CommunityMaintenancePriority(priority_name=name, severity_level=severity)
        db.session.add(record)
    elif catalog_type == 'status' and name != record.status_name and record.status_name in {
            'Available', 'Borrowed', 'Under Maintenance', 'Retired', 'Lost'}:
        flash('The core workflow status names cannot be changed.', 'error')
        return redirect(url_for('equipment_dashboard'))
    elif catalog_type == 'condition' and name and name != record.condition_name:
        CommunityEquipment.query.filter_by(condition_status=record.condition_name).update(
            {'condition_status': name}, synchronize_session=False)
        record.condition_name = name
    elif name:
        setattr(record, name_field, name)
    if catalog_type == 'laboratory':
        record.location = str(request.form.get('location', '')).strip() or None
    elif catalog_type == 'priority':
        severity = request.form.get('severity_level', type=int)
        if severity:
            duplicate_query = CommunityMaintenancePriority.query.filter_by(severity_level=severity)
            if record.priority_id:
                duplicate_query = duplicate_query.filter(CommunityMaintenancePriority.priority_id != record.priority_id)
            duplicate = duplicate_query.first()
            if duplicate:
                flash('Priority severity must be unique.', 'error')
                return redirect(url_for('equipment_dashboard'))
            record.severity_level = severity
    if catalog_type in {'category', 'laboratory', 'status', 'condition', 'priority'}:
        record.description = str(request.form.get('description', '')).strip() or None
    db.session.flush()
    community_audit('Saved equipment catalog entry', model.__tablename__, getattr(record, id_field), new_value=name or getattr(record, name_field))
    db.session.commit()
    flash('Catalog entry saved.', 'success')
    return redirect(url_for('equipment_dashboard'))


@app.route('/community/equipment/<int:equipment_id>/edit', methods=['POST'])
@login_required
def community_edit_equipment(equipment_id):
    if not current_user.can_manage_equipment:
        return redirect(url_for('index'))
    item = db.session.get(CommunityEquipment, equipment_id)
    if not item:
        flash('Equipment was not found.', 'error')
        return redirect(url_for('equipment_dashboard'))
    code = str(request.form.get('equipment_code', '')).strip().upper()
    name = str(request.form.get('equipment_name', '')).strip()
    serial = str(request.form.get('serial_number', '')).strip() or None
    if not code or not name:
        flash('Equipment code and name are required.', 'error')
        return redirect(url_for('equipment_dashboard'))
    condition_status = str(request.form.get('condition_status', '')).strip()
    condition = CommunityEquipmentCondition.query.filter_by(condition_name=condition_status).first()
    if condition is None:
        flash('Choose an item condition configured by IT management.', 'error')
        return redirect(url_for('equipment_dashboard'))
    if CommunityEquipment.query.filter(CommunityEquipment.equipment_code == code,
            CommunityEquipment.equipment_id != item.equipment_id).first():
        flash('That equipment code is already in use.', 'error')
        return redirect(url_for('equipment_dashboard'))
    if serial and CommunityEquipment.query.filter(CommunityEquipment.serial_number == serial,
            CommunityEquipment.equipment_id != item.equipment_id).first():
        flash('That serial number is already in use.', 'error')
        return redirect(url_for('equipment_dashboard'))
    category_name = str(request.form.get('category', '')).strip() or 'General Equipment'
    category = CommunityEquipmentCategory.query.filter_by(category_name=category_name).first()
    if not category:
        category = CommunityEquipmentCategory(category_name=category_name)
        db.session.add(category)
        db.session.flush()
    lab_name = str(request.form.get('laboratory', '')).strip() or 'General Storage'
    laboratory = CommunityLaboratory.query.filter_by(laboratory_name=lab_name).first()
    if not laboratory:
        laboratory = CommunityLaboratory(laboratory_name=lab_name)
        db.session.add(laboratory)
        db.session.flush()
    try:
        acquired = datetime.strptime(request.form.get('acquisition_date', ''), '%Y-%m-%d').date()
    except ValueError:
        acquired = None
    try:
        cost = float(request.form.get('acquisition_cost', '') or 0) or None
        if cost is not None and cost < 0: raise ValueError()
    except ValueError:
        flash('Acquisition cost must be zero or greater.', 'error')
        return redirect(url_for('equipment_dashboard'))
    old_value = json.dumps({'code': item.equipment_code, 'name': item.equipment_name,
        'category': item.category.category_name, 'laboratory': item.laboratory.laboratory_name,
        'serial_number': item.serial_number, 'condition_status': item.condition_status,
        'description': item.description}, ensure_ascii=False)
    item.equipment_code, item.equipment_name = code, name
    item.category_id, item.laboratory_id = category.category_id, laboratory.laboratory_id
    item.brand = str(request.form.get('brand', '')).strip() or None
    item.model = str(request.form.get('model', '')).strip() or None
    item.serial_number, item.acquisition_date, item.acquisition_cost = serial, acquired, cost
    item.condition_status = condition.condition_name
    item.description = str(request.form.get('description', '')).strip() or None
    new_value = json.dumps({'code': code, 'name': name, 'category': category_name,
        'laboratory': lab_name, 'serial_number': serial, 'condition_status': condition.condition_name,
        'description': item.description}, ensure_ascii=False)
    community_audit('Updated equipment details', 'equipment', item.equipment_id,
        old_value=old_value, new_value=new_value)
    db.session.commit()
    flash('Equipment details updated.', 'success')
    return redirect(url_for('equipment_dashboard'))


@app.route('/instructor/equipment', methods=['POST'])
@login_required
def instructor_add_equipment():
    if current_user.role != 'instructor':
        return redirect(url_for('index'))
    item, message = register_instructor_equipment(current_user._get_current_object(), request.form)
    if item is None:
        flash(message, 'error')
        return redirect(url_for('borrower_dashboard', view='instructor_items'))
    flash('Your item is listed in the borrowing catalog and assigned to your instructor account.', 'success')
    return redirect(url_for('community_equipment_qr', equipment_id=item.equipment_id))


@app.route('/community/borrow/<int:equipment_id>', methods=['POST'])
@login_required
def community_borrow_request(equipment_id):
    if not current_user.can_borrow_equipment:
        return redirect(url_for('index'))
    borrowing, message = create_borrow_request(current_user._get_current_object(), equipment_id, request.form)
    if borrowing is None:
        flash(message, 'error')
        return redirect(url_for('borrower_dashboard'))
    flash('Borrow request sent for approval.', 'success')
    return redirect(url_for('borrower_dashboard'))


@app.route('/community/borrowing/<int:borrowing_id>/review', methods=['POST'])
@login_required
def community_review_borrowing(borrowing_id):
    borrowing = db.session.get(CommunityBorrowing, borrowing_id)
    decision = str(request.form.get('decision', '')).strip().lower()
    outcome, message = review_borrowing_request(
        borrowing, decision, current_user._get_current_object(), request.form.get('reason'))
    if outcome in {'invalid', 'forbidden'}:
        flash(message, 'error')
        return redirect(url_for('equipment_dashboard' if current_user.can_manage_equipment else 'borrower_dashboard'))
    flash(message, 'success' if outcome in {'approved', 'declined'} else 'error')
    return redirect(url_for('equipment_dashboard' if current_user.can_manage_equipment else 'borrower_dashboard',
                            **({'view': 'approvals'} if current_user.can_manage_equipment else {'view': 'instructor_requests'})))


@app.route('/community/return/<int:borrowing_item_id>', methods=['POST'])
@login_required
def community_inspect_return(borrowing_item_id):
    if not current_user.is_management:
        return redirect(url_for('index'))
    line = db.session.get(CommunityBorrowingItem, borrowing_item_id)
    condition = str(request.form.get('condition_status', '')).strip()
    if not line or line.borrowing.borrowing_status != 'Return Requested' or condition not in {'Good', 'Fair', 'Damaged', 'Poor'}:
        flash('The borrower must submit a return request before staff can check in the item.', 'error')
        return redirect(url_for('equipment_dashboard'))
    identity = ensure_community_user(current_user._get_current_object())
    remarks = str(request.form.get('remarks', '')).strip() or None
    db.session.add(CommunityReturnInspection(borrowing_item_id=line.borrowing_item_id,
        inspected_by=identity.user_id, condition_status=condition, remarks=remarks))
    db.session.flush()
    # Condition and operational status are separate fields, but both must
    # reflect the inspection so the next equipment view cannot show stale
    # "Good" after a Poor/Damaged return.
    line.equipment.condition_status = condition
    next_status = 'Available' if condition in {'Good', 'Fair'} else 'Under Maintenance'
    change_community_equipment_status(line.equipment, next_status, current_user._get_current_object(), f'Returned {condition.lower()}: {remarks or "inspection complete"}')
    if all(borrowing_line.inspections for borrowing_line in line.borrowing.items):
        line.borrowing.actual_return_date = datetime.now()
        line.borrowing.borrowing_status = 'Returned'
    community_notify(line.borrowing.borrower_id, 'Equipment return recorded', f'{line.equipment.equipment_code} was checked in as {condition}.', reference_type='borrowings', reference_id=line.borrowing.borrowing_id)
    community_audit('Inspected equipment return', 'return_inspections', line.borrowing_item_id,
        new_value=f'{condition} - {community_borrowing_summary(line.borrowing)}')
    db.session.commit()
    flash('Return inspection saved and equipment status history updated.', 'success')
    return redirect(url_for('equipment_dashboard'))


@app.route('/community/return-request/<int:borrowing_item_id>', methods=['POST'])
@login_required
def community_borrower_return_request(borrowing_item_id):
    line = db.session.get(CommunityBorrowingItem, borrowing_item_id)
    identity = ensure_community_user(current_user._get_current_object())
    if not current_user.can_borrow_equipment or not line or line.borrowing.borrower_id != identity.user_id or line.borrowing.borrowing_status not in {'Borrowed', 'Overdue'}:
        flash('An active borrowing record could not be found.', 'error')
        return redirect(url_for('borrower_dashboard'))
    line.borrowing.borrowing_status = 'Return Requested'
    for manager_role in CommunityRole.query.filter(CommunityRole.role_name.in_(['administrator','dean','it_technician','laboratory_custodian'])).all():
        for manager in CommunityUser.query.filter_by(role_id=manager_role.role_id, account_status='Active').all():
            community_notify(manager.user_id, 'Equipment return needs inspection',
                f'{line.equipment.equipment_code} has been returned by {identity.first_name} {identity.last_name} and needs a condition inspection.',
                reference_type='borrowings', reference_id=line.borrowing.borrowing_id)
    community_audit('Requested return inspection', 'borrowings', line.borrowing.borrowing_id)
    db.session.commit()
    flash('Return request sent. Authorized staff must inspect and check in the equipment.', 'success')
    return redirect(url_for('borrower_dashboard'))


@app.route('/community/equipment/<int:equipment_id>/issue', methods=['POST'])
@login_required
def community_report_issue(equipment_id):
    item = db.session.get(CommunityEquipment, equipment_id)
    if item and current_user.can_borrow_equipment and community_item_retired(item):
        flash('Retired equipment cannot be borrowed or reported.', 'error')
        return redirect(url_for('borrower_dashboard'))
    title = str(request.form.get('issue_title', '')).strip()
    description = str(request.form.get('issue_description', '')).strip()
    if not item or not title or not description:
        flash('Issue title and description are required.', 'error')
        return redirect(url_for('equipment_dashboard' if current_user.can_manage_equipment else 'borrower_dashboard'))
    identity = ensure_community_user(current_user._get_current_object())
    issue = CommunityIssue(equipment_id=item.equipment_id, reported_by=identity.user_id,
        issue_title=title, issue_description=description)
    db.session.add(issue)
    db.session.flush()
    image = request.files.get('issue_image')
    if image and image.filename:
        filename = secure_filename(image.filename)
        extension = os.path.splitext(filename)[1].lower()
        if extension not in {'.png', '.jpg', '.jpeg', '.webp'}:
            db.session.rollback()
            flash('Issue image must be PNG, JPG, or WEBP.', 'error')
            return redirect(url_for('equipment_dashboard' if current_user.can_manage_equipment else 'borrower_dashboard'))
        folder = os.path.join(assets_dir, 'equipment_issues')
        os.makedirs(folder, exist_ok=True)
        saved_name = f'{uuid.uuid4().hex}{extension}'
        image.save(os.path.join(folder, saved_name))
        db.session.add(CommunityIssueImage(issue_id=issue.issue_id, uploaded_by=identity.user_id,
            image_path=f'equipment_issues/{saved_name}'))
    change_community_equipment_status(item, 'Under Maintenance', current_user._get_current_object(), f'Issue reported: {title}')
    community_audit('Reported equipment issue', 'issues', issue.issue_id, new_value=title)
    manager_roles = CommunityRole.query.filter(CommunityRole.role_name.in_(['administrator','dean','it_technician','laboratory_custodian'])).all()
    for manager_role in manager_roles:
        for manager in CommunityUser.query.filter_by(role_id=manager_role.role_id, account_status='Active').all():
            if manager.user_id != identity.user_id:
                community_notify(manager.user_id, 'New equipment issue',
                    f'{item.equipment_code}: {title}', reference_type='issues', reference_id=issue.issue_id)
    db.session.commit()
    flash('Issue report and optional image saved.', 'success')
    return redirect(url_for('equipment_dashboard' if current_user.can_manage_equipment else 'borrower_dashboard'))


@app.route('/community/maintenance/request/<int:equipment_id>', methods=['POST'])
@login_required
def community_request_maintenance(equipment_id):
    if not current_user.can_manage_equipment:
        return redirect(url_for('index'))
    item = db.session.get(CommunityEquipment, equipment_id)
    description = str(request.form.get('request_description', '')).strip()
    priority_id = request.form.get('priority_id', type=int)
    if not item or not description or not db.session.get(CommunityMaintenancePriority, priority_id):
        flash('Equipment, request description, and priority are required.', 'error')
        return redirect(url_for('equipment_dashboard'))
    latest = CommunityEquipmentStatusHistory.query.filter_by(equipment_id=item.equipment_id).order_by(
        CommunityEquipmentStatusHistory.changed_at.desc(),
        CommunityEquipmentStatusHistory.status_history_id.desc()).first()
    if latest and latest.status.status_name == 'Under Maintenance':
        flash('This equipment is already under maintenance.', 'error')
        return redirect(url_for('equipment_dashboard', view='maintenance'))
    open_request = CommunityMaintenanceRequest.query.filter_by(equipment_id=item.equipment_id).filter(
        CommunityMaintenanceRequest.request_status.in_(['Pending', 'In Progress'])).first()
    if open_request:
        flash('This equipment already has an open maintenance request.', 'error')
        return redirect(url_for('equipment_dashboard', view='maintenance'))
    due = None
    try: due = datetime.strptime(request.form.get('due_date', ''), '%Y-%m-%d').date()
    except ValueError: pass
    identity = ensure_community_user(current_user._get_current_object())
    task = CommunityMaintenanceRequest(equipment_id=item.equipment_id, requested_by=identity.user_id,
        priority_id=priority_id, request_description=description, due_date=due)
    db.session.add(task)
    db.session.flush()
    change_community_equipment_status(item, 'Under Maintenance', current_user._get_current_object(), 'Maintenance requested')
    community_audit('Created maintenance request', 'maintenance_requests', task.request_id)
    db.session.commit()
    flash('Maintenance request saved.', 'success')
    return redirect(url_for('equipment_dashboard'))


@app.route('/equipment/maintenance/request/<int:request_id>', methods=['GET', 'POST'])
@login_required
def view_student_maintenance_request(request_id):
    if not can_view_student_maintenance(current_user._get_current_object()):
        abort(403)
    task = db.session.get(CommunityMaintenanceRequest, request_id)
    if not task:
        abort(404)
    if request.method == 'POST':
        require_network_csrf()
        next_status = str(request.form.get('request_status', '')).strip()
        if next_status not in {'Pending', 'In Progress', 'Completed'}:
            abort(400, description='Choose Pending, In Progress, or Completed.')
        task.request_status = next_status
        task.is_new = False
        db.session.commit()
        flash('Maintenance request status updated.', 'success')
        return redirect(url_for('view_student_maintenance_request', request_id=task.request_id))

    return render_template('maintenance_request_detail.html', task=task,
        dashboard_view='maintenance', role=current_user.role,
        conditions=CommunityEquipmentCondition.query.order_by(CommunityEquipmentCondition.condition_id).all(),
        csrf_token=network_csrf_token())


@app.route('/community/maintenance/schedule/<int:equipment_id>', methods=['POST'])
@login_required
def community_schedule_maintenance(equipment_id):
    if not current_user.can_manage_maintenance_schedules:
        abort(403, description='Only laboratory custodians can create maintenance schedules.')
    item = db.session.get(CommunityEquipment, equipment_id)
    try: schedule_date = datetime.strptime(request.form.get('schedule_date', ''), '%Y-%m-%d').date()
    except ValueError: schedule_date = None
    if not item or not schedule_date:
        flash('Equipment and a valid schedule date are required.', 'error')
        return redirect(url_for('equipment_dashboard', view='maintenance'))
    try:
        assigned_to = int(request.form.get('assigned_to', ''))
    except (TypeError, ValueError):
        assigned_to = None
    technician = CommunityUser.query.join(
        CommunityRole, CommunityRole.role_id == CommunityUser.role_id
    ).filter(
        CommunityUser.user_id == assigned_to,
        CommunityUser.account_status == 'Active',
        CommunityRole.role_name == 'it_technician'
    ).first() if assigned_to else None
    if technician is None:
        flash('Assign this schedule to an active IT technician.', 'error')
        return redirect(url_for('equipment_dashboard', view='maintenance'))
    days = request.form.get('frequency_days', type=int)
    task = CommunityMaintenanceSchedule(equipment_id=item.equipment_id,
        assigned_to=technician.user_id,
        maintenance_type=str(request.form.get('maintenance_type', 'Inspection')).strip() or 'Inspection',
        schedule_date=schedule_date, frequency_days=days if days and days > 0 else None,
        description=str(request.form.get('description', '')).strip() or None)
    db.session.add(task)
    community_audit('Scheduled maintenance', 'maintenance_schedules', new_value=item.equipment_code)
    db.session.commit()
    flash('Maintenance schedule created.', 'success')
    return redirect(url_for('equipment_dashboard', view='maintenance'))


@app.route('/community/maintenance/request/<int:request_id>/edit', methods=['POST'])
@login_required
def community_edit_maintenance_request(request_id):
    if not current_user.can_manage_equipment:
        return redirect(url_for('index'))
    task = db.session.get(CommunityMaintenanceRequest, request_id)
    if not task:
        flash('Maintenance request was not found.', 'error')
        return redirect(url_for('equipment_dashboard', view='catalogs'))
    try:
        priority_id = int(request.form.get('priority_id', ''))
        priority = db.session.get(CommunityMaintenancePriority, priority_id)
    except (TypeError, ValueError):
        priority = None
    due_date_value = str(request.form.get('due_date', '')).strip()
    try:
        due_date = datetime.strptime(due_date_value, '%Y-%m-%d').date() if due_date_value else None
    except ValueError:
        flash('Enter a valid maintenance due date.', 'error')
        return redirect(url_for('equipment_dashboard', view='catalogs'))
    if not priority:
        flash('Choose a valid maintenance priority.', 'error')
        return redirect(url_for('equipment_dashboard', view='catalogs'))
    task.priority_id = priority.priority_id
    task.due_date = due_date
    community_audit('Updated maintenance level and due date', 'maintenance_requests', task.request_id,
                    new_value=f'{priority.priority_name}; due {due_date or "not scheduled"}')
    db.session.commit()
    flash('Maintenance plan updated.', 'success')
    return redirect(url_for('equipment_dashboard', view='catalogs'))


@app.route('/community/maintenance/schedule/<int:schedule_id>/complete', methods=['POST'])
@login_required
def community_complete_schedule(schedule_id):
    schedule = db.session.get(CommunityMaintenanceSchedule, schedule_id)
    if not schedule or schedule.schedule_status != 'Scheduled':
        flash('That maintenance schedule is no longer active.', 'error')
        return redirect(url_for('equipment_dashboard', view='maintenance'))
    identity = ensure_community_user(current_user._get_current_object())
    can_complete = current_user.can_manage_maintenance_schedules or (
        current_user.role == 'it_technician' and identity and schedule.assigned_to == identity.user_id
    )
    if not can_complete:
        abort(403, description='Only the assigned technician or a laboratory custodian can complete this schedule.')

    today = datetime.now().date()
    try:
        schedule.schedule_status = 'Completed'
        work = CommunityMaintenanceRecord(equipment_id=schedule.equipment_id,
            technician_id=schedule.assigned_to or identity.user_id, maintenance_type=schedule.maintenance_type,
            work_description=schedule.description or f'Scheduled {schedule.maintenance_type.lower()} completed.',
            action_taken='Completed from maintenance schedule.', maintenance_date=today, completion_date=today)
        db.session.add(work)
        change_community_equipment_status(schedule.equipment, 'Available', current_user._get_current_object(),
            f'{schedule.maintenance_type} schedule completed')
        if schedule.frequency_days:
            next_date = max(schedule.schedule_date, today) + timedelta(days=schedule.frequency_days)
            db.session.add(CommunityMaintenanceSchedule(equipment_id=schedule.equipment_id,
                assigned_to=schedule.assigned_to or identity.user_id, maintenance_type=schedule.maintenance_type,
                schedule_date=next_date, frequency_days=schedule.frequency_days,
                description=schedule.description, schedule_status='Scheduled'))
        community_audit('Completed maintenance schedule', 'maintenance_schedules', schedule.schedule_id)
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        app.logger.exception('Could not complete maintenance schedule %s', schedule_id)
        flash(f'Could not complete this schedule: {exc}', 'error')
        return redirect(url_for('equipment_dashboard', view='maintenance'))

    flash('Maintenance completed.', 'success')
    return redirect(url_for('equipment_dashboard', view='maintenance'))


@app.route('/community/maintenance/record/<int:equipment_id>', methods=['POST'])
@login_required
def community_record_maintenance(equipment_id):
    if not current_user.can_perform_maintenance: return redirect(url_for('index'))
    item = db.session.get(CommunityEquipment, equipment_id)
    work = str(request.form.get('work_description', '')).strip()
    if not item or not work:
        flash('Equipment and work description are required.', 'error')
        return redirect(url_for('equipment_dashboard'))
    today = datetime.now().date()
    req_id = request.form.get('request_id', type=int)
    related_request = db.session.get(CommunityMaintenanceRequest, req_id) if req_id else None
    if related_request and related_request.equipment_id != item.equipment_id:
        flash('The maintenance request belongs to a different equipment item.', 'error')
        return redirect(url_for('equipment_dashboard'))
    condition_name = str(request.form.get('condition_status', '')).strip()
    condition = CommunityEquipmentCondition.query.filter_by(condition_name=condition_name).first() if condition_name else None
    if request.form.get('complete') and not condition:
        flash('Choose the equipment condition after maintenance.', 'error')
        return redirect(url_for('view_student_maintenance_request', request_id=related_request.request_id)
                        if related_request else url_for('equipment_dashboard', view='maintenance'))
    try:
        cost = float(request.form.get('cost') or 0)
        if cost < 0: raise ValueError()
    except ValueError:
        flash('Maintenance cost must be zero or greater.', 'error')
        return redirect(url_for('equipment_dashboard'))
    task = CommunityMaintenanceRecord(request_id=related_request.request_id if related_request else None,
        equipment_id=item.equipment_id, technician_id=ensure_community_user(current_user._get_current_object()).user_id,
        maintenance_type=str(request.form.get('maintenance_type', 'Repair')).strip() or 'Repair',
        work_description=work, findings=str(request.form.get('findings', '')).strip() or None,
        action_taken=str(request.form.get('action_taken', '')).strip() or None,
        maintenance_date=today, completion_date=today if request.form.get('complete') else None,
        cost=cost or None)
    db.session.add(task)
    db.session.flush()
    if task.request:
        task.request.request_status = 'Completed' if task.completion_date else 'In Progress'
        task.request.is_new = False
    if task.completion_date:
        item.condition_status = condition.condition_name
        change_community_equipment_status(item, 'Available', current_user._get_current_object(), 'Maintenance completed')
    community_audit('Recorded maintenance work', 'maintenance_records', task.maintenance_id)
    db.session.commit()
    flash('Maintenance work recorded.', 'success')
    return redirect(url_for('view_student_maintenance_request', request_id=related_request.request_id)
                    if related_request else url_for('equipment_dashboard', view='maintenance'))


@app.route('/community/status/<int:equipment_id>', methods=['POST'])
@login_required
def community_update_status(equipment_id):
    if not current_user.can_manage_equipment: return redirect(url_for('index'))
    item = db.session.get(CommunityEquipment, equipment_id)
    status = CommunityEquipmentStatus.query.filter_by(status_name=str(request.form.get('status_name', '')).strip()).first()
    if not item or not status:
        flash('Choose a valid equipment status.', 'error')
    else:
        old = CommunityEquipmentStatusHistory.query.filter_by(equipment_id=item.equipment_id).order_by(CommunityEquipmentStatusHistory.changed_at.desc()).first()
        community_audit('Changed equipment status', 'equipment_status_history', item.equipment_id,
            old_value=old.status.status_name if old else None, new_value=status.status_name)
        change_community_equipment_status(item, status.status_name, current_user._get_current_object(),
            str(request.form.get('remarks', '')).strip() or None)
        db.session.commit()
        flash('Equipment status updated.', 'success')
    return redirect(url_for('equipment_dashboard'))


def equipment_qr_value(item):
    """Mint the token stored behind each equipment QR link.

    Every place that mints or rotates a code uses this token; the printed QR
    wraps it in a direct URL to the mobile equipment page.
    """
    return f'PYPONDO-EQUIPMENT:{item.equipment_code}:{uuid.uuid4().hex[:12]}'


def equipment_mobile_url(qr):
    """Build the system URL encoded into a phone-scannable equipment label."""
    payload = build_public_server_payload()
    base_url = str(payload.get('server_base_url') or request.url_root).strip().rstrip('/')
    parsed = http_parse.urlsplit(base_url)
    if not parsed.scheme or not parsed.netloc:
        parsed = http_parse.urlsplit(request.url_root.rstrip('/'))
    prefix = parsed.path.rstrip('/')
    equipment_path = f"{prefix}/mobile/equipment/{http_parse.quote(qr.qr_value, safe=':')}"
    return http_parse.urlunsplit((parsed.scheme, parsed.netloc, equipment_path, '', ''))


def equipment_qr_visible_to(item):
    """Equipment staff see any label; an instructor sees only items they own.

    owner_user_id references the community identity (users.user_id), not the
    login User primary key, so it must be resolved through ensure_community_user.
    """
    if getattr(current_user, 'can_manage_equipment', False):
        return True
    identity = ensure_community_user(current_user._get_current_object())
    return identity is not None and item.owner_user_id == identity.user_id


@app.route('/community/qr/<int:equipment_id>')
@login_required
def community_equipment_qr(equipment_id):
    item = db.session.get(CommunityEquipment, equipment_id)
    if not item or not equipment_qr_visible_to(item):
        abort(404)
    # Read-only: a GET must never mint a code. Codes are created when the item
    # is registered, or explicitly via the 'create' action on the POST route.
    qr = CommunityEquipmentQRCode.query.filter_by(equipment_id=equipment_id).first()
    return render_template('equipment_qr.html', qr=qr, item=item,
        qr_link=equipment_mobile_url(qr) if qr else None)


@app.route('/community/qr/<int:equipment_id>/image')
@login_required
def community_equipment_qr_image(equipment_id):
    item = db.session.get(CommunityEquipment, equipment_id)
    if not item or not equipment_qr_visible_to(item):
        abort(404)
    # Serve inactive codes too: a label already stuck on a machine must still
    # resolve, and the scan API is what rejects the deactivated value.
    qr = CommunityEquipmentQRCode.query.filter_by(equipment_id=equipment_id).first_or_404()
    try:
        import qrcode
        from qrcode.constants import ERROR_CORRECT_H
        from qrcode.image.svg import SvgImage

        class WhiteBackgroundSvgImage(SvgImage):
            background = QR_BACKGROUND

        qr_code = build_qr_code(
            equipment_mobile_url(qr), box_size=10, error_correction=ERROR_CORRECT_H)
        image = qr_code.make_image(image_factory=WhiteBackgroundSvgImage)
        svg_data = image.to_string().replace(
            b'<svg:rect ', b'<svg:rect fill="#000000" ')
    except ImportError:
        return jsonify({'ok': False, 'error': 'QR image support is not installed on this server.'}), 503
    output = io.BytesIO(svg_data)
    return send_file(output, mimetype='image/svg+xml', download_name=f"equipment-{item.equipment_code}-qr.svg", max_age=300)


@app.route('/community/qr/<int:equipment_id>', methods=['POST'])
@login_required
def community_manage_equipment_qr(equipment_id):
    if not current_user.can_manage_equipment:
        return redirect(url_for('index'))
    item = db.session.get(CommunityEquipment, equipment_id)
    if not item:
        flash('Equipment was not found.', 'error')
        return redirect(url_for('equipment_dashboard'))
    qr = CommunityEquipmentQRCode.query.filter_by(equipment_id=equipment_id).first()
    action = str(request.form.get('action', 'regenerate')).strip().lower()
    if qr is None:
        if action not in {'create', 'regenerate', 'activate'}:
            flash('This item has no QR code to change. Generate one first.', 'error')
            return redirect(url_for('community_equipment_qr', equipment_id=equipment_id))
        qr = CommunityEquipmentQRCode(equipment_id=item.equipment_id,
            qr_value=equipment_qr_value(item), is_active=True)
        db.session.add(qr)
        action = 'created'
    elif action == 'deactivate':
        qr.is_active = False
    elif action in {'activate', 'regenerate'}:
        qr.is_active = True
        qr.qr_value = equipment_qr_value(item)
        qr.generated_at = datetime.now()
    else:
        flash('Choose generate, activate, deactivate, or regenerate.', 'error')
        return redirect(url_for('equipment_dashboard'))
    community_audit(f'{action.title()} equipment QR code', 'equipment_qr_codes', qr.qr_id,
        new_value=qr.qr_value)
    db.session.commit()
    flash(f'Equipment QR code {action}.', 'success')
    return redirect(url_for('community_equipment_qr', equipment_id=equipment_id))


@app.route('/community/notifications/<int:notification_id>/read', methods=['POST'])
@login_required
def community_mark_notification_read(notification_id):
    identity = ensure_community_user(current_user._get_current_object())
    note = CommunityNotification.query.filter_by(notification_id=notification_id, user_id=identity.user_id).first()
    if note:
        note.read_at = datetime.now()
        community_audit('Read notification', 'notifications', note.notification_id)
        db.session.commit()
    return redirect(url_for('equipment_dashboard' if current_user.can_manage_equipment else 'borrower_dashboard'))


@app.route('/community/user/<int:user_id>/update', methods=['POST'])
@login_required
def community_update_user(user_id):
    if not (current_user.is_dean or current_user.is_admin):
        return redirect(url_for('index'))
    identity = db.session.get(CommunityUser, user_id)
    if not identity:
        flash('User record was not found.', 'error')
        return redirect(url_for('equipment_dashboard', view='users'))
    assignable_roles = {'dean', 'it_technician', 'laboratory_custodian', 'instructor', 'student'}
    new_role = str(request.form.get('role_name', '')).strip()
    new_status = str(request.form.get('account_status', '')).strip()
    login_name = identity.email[:-len('@pypondo.local')] if identity.email.endswith('@pypondo.local') else identity.email
    login_account = User.query.filter(db.func.lower(User.username) == login_name.lower()).first()
    if login_account and login_account.is_admin and identity.role.role_name == 'administrator' and new_role == 'dean':
        new_role = 'administrator'
    role = CommunityRole.query.filter_by(role_name=new_role).first()
    # Preserve a legacy administrator's role when changing only account status.
    if login_account and login_account.is_admin and new_role == 'administrator':
        assignable_roles.add('administrator')
        role = CommunityRole.query.filter_by(role_name='administrator').first()
        if role is None:
            role = CommunityRole(role_name='administrator', description='System administrator')
            db.session.add(role)
            db.session.flush()
    if new_role not in assignable_roles or role is None or new_status not in {'Active', 'Inactive'}:
        flash('Choose a supported staff role and account status.', 'error')
        return redirect(url_for('equipment_dashboard', view='users'))
    if login_account and login_account.id == current_user.id and (new_status == 'Inactive' or new_role not in {'dean'}):
        flash('You cannot deactivate or remove Asset Head access from your own account.', 'error')
        return redirect(url_for('equipment_dashboard', view='users'))
    if login_account and login_account.is_admin and new_role != 'dean' and User.query.filter_by(is_admin=True).count() <= 1:
        flash('The last administrator account cannot be demoted here.', 'error')
        return redirect(url_for('equipment_dashboard', view='users'))
    old_value = json.dumps({'role': identity.role.role_name, 'status': identity.account_status})
    identity.role_id, identity.account_status = role.role_id, new_status
    if login_account:
        login_account.role = new_role
        login_account.is_active_staff = new_status == 'Active'
        # Keep the main authentication account and ERD account status/role in sync.
    community_audit('Updated account access', 'users', identity.user_id, old_value=old_value,
        new_value=json.dumps({'role': new_role, 'status': new_status}))
    db.session.commit()
    flash('Account role and status updated.', 'success')
    return redirect(url_for('equipment_dashboard', view='users'))


@app.route('/borrower/request/<int:equipment_id>', methods=['POST'])
@login_required
def submit_loan_request(equipment_id):
    if not current_user.can_borrow_equipment: return redirect(url_for('index'))
    item = db.session.get(Equipment, equipment_id); purpose = str(request.form.get('purpose', '')).strip()
    if not item or item.status != 'available' or not purpose:
        flash('Choose an available item and provide the purpose.', 'error'); return redirect(url_for('borrower_dashboard'))
    due_at = None
    raw_date = str(request.form.get('needed_until', '')).strip()
    try: due_at = datetime.strptime(raw_date, '%Y-%m-%d')
    except ValueError: pass
    if raw_date and (due_at is None or due_at.date() < datetime.now().date()):
        flash('The return date cannot be a day before today.', 'error'); return redirect(url_for('borrower_dashboard'))
    db.session.add(EquipmentLoanRequest(equipment=item, borrower=current_user, purpose=purpose, needed_until=due_at))
    db.session.commit(); flash('Borrow request sent to the IT technician for confirmation.', 'success')
    return redirect(url_for('borrower_dashboard'))


@app.route('/borrower/return/<int:transaction_id>', methods=['POST'])
@login_required
def request_equipment_return(transaction_id):
    transaction = EquipmentTransaction.query.filter_by(id=transaction_id, borrower_id=current_user.id, returned_at=None).first()
    if not current_user.can_borrow_equipment or not transaction:
        flash('Active borrowing record not found.', 'error'); return redirect(url_for('borrower_dashboard'))
    transaction.return_requested_at = datetime.now(); db.session.commit()
    flash('Return submitted. Please bring the item to the IT technician for condition verification.', 'success')
    return redirect(url_for('borrower_dashboard'))


@app.route('/technician/request/<int:request_id>/confirm', methods=['POST'])
@login_required
def confirm_loan_request(request_id):
    if not current_user.is_management:
        flash('IT technician confirmation is required for borrow tickets.', 'error'); return redirect(url_for('index'))
    loan_request = db.session.get(EquipmentLoanRequest, request_id)
    if not loan_request or loan_request.status != 'pending' or loan_request.equipment.status != 'available':
        flash('This request can no longer be confirmed.', 'error'); return redirect(url_for('equipment_dashboard', view='approvals'))
    now_dt = datetime.now()
    loan_request.status, loan_request.reviewed_by, loan_request.reviewed_at = 'approved', current_user, now_dt
    item = loan_request.equipment; item.status, item.accountable_to_id = 'borrowed', loan_request.borrower_id
    db.session.add(EquipmentTransaction(equipment=item, borrower=loan_request.borrower, issued_by=current_user,
        borrowed_at=now_dt, due_at=loan_request.needed_until, condition_out=item.condition,
        notes=f'Confirmed request #{loan_request.id}: {loan_request.purpose}'))
    db.session.commit(); flash(f'Borrow ticket confirmed at {now_dt.strftime("%d %b %Y %H:%M:%S")}.', 'success')
    return redirect(url_for('equipment_dashboard', view='approvals'))


@app.route('/technician/request/<int:request_id>/decline', methods=['POST'])
@login_required
def decline_loan_request(request_id):
    if not current_user.is_management:
        flash('IT technician confirmation is required for borrow tickets.', 'error'); return redirect(url_for('index'))
    loan_request = db.session.get(EquipmentLoanRequest, request_id)
    if loan_request and loan_request.status == 'pending':
        loan_request.status, loan_request.reviewed_by, loan_request.reviewed_at = 'declined', current_user, datetime.now(); db.session.commit()
        flash('Borrow request declined.', 'info')
    return redirect(url_for('equipment_dashboard', view='approvals'))


@app.route('/dean/pcs')
@login_required
def dean_dashboard():
    if not (current_user.is_dean or current_user.is_admin): return redirect(url_for('index'))
    room_networks = RoomNetwork.query.order_by(RoomNetwork.room, RoomNetwork.id).all()
    selected_network = get_saved_room_network(request.args['network_id']) if 'network_id' in request.args else next(iter(room_networks), None)
    lan_summary, gateway_scan = None, None
    if selected_network:
        try:
            lan_summary = build_saved_ipv4_network_summary(selected_network)
        except ValueError as error:
            gateway_scan = {'ok': False, 'error': str(error), 'clients': []}
        else:
            gateway_scan = get_gateway_client_scan(non_blocking=True, summary=lan_summary,
                force=request.args.get('refresh') == '1')
    all_pcs = PC.query.order_by(PC.room, PC.name).all()
    pcs = [pc for pc in all_pcs if lan_summary and is_network_client_ip(pc.lan_ip, lan_summary)]
    pc_statuses = get_pc_statuses(pcs)
    pc_view = request.args.get('pc_view', 'overview')
    if pc_view not in {'overview', 'last_opened'}:
        pc_view = 'overview'
    pc_search = request.args.get('pc_q', '').strip()
    status_filter = request.args.get('status', 'all')
    status_values = {'Online', 'Offline', 'Not installed', 'Reachable - agent not installed'}
    if status_filter not in status_values:
        status_filter = 'all'
    if pc_search:
        needle = pc_search.casefold()
        pcs = [pc for pc in pcs if needle in ' '.join((pc.name, pc.lan_ip or '', pc.room or '')).casefold()]
    if status_filter != 'all':
        pcs = [pc for pc in pcs if pc_statuses.get(pc.id) == status_filter]
    if pc_view == 'last_opened':
        pcs = sorted(pcs, key=lambda pc: pc.last_agent_seen_at or datetime.min, reverse=True)
    saved_pc_ips = {pc.lan_ip for pc in all_pcs if pc.lan_ip}
    online_window_seconds = get_agent_online_window_seconds()
    now_dt = datetime.now()
    active_pc_ids = {session.pc_id for session in Session.query.filter_by(end_time=None).all()}
    online_pc_ids = {pc.id for pc in all_pcs if pc_statuses.get(pc.id) == 'Online'}
    in_use_pc_ids = {pc.id for pc in pcs if pc.is_occupied} | active_pc_ids | online_pc_ids
    pc_status_chart = [
        {"label": "Online", "value": sum(pc_statuses.get(pc.id) == 'Online' for pc in all_pcs if lan_summary and is_network_client_ip(pc.lan_ip, lan_summary)), "color": "#36a879"},
        {"label": "Offline", "value": sum(pc_statuses.get(pc.id) == 'Offline' for pc in all_pcs if lan_summary and is_network_client_ip(pc.lan_ip, lan_summary)), "color": "#d58b24"},
        {"label": "Not installed", "value": sum(pc_statuses.get(pc.id) == 'Not installed' for pc in all_pcs if lan_summary and is_network_client_ip(pc.lan_ip, lan_summary)), "color": "#6b7788"},
        {"label": "Reachable - agent not installed", "value": sum(pc_statuses.get(pc.id) == 'Reachable - agent not installed' for pc in all_pcs if lan_summary and is_network_client_ip(pc.lan_ip, lan_summary)), "color": "#315d91"},
    ]
    return render_template('dean.html', pcs=pcs, pc_status_chart=pc_status_chart,
        room_networks=room_networks, selected_network=selected_network, saved_pc_ips=saved_pc_ips,
        lan_summary=lan_summary, gateway_scan=gateway_scan, pc_view=pc_view, pc_search=pc_search,
        pc_statuses=pc_statuses, status_filter=status_filter, status_values=sorted(status_values))


@app.route('/dean/analytics')
@login_required
def dean_analytics():
    if not (current_user.is_admin or current_user.is_dean or current_user.can_manage_equipment):
        flash('Borrowing analytics is available only to staff accounts.', 'error')
        return redirect(url_for('index'))

    today = datetime.now().date()
    today_start = datetime.combine(today, datetime.min.time())
    users_total = User.query.count()
    equipment_total = CommunityEquipment.query.count()
    equipment_status = community_latest_equipment_statuses()
    available_equipment = sum(status == 'Available' for status in equipment_status.values())
    borrowed_equipment = sum(status == 'Borrowed' for status in equipment_status.values())
    maintenance_equipment = sum(status == 'Under Maintenance' for status in equipment_status.values())
    borrowings_total = CommunityBorrowing.query.count()
    pending_borrowings = CommunityBorrowing.query.filter_by(borrowing_status='Pending').count()
    overdue_borrowings = CommunityBorrowing.query.filter_by(borrowing_status='Overdue').count()
    today_borrowings = CommunityBorrowing.query.filter(CommunityBorrowing.borrow_date >= today_start).count()
    returned_query = CommunityBorrowing.query.filter(CommunityBorrowing.actual_return_date.isnot(None))
    returned_borrowings = returned_query.count()
    on_time_returns = returned_query.filter(
        CommunityBorrowing.actual_return_date <= CommunityBorrowing.expected_return_date
    ).count()
    on_time_return_rate = round(on_time_returns / returned_borrowings * 100) if returned_borrowings else None
    availability_rate = round(available_equipment / equipment_total * 100) if equipment_total else None
    recent_borrowings = CommunityBorrowing.query.order_by(
        CommunityBorrowing.borrow_date.desc()).limit(8).all()

    category_rows = db.session.query(
        CommunityEquipmentCategory.category_name,
        db.func.count(CommunityEquipment.equipment_id)
    ).join(CommunityEquipment,
        CommunityEquipment.category_id == CommunityEquipmentCategory.category_id
    ).group_by(CommunityEquipmentCategory.category_name).order_by(
        db.func.count(CommunityEquipment.equipment_id).desc(),
        CommunityEquipmentCategory.category_name.asc()
    ).all()
    category_total = sum(count for _, count in category_rows)
    category_colors = ['#176b87', '#23845b', '#2f6fed', '#b7791f', '#7a5aa6', '#c24141']
    category_circumference = 2 * 3.14159 * 42
    category_offset = 0
    category_breakdown = []
    for index, (category_name, count) in enumerate(category_rows):
        share = count / category_total if category_total else 0
        segment_length = share * category_circumference
        category_breakdown.append({
            'name': category_name,
            'count': count,
            'percent': round(share * 100),
            'color': category_colors[index % len(category_colors)],
            'dasharray': f'{segment_length:.2f} {category_circumference:.2f}',
            'dashoffset': f'{-category_offset:.2f}',
        })
        category_offset += segment_length

    monthly_labels = []
    monthly_total_values = []
    monthly_available_values = []
    monthly_borrowed_values = []
    monthly_maintenance_values = []
    status_history_rows = db.session.query(
        CommunityEquipmentStatusHistory.equipment_id,
        CommunityEquipmentStatus.status_name,
        CommunityEquipmentStatusHistory.changed_at,
        CommunityEquipmentStatusHistory.status_history_id,
    ).join(CommunityEquipmentStatus,
        CommunityEquipmentStatus.status_id == CommunityEquipmentStatusHistory.status_id
    ).order_by(
        CommunityEquipmentStatusHistory.changed_at.asc(),
        CommunityEquipmentStatusHistory.status_history_id.asc()
    ).all()
    status_by_equipment = {}
    status_history_index = 0
    current_month_index = today.year * 12 + today.month - 1
    for offset in range(5, -1, -1):
        year, month_index = divmod(current_month_index - offset, 12)
        month_start = datetime(year, month_index + 1, 1)
        if month_index == 11:
            next_month = datetime(year + 1, 1, 1)
        else:
            next_month = datetime(year, month_index + 2, 1)
        monthly_labels.append(month_start.strftime('%b'))
        while (status_history_index < len(status_history_rows)
               and status_history_rows[status_history_index].changed_at < next_month):
            history = status_history_rows[status_history_index]
            status_by_equipment[history.equipment_id] = history.status_name
            status_history_index += 1
        monthly_total_values.append(len(status_by_equipment))
        monthly_available_values.append(sum(status == 'Available' for status in status_by_equipment.values()))
        monthly_borrowed_values.append(sum(status == 'Borrowed' for status in status_by_equipment.values()))
        monthly_maintenance_values.append(sum(status == 'Under Maintenance' for status in status_by_equipment.values()))

    recent_activity = []
    for borrowing in recent_borrowings:
        borrower_name = community_display_name(borrowing.borrower) or f'User #{borrowing.borrower_id}'
        equipment_names = ', '.join(
            line.equipment.equipment_name for line in borrowing.items if line.equipment
        ) or 'No equipment listed'
        recent_activity.append({
            'kind': 'borrowing',
            'title': f'Borrowing {borrowing.borrowing_status.lower()}',
            'detail': f'{borrower_name} · {equipment_names}',
            'timestamp': borrowing.borrow_date,
        })
    for issue in CommunityIssue.query.order_by(CommunityIssue.reported_at.desc()).limit(6).all():
        reporter_name = community_display_name(issue.reporter) or f'User #{issue.reported_by}'
        recent_activity.append({
            'kind': 'issue',
            'title': issue.issue_title,
            'detail': f'{issue.equipment.equipment_name} · {reporter_name}',
            'timestamp': issue.reported_at,
        })
    for record in CommunityMaintenanceRecord.query.order_by(
            CommunityMaintenanceRecord.maintenance_date.desc(),
            CommunityMaintenanceRecord.maintenance_id.desc()).limit(6).all():
        recent_activity.append({
            'kind': 'maintenance',
            'title': f'Maintenance: {record.maintenance_type}',
            'detail': record.equipment.equipment_name,
            'timestamp': datetime.combine(record.maintenance_date, datetime.min.time()),
        })
    recent_activity.sort(key=lambda activity: activity['timestamp'], reverse=True)
    recent_activity = recent_activity[:6]

    return render_template('dean_analytics.html',
        users_total=users_total, equipment_total=equipment_total,
        available_equipment=available_equipment, borrowed_equipment=borrowed_equipment,
        maintenance_equipment=maintenance_equipment, availability_rate=availability_rate,
        borrowings_total=borrowings_total, pending_borrowings=pending_borrowings,
        overdue_borrowings=overdue_borrowings, today_borrowings=today_borrowings,
        returned_borrowings=returned_borrowings, on_time_returns=on_time_returns,
        on_time_return_rate=on_time_return_rate, recent_borrowings=recent_borrowings,
        recent_activity=recent_activity, category_total=category_total,
        category_breakdown=category_breakdown, monthly_labels=monthly_labels,
        monthly_total_values=monthly_total_values,
        monthly_available_values=monthly_available_values,
        monthly_borrowed_values=monthly_borrowed_values,
        monthly_maintenance_values=monthly_maintenance_values)


@app.route('/dean/pc-command', methods=['POST'])
@login_required
def dean_pc_command():
    if not (current_user.is_dean or current_user.is_admin): abort(403)
    require_network_csrf()
    room_network = get_saved_room_network(request.form.get('network_id'))
    try:
        summary = build_saved_ipv4_network_summary(room_network)
    except ValueError as error:
        abort(400, description=str(error))
    pc = db.session.get(PC, request.form.get('pc_id', type=int))
    command = str(request.form.get('command', '')).lower()
    if not pc or not is_network_client_ip(pc.lan_ip, summary) or command not in {'lock', 'restart', 'shutdown', 'wake'}:
        abort(400, description='Select a registered PC and valid command for this gateway.')
    online = is_pc_online(pc, datetime.now(), 45)
    if command == 'wake':
        if not pc.mac_address:
            flash(f'{pc.name} has no saved MAC address for Wake-on-LAN.', 'error')
            return redirect(url_for('dean_dashboard', network_id=room_network.id))
        ok = send_wake_packet(pc.mac_address, pc.lan_ip)
        db.session.add(AdminLog(admin_name=current_user.username, action=f'Wake-on-LAN sent to {pc.name} ({pc.mac_address})' if ok else f'Wake-on-LAN failed for {pc.name}'))
        db.session.commit()
        flash(f'Wake packet sent to {pc.name}.' if ok else f'Could not send a wake packet to {pc.name}.', 'success' if ok else 'error')
        return redirect(url_for('dean_dashboard', network_id=room_network.id))
    if not online:
        flash(f'{pc.name} is offline. Lock, Restart, and Shutdown require an online agent.', 'error')
        return redirect(url_for('dean_dashboard', network_id=room_network.id))
    ok, message = send_lan_command(pc.name, command, {'requested_by': current_user.username, 'reason': 'Asset Head remote control'})
    db.session.add(AdminLog(admin_name=current_user.username, action=f'Asset Head LAN command {command} to {pc.name}: {message}'))
    db.session.commit(); flash(message, 'success' if ok else 'error')
    return redirect(url_for('dean_dashboard', network_id=room_network.id))


@app.route('/dean/pcs/status')
@login_required
def dean_pc_status():
    if not (current_user.is_dean or current_user.is_admin): abort(403)
    network = get_saved_room_network(request.args.get('network_id'))
    summary = build_saved_ipv4_network_summary(network)
    pcs = [pc for pc in PC.query.order_by(PC.room, PC.name).all() if is_network_client_ip(pc.lan_ip, summary)]
    statuses = get_pc_statuses(pcs)
    counts = {name: sum(value == name for value in statuses.values()) for name in ['Online', 'Offline', 'Not installed', 'Reachable - agent not installed']}
    return jsonify({'ok': True, 'pcs': {str(pc.id): {'status': statuses[pc.id], 'last_seen': pc.last_agent_seen_at.isoformat(timespec='seconds') if pc.last_agent_seen_at else None, 'online': statuses[pc.id] == 'Online', 'has_mac': bool(pc.mac_address)} for pc in pcs}, 'counts': counts}), 200


@app.route('/dean/pcs/<int:pc_id>/mac', methods=['POST'])
@login_required
def dean_pc_save_mac(pc_id):
    if not (current_user.is_dean or current_user.is_admin): abort(403)
    require_network_csrf()
    pc = db.session.get(PC, pc_id)
    if not pc: abort(404)
    raw_mac = re.sub(r'[^0-9A-Fa-f]', '', request.form.get('mac_address', ''))
    if raw_mac and not re.fullmatch(r'[0-9A-Fa-f]{12}', raw_mac):
        flash('Enter a valid MAC address.', 'error')
    else:
        pc.mac_address = ':'.join(raw_mac[i:i+2] for i in range(0, 12, 2)).upper() if raw_mac else None
        db.session.commit()
        flash(f'Saved MAC address for {pc.name}.', 'success')
    return redirect(url_for('dean_dashboard', network_id=request.form.get('network_id')))


@app.route('/dean/pcs/<int:pc_id>/errors', methods=['GET', 'POST'])
@login_required
def dean_pc_errors(pc_id):
    if not (current_user.is_dean or current_user.is_admin): abort(403)
    pc = db.session.get(PC, pc_id)
    if not pc: abort(404)
    if request.method == 'POST':
        require_network_csrf()
        if not is_pc_online(pc, datetime.now(), 45):
            return jsonify({'ok': False, 'error': 'The PC is offline; the last saved log remains available.'}), 409
        queued, created = enqueue_lan_command(pc.name, 'collect_errors', {'requested_by': current_user.username})
        db.session.add(AdminLog(admin_name=current_user.username, action=f'Requested error logs from {pc.name}'))
        db.session.commit()
        return jsonify({'ok': True, 'message': 'Refresh requested.' if created else 'A refresh is already queued.', 'command_id': queued.id}), 202
    try:
        events = json.loads(pc.error_logs or '[]')
        if not isinstance(events, list): events = []
    except (TypeError, ValueError):
        events = ([{'date_time': pc.hardware_scanned_at.strftime('%Y-%m-%d %H:%M:%S') if pc.hardware_scanned_at else '',
            'level': 'Error', 'log': 'Legacy report', 'source': 'Previously saved agent log',
            'event_id': '', 'message': pc.error_logs}] if pc.error_logs else [])
    return jsonify({'ok': True, 'pc_name': pc.name, 'events': events[:100], 'updated_at': pc.hardware_scanned_at.isoformat(timespec='seconds') if pc.hardware_scanned_at else None, 'message': 'No error events were found in the last 7 days.' if pc.hardware_scanned_at and not events else ('No report has been collected yet.' if not pc.hardware_scanned_at else '')}), 200


@app.route('/equipment/report.csv')
@login_required
def download_equipment_report():
    if not current_staff_or_redirect(): return redirect(url_for('index'))
    stream = io.StringIO(newline='')
    writer = csv.writer(stream)
    writer.writerow(['Equipment code', 'Equipment name', 'Laboratory', 'Category', 'Brand', 'Model', 'Serial number', 'Acquisition date', 'Acquisition cost', 'Current status', 'Description'])
    equipment_rows = CommunityEquipment.query.order_by(CommunityEquipment.equipment_code).all()
    status_by_equipment = community_latest_equipment_statuses([item.equipment_id for item in equipment_rows])
    for item in equipment_rows:
        writer.writerow([item.equipment_code, item.equipment_name, item.laboratory.laboratory_name,
            item.category.category_name, item.brand or '', item.model or '', item.serial_number or '',
            item.acquisition_date.isoformat() if item.acquisition_date else '', item.acquisition_cost or '',
            status_by_equipment.get(item.equipment_id, 'Unknown'), item.description or ''])
    return app.response_class(stream.getvalue().encode('utf-8-sig'), mimetype='text/csv; charset=utf-8', headers={
        'Content-Disposition': 'attachment; filename=equipment-report.csv'
    })


@app.route('/equipment/add', methods=['POST'])
@login_required
def add_equipment():
    if current_user.role != 'laboratory_custodian':
        abort(403, description="You don't have permission to add equipment.")
    if not current_staff_or_redirect():
        abort(403, description="You don't have permission to register equipment.")
    asset_tag = str(request.form.get('asset_tag', '')).strip().upper()
    name = str(request.form.get('name', '')).strip()
    if not asset_tag or not name:
        flash('Asset tag and equipment name are required.', 'error')
    elif Equipment.query.filter_by(asset_tag=asset_tag).first():
        flash('That asset tag already exists.', 'error')
    else:
        db.session.add(Equipment(asset_tag=asset_tag, name=name,
            category=str(request.form.get('category', 'IT equipment')).strip() or 'IT equipment',
            serial_number=str(request.form.get('serial_number', '')).strip() or None,
            room=str(request.form.get('room', '')).strip() or None,
            location_detail=str(request.form.get('location_detail', '')).strip() or None,
            condition=str(request.form.get('condition', 'good')).strip(),
            notes=str(request.form.get('notes', '')).strip() or None))
        db.session.add(AdminLog(admin_name=current_user.username, action=f'Added equipment {asset_tag}: {name}'))
        db.session.commit(); flash('Equipment record created.', 'success')
    return redirect(url_for('equipment_dashboard'))


@app.route('/equipment/<int:equipment_id>/borrow', methods=['POST'])
@login_required
def borrow_equipment(equipment_id):
    if not current_staff_or_redirect(): return redirect(url_for('index'))
    item = db.session.get(Equipment, equipment_id)
    borrower = User.query.filter_by(username=str(request.form.get('borrower', '')).strip()).first()
    if not item or not borrower or item.status != 'available':
        flash('Choose an available item and a valid borrower.', 'error'); return redirect(url_for('equipment_dashboard'))
    due_text = str(request.form.get('due_at', '')).strip()
    try: due_at = datetime.strptime(due_text, '%Y-%m-%d') if due_text else None
    except ValueError: due_at = None
    item.status, item.accountable_to_id = 'borrowed', borrower.id
    db.session.add(EquipmentTransaction(equipment=item, borrower=borrower, issued_by=current_user,
        due_at=due_at, condition_out=item.condition, notes=str(request.form.get('notes', '')).strip() or None))
    db.session.add(AdminLog(admin_name=current_user.username, action=f'Issued {item.asset_tag} to {borrower.username}'))
    db.session.commit(); flash('Borrowing transaction recorded.', 'success')
    return redirect(url_for('equipment_dashboard'))


@app.route('/equipment/transaction/<int:transaction_id>/return', methods=['POST'])
@login_required
def return_equipment(transaction_id):
    if not current_user.is_management:
        flash('IT technician confirmation is required for equipment returns.', 'error'); return redirect(url_for('index'))
    transaction = db.session.get(EquipmentTransaction, transaction_id)
    if not transaction or transaction.returned_at:
        flash('Transaction was not found or has already been returned.', 'error'); return redirect(url_for('equipment_dashboard', view='approvals'))
    condition = str(request.form.get('condition_in', 'good')).strip()
    transaction.returned_at, transaction.condition_in = datetime.now(), condition
    transaction.return_confirmed_by = current_user
    transaction.notes = '\n'.join(filter(None, [transaction.notes, str(request.form.get('notes', '')).strip()])) or None
    transaction.equipment.condition = condition
    transaction.equipment.accountable_to_id = None
    transaction.equipment.status = 'available' if condition in {'new', 'good', 'fair'} else 'maintenance'
    db.session.add(AdminLog(admin_name=current_user.username, action=f'Returned {transaction.equipment.asset_tag} ({condition})'))
    db.session.commit(); flash('Return and post-use condition recorded.', 'success')
    return redirect(url_for('equipment_dashboard', view='approvals'))


@app.route('/equipment/<int:equipment_id>/issue', methods=['POST'])
@login_required
def report_equipment_issue(equipment_id):
    if not current_staff_or_redirect(): return redirect(url_for('index'))
    item = db.session.get(Equipment, equipment_id); issue_type = str(request.form.get('issue_type', 'damaged')).strip()
    description = str(request.form.get('description', '')).strip()
    if not item or not description:
        flash('An item and issue description are required.', 'error'); return redirect(url_for('equipment_dashboard'))
    item.status = 'missing' if issue_type == 'missing' else 'maintenance'
    db.session.add(EquipmentIssue(equipment=item, issue_type=issue_type, description=description, reported_by=current_user))
    db.session.add(AdminLog(admin_name=current_user.username, action=f'Reported {issue_type} for {item.asset_tag}'))
    db.session.commit(); flash('Equipment concern reported and item status updated.', 'success')
    return redirect(url_for('equipment_dashboard'))


@app.route('/equipment/<int:equipment_id>/maintenance', methods=['POST'])
@login_required
def record_maintenance(equipment_id):
    if not current_staff_or_redirect(): return redirect(url_for('index'))
    item = db.session.get(Equipment, equipment_id); findings = str(request.form.get('findings', '')).strip()
    if not item or not findings:
        flash('Maintenance findings are required.', 'error'); return redirect(url_for('equipment_dashboard'))
    next_due = None
    try: next_due = datetime.strptime(str(request.form.get('next_due_at', '')).strip(), '%Y-%m-%d')
    except ValueError: pass
    activity = str(request.form.get('activity_type', 'inspection')).strip()
    db.session.add(MaintenanceRecord(equipment=item, activity_type=activity, performed_by=current_user, findings=findings, next_due_at=next_due))
    if activity in {'repair', 'maintenance'}: item.status = 'available'
    db.session.commit(); flash('Maintenance history updated.', 'success')
    return redirect(url_for('equipment_dashboard'))


@app.route('/hr/staff', methods=['POST'])
@login_required
def create_staff_account():
    if not (current_user.is_admin or current_user.is_dean):
        flash('Only the Asset Head or an administrator can create staff accounts.', 'error'); return redirect(url_for('equipment_dashboard', view='users'))
    username, password = str(request.form.get('username', '')).strip(), str(request.form.get('password', ''))
    role = str(request.form.get('role', 'it_technician')).strip()
    allowed_roles = {'it_technician', 'laboratory_custodian', 'instructor', 'dean'}
    if not username or len(password) < 8 or role not in allowed_roles or User.query.filter_by(username=username).first():
        flash('Use a unique username, an 8+ character password, and a valid staff role.', 'error'); return redirect(url_for('equipment_dashboard', view='users'))
    staff = User(username=username, full_name=str(request.form.get('full_name', '')).strip() or username, role=role)
    staff.set_password(password); db.session.add(staff)
    db.session.flush()
    upsert_auth_credentials(staff)
    identity = ensure_community_user(staff)
    db.session.add(AdminLog(admin_name=current_user.username, action=f'Asset Head created {role} account {username}'))
    community_audit('Created staff account', 'users', identity.user_id, new_value=f'{username} ({role})')
    db.session.commit(); flash('Staff account created.', 'success')
    return redirect(url_for('equipment_dashboard', view='users'))


@app.route('/rooms/network', methods=['POST'])
@login_required
def add_room_network():
    if not current_user.is_admin:
        abort(403)
    require_network_csrf()
    room = request.form.get('room', '').strip()
    gateway_ip = request.form.get('gateway_ip', '').strip()
    cidr = request.form.get('cidr', '').strip()
    router_name = request.form.get('router_name', '').strip()
    try:
        if not room or len(room) > 80 or len(cidr) > 64 or len(gateway_ip) > 64 or len(router_name) > 120:
            raise ValueError('Enter a room name and a valid gateway IP.')
        if not cidr and gateway_ip:
            cidr = default_gateway_cidr(gateway_ip)
        network, gateway_ip = validate_gateway_network(cidr, gateway_ip)
        for existing in RoomNetwork.query.all():
            if existing.room == room:
                raise ValueError('A gateway is already saved for this room.')
            try:
                existing_subnet = ipaddress.IPv4Network(existing.cidr, strict=False)
            except ValueError:
                continue
            if network.overlaps(existing_subnet):
                raise ValueError('This subnet duplicates or overlaps an existing room network.')
    except ValueError as error:
        flash(str(error), 'error')
        return redirect(url_for('dean_dashboard'))
    room_network = RoomNetwork(room=room, cidr=str(network), gateway_ip=gateway_ip, router_name=router_name or None)
    db.session.add(room_network)
    db.session.add(AdminLog(admin_name=current_user.username, action=f'Added gateway {gateway_ip} ({network}) for {room}'))
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        abort(409, description='A matching gateway was already saved. Reload the page.')
    flash('Gateway saved.', 'success')
    return redirect(url_for('dean_dashboard', network_id=room_network.id))


@app.route('/admin/pcs/save-discovered', methods=['POST'])
@login_required
def save_discovered_pcs():
    if not current_user.is_admin:
        abort(403)
    require_network_csrf()
    room_network = get_saved_room_network(request.form.get('network_id'))
    selected_ips = set(request.form.getlist('selected_ips'))
    if not selected_ips:
        flash('Select at least one discovered PC to save.', 'info')
        return redirect(url_for('dean_dashboard', network_id=room_network.id))
    try:
        summary = build_saved_ipv4_network_summary(room_network)
    except ValueError as error:
        abort(400, description=str(error))
    with LAN_SCAN_LOCK:
        entry = LAN_SCAN_CACHE.get(gateway_scan_key(summary), {})
        scan = entry.get('result') or {}
        age = time.time() - float(entry.get('timestamp', 0))
    if not scan.get('ok') or age >= int(os.getenv('LAN_SCAN_TTL_SECONDS', '45')):
        abort(409, description='Discovery has expired or is unavailable. Refresh discovery before saving PCs.')
    discovered = {host['ip']: host for host in scan.get('clients', []) if is_network_client_ip(host.get('ip'), summary)}
    if not selected_ips.issubset(discovered):
        abort(400, description='Only devices discovered on the selected gateway can be saved.')
    saved_count = 0
    with PC_REGISTRATION_LOCK:
        try:
            for ip in sorted(selected_ips, key=ipaddress.IPv4Address):
                if PC.query.filter_by(lan_ip=ip).first():
                    continue
                host = discovered[ip]
                raw_name = host.get('source_pc_name') or short_host_name(host.get('hostname'))
                if not raw_name or raw_name.lower() == 'unknown':
                    raw_name = f"PC-{ip.replace('.', '-')}"
                pc = PC(name=build_unique_agent_pc_name(raw_name), lan_ip=ip,
                    lan_port=normalize_agent_port(os.getenv('LAN_AGENT_DEFAULT_PORT', '5001')), room=room_network.room)
                db.session.add(pc)
                db.session.flush()
                db.session.add(AdminLog(admin_name=current_user.username, action=f'Saved PC {pc.name} at {ip} for gateway {summary["gateway_ipv4"]}'))
                saved_count += 1
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            abort(409, description='A PC was saved concurrently. Refresh the page and try again.')
    flash(f'Saved {saved_count} PC(s).' if saved_count else 'The selected PCs are already saved.', 'success')
    return redirect(url_for('dean_dashboard', network_id=room_network.id))


@app.route('/admin/pcs/inspect-discovered', methods=['POST'])
@login_required
def inspect_discovered_pc():
    """Deep-inspect a detected PC before the administrator approves it."""
    if not current_user.is_admin:
        return jsonify({'ok': False, 'error': 'admin-only endpoint'}), 403
    require_network_csrf()
    ip = normalize_ipv4(request.form.get('ip', ''))
    if not ip:
        return jsonify({'ok': False, 'error': 'A valid PC IP is required.'}), 400
    pc = PC.query.filter_by(lan_ip=ip).first()
    if pc is None:
        try:
            network = get_saved_room_network(request.form.get('network_id'))
            summary = build_saved_ipv4_network_summary(network)
        except Exception as error:
            return jsonify({'ok': False, 'error': str(error)}), 400
        with LAN_SCAN_LOCK:
            entry = LAN_SCAN_CACHE.get(gateway_scan_key(summary), {})
            scan = entry.get('result') or {}
        discovered = {host.get('ip'): host for host in scan.get('clients', [])}
        if ip not in discovered or not is_network_client_ip(ip, summary):
            return jsonify({'ok': False, 'error': 'This PC is not in the current gateway discovery result.'}), 409
        host = discovered[ip]
        diagnostics = request_pc_diagnostics(ip)
        return jsonify({'ok': True, 'ip': ip, 'name': host.get('source_pc_name') or host.get('hostname') or 'Detected PC',
            'room': summary.get('room'), 'saved': False, 'diagnostics': diagnostics})

    diagnostics = request_pc_diagnostics(ip, pc.lan_port)
    if diagnostics.get('ok'):
        pc.motherboard = str(diagnostics.get('motherboard') or diagnostics.get('mainboard') or '')[:255] or pc.motherboard
        pc.ram_type = str(diagnostics.get('ram_type') or '')[:80] or pc.ram_type
        pc.ram_capacity = str(diagnostics.get('ram_capacity') or diagnostics.get('ram_size') or '')[:80] or pc.ram_capacity
        logs = diagnostics.get('error_logs')
        if isinstance(logs, list):
            logs = '\n'.join(str(item) for item in logs)
        if logs is not None:
            pc.error_logs = str(logs)[:20000]
        pc.hardware_scanned_at = datetime.now()
        db.session.commit()
    if not diagnostics.get('ok') and any((pc.motherboard, pc.ram_type, pc.ram_capacity, pc.error_logs)):
        diagnostics = {'ok': True, 'stored': True, 'motherboard': pc.motherboard,
            'ram_type': pc.ram_type, 'ram_capacity': pc.ram_capacity,
            'error_logs': pc.error_logs, 'error': diagnostics.get('error')}
    return jsonify({'ok': True, 'ip': ip, 'name': pc.name, 'room': pc.room, 'saved': True,
        'diagnostics': diagnostics, 'stored': diagnostics.get('ok', False)})


@app.route('/admin/public_route/start', methods=['POST'])
@login_required
def admin_start_public_route():
    if not current_user.is_management:
        return redirect(url_for('index'))

    local_port = int(os.getenv("APP_PORT", "5000"))
    ok, snapshot = start_public_tunnel(local_port)
    if ok and snapshot.get("url"):
        flash(f"Public mobile route ready: {snapshot['url']}", "success")
    else:
        flash(snapshot.get("error") or "Unable to create a public mobile route.", "error")
    return redirect(url_for('role_dashboard'))


@app.route('/admin/public_route/stop', methods=['POST'])
@login_required
def admin_stop_public_route():
    if not current_user.is_management:
        return redirect(url_for('index'))

    terminate_public_tunnel()
    flash("Public mobile route stopped.", "info")
    return redirect(url_for('role_dashboard'))


# --- ADMIN FEATURES ---

@app.route('/admin/download_app')
@login_required
def admin_download_app():
    if not current_user.is_admin:
        return redirect(url_for('index'))

    desktop_artifact = get_desktop_download_artifact()
    if desktop_artifact:
        apk_path = get_latest_apk_path()
        bundle_name = "Techpuls-desktop-and-phone.zip" if apk_path else "Techpuls-desktop-and-android-build-kit.zip"
        return send_file(
            build_combined_download_bundle(desktop_artifact, apk_path),
            as_attachment=True,
            download_name=bundle_name,
            mimetype="application/zip"
        )

    flash("No app bundle found. Build first using build_desktop_exe.bat.", "error")
    return redirect(url_for('index'))


@app.route('/admin/download_android_app')
@login_required
def admin_download_android_app():
    if not current_user.is_admin:
        return redirect(url_for('index'))

    apk_path = get_latest_apk_path()
    if apk_path:
        return send_file(
            apk_path,
            as_attachment=True,
            download_name="Techpuls-Android.apk"
        )

    return send_file(
        build_android_build_kit_bundle(),
        as_attachment=True,
        download_name="Techpuls-Android-build-kit.zip",
        mimetype="application/zip"
    )


@app.route('/download/apk')
def download_apk():
    apk_path = get_latest_apk_path()
    if apk_path:
        return send_file(
            apk_path,
            as_attachment=True,
            download_name="Techpuls.apk"
        )

    return (
        "APK not available yet or the current package is not installable. "
        "Build the Android APK using the Capacitor project in PyPondoMobile/pypondo-web/android "
        "with JDK 11+ and place the resulting APK into bin/ or package_cache/."
    ), 404


@app.route('/add_pc')
@login_required
def add_pc():
    if not current_user.is_admin: return redirect(url_for('index'))

    # Auto-generate name based on count
    count = PC.query.count()
    new_name = f"PC-{count + 1}"

    new_pc = PC(name=new_name)
    db.session.add(new_pc)

    # Log it
    log = AdminLog(admin_name=current_user.username, action=f"Added new unit: {new_name}")
    db.session.add(log)

    db.session.commit()
    flash(f'Added {new_name} to the station list.', 'success')
    return redirect(url_for('admin_pc_qr', pc_id=new_pc.id))


@app.route('/admin/pc/<int:pc_id>/qr')
@login_required
def admin_pc_qr(pc_id):
    if not current_user.is_admin:
        return redirect(url_for('index'))
    pc = PC.query.get_or_404(pc_id)
    return render_template('pc_qr.html', pc=pc)


@app.route('/admin/pc/<int:pc_id>/qr.png')
@login_required
def download_pc_qr(pc_id):
    if not current_user.is_admin:
        return redirect(url_for('index'))
    pc = PC.query.get_or_404(pc_id)
    try:
        import qrcode
        from qrcode.constants import ERROR_CORRECT_H
        qr = build_qr_code(
            f'PYPONDO-PC:{pc.id}:{pc.name}', box_size=10, error_correction=ERROR_CORRECT_H)
        # The default PNG factory pulls in PIL lazily, so a missing Pillow only
        # surfaces here -- keep generation inside the guard to answer 503, not 500.
        image = qr.make_image(fill_color=QR_FOREGROUND, back_color=QR_BACKGROUND)
    except ImportError:
        return 'QR image support is not installed on this server.', 503
    output = io.BytesIO()
    image.save(output, format='PNG')
    output.seek(0)
    return send_file(output, mimetype='image/png', download_name=f'pc-{pc.id}-qr.png', max_age=300)


@app.route('/logs')
@login_required
def view_logs():
    if not (current_user.is_admin or current_user.is_management or current_user.can_manage_equipment):
        return redirect(url_for('index'))
    logs = AdminLog.query.order_by(AdminLog.timestamp.desc()).all()
    # Borrowing approvals and return inspections are recorded in the community
    # audit table, so without these the log page never shows who borrowed what.
    borrow_actions = ('Approved equipment borrowing', 'Declined equipment borrowing',
                      'Inspected equipment return')
    audits = CommunityAuditLog.query.filter(
        CommunityAuditLog.action.in_(borrow_actions)).order_by(
            CommunityAuditLog.created_at.desc()).limit(300).all()
    entries = [{'timestamp': log.timestamp, 'admin_name': log.admin_name, 'action': log.action}
               for log in logs]
    for audit in audits:
        who = community_display_name(audit.user) or 'system'
        detail = audit.action
        if audit.new_value:
            detail = f'{detail}: {audit.new_value}'
        entries.append({'timestamp': audit.created_at, 'admin_name': who, 'action': detail})
    entries.sort(key=lambda row: row['timestamp'] or datetime.min, reverse=True)
    return render_template('logs.html', logs=entries)


@app.route('/admin/system-management', methods=['GET', 'POST'])
@login_required
def system_management():
    if not current_user.is_admin:
        return redirect(url_for('index'))
    state = db.session.get(SystemState, 1)
    if request.method == 'POST':
        lockdown = request.form.get('action') == 'lockdown'
        state.lockdown = lockdown
        state.lockdown_message = (request.form.get('message') or '').strip()[:255] or 'System maintenance is in progress.'
        state.updated_at = datetime.now()
        state.updated_by = current_user.username
        db.session.add(AdminLog(
            admin_name=current_user.username,
            action='Enabled system lockdown' if lockdown else 'Disabled system lockdown',
        ))
        db.session.commit()
        flash('System lockdown enabled.' if lockdown else 'System lockdown disabled.', 'success')
        return redirect(url_for('system_management'))

    errors = SystemErrorLog.query.order_by(SystemErrorLog.timestamp.desc()).limit(500).all()
    return render_template('system_management.html', system_state=state, errors=errors)


@app.route('/system-maintenance')
def system_maintenance():
    state = db.session.get(SystemState, 1)
    return render_template('system_maintenance.html', message=(state.lockdown_message if state else None))


@app.route('/admin/terminate-system', methods=['POST'])
@login_required
def terminate_system():
    if not current_user.is_admin:
        return {'ok': False, 'error': 'Unauthorized'}, 403
    
    try:
        log = AdminLog(admin_name=current_user.username, action="Terminated client app")
        db.session.add(log)
        db.session.commit()
        return {'ok': True, 'message': 'Client app will terminate'}
    except Exception as e:
        return {'ok': False, 'error': str(e)}, 500


@app.route('/admin/auto_assign_ips')
@login_required
def auto_assign_ips():
    if not current_user.is_admin:
        return redirect(url_for('index'))

    discovered_ipv4 = get_assignable_pc_ipv4_addresses(online_only=True)
    detected_for_sync = set(discovered_ipv4)
    cleared = clear_undetected_pc_ips(detected_for_sync)

    if not discovered_ipv4 and not cleared:
        flash('No online LAN PCs detected from scan. Ensure client PCs are powered on and connected.', 'error')
        return redirect(url_for('index'))

    pcs = PC.query.order_by(PC.id.asc()).all()
    already_used = {pc.lan_ip for pc in pcs if pc.lan_ip}
    available = [ip for ip in discovered_ipv4 if ip not in already_used]

    assigned_count = 0
    for pc in pcs:
        if pc.lan_ip:
            continue
        if not available:
            break
        pc.lan_ip = available.pop(0)
        assigned_count += 1

    db.session.add(AdminLog(
        admin_name=current_user.username,
        action=f"Auto-assign LAN online sync: cleared {len(cleared)} offline/stale IP(s), assigned {assigned_count} online IP(s)"
    ))
    db.session.commit()
    flash(f'LAN online sync complete. Cleared {len(cleared)} offline/stale IP(s), assigned {assigned_count} online IP(s).', 'success')
    return redirect(url_for('index'))


@app.route('/admin/refresh_ips')
@login_required
def refresh_ips():
    if not current_user.is_admin:
        return redirect(url_for('index'))

    discovered_ipv4 = get_assignable_pc_ipv4_addresses(online_only=True)
    detected_for_sync = set(discovered_ipv4)
    cleared = clear_undetected_pc_ips(detected_for_sync)

    db.session.add(AdminLog(
        admin_name=current_user.username,
        action=f"IP refresh scan: cleared {len(cleared)} offline/stale IP(s), found {len(discovered_ipv4)} online IP(s)"
    ))
    db.session.commit()

    flash(f'IP refresh complete. Cleared {len(cleared)} offline/stale IP(s). Found {len(discovered_ipv4)} online IP(s) available for assignment.', 'info')
    return redirect(url_for('index'))


@app.route('/admin/set_pc_ip/<int:pc_id>', methods=['POST'])
@login_required
def set_pc_ip(pc_id):
    if not current_user.is_admin:
        return redirect(url_for('index'))

    pc = db.session.get(PC, pc_id)
    if not pc:
        flash('PC not found.', 'error')
        return redirect(url_for('index'))

    raw_ip = (request.form.get('lan_ip') or '').strip()
    if not raw_ip:
        pc.lan_ip = None
        db.session.add(AdminLog(admin_name=current_user.username, action=f"Cleared LAN IP for {pc.name}"))
        db.session.commit()
        flash(f'Cleared LAN IP for {pc.name}.', 'info')
        return redirect(url_for('index'))

    ip = normalize_lan_ip(raw_ip)
    if not ip:
        flash('Invalid IP address.', 'error')
        return redirect(url_for('index'))
    if ":" not in ip and ip in get_gateway_ipv4_set():
        flash('Gateway IP cannot be assigned to a PC.', 'error')
        return redirect(url_for('index'))

    in_use = PC.query.filter(PC.id != pc.id, PC.lan_ip == ip).first()
    if in_use:
        flash(f'IP already assigned to {in_use.name}.', 'error')
        return redirect(url_for('index'))

    pc.lan_ip = ip
    db.session.add(AdminLog(admin_name=current_user.username, action=f"Set LAN IP for {pc.name} to {ip}"))
    db.session.commit()
    flash(f'{pc.name} mapped to {ip}.', 'success')
    return redirect(url_for('index'))


@app.route('/admin/request_connect', methods=['POST'])
@login_required
def admin_request_connect():
    if not current_user.is_admin:
        return redirect(url_for('index'))

    pc_id = request.form.get('pc_id', type=int)
    pc = db.session.get(PC, pc_id) if pc_id else None
    if not pc:
        flash('Invalid PC selected.', 'error')
        return redirect(url_for('index'))

    raw_ip = (request.form.get('connect_ip') or '').strip()
    connect_ip = normalize_lan_ip(raw_ip)
    if not connect_ip:
        flash('Invalid target LAN IP.', 'error')
        return redirect(url_for('index'))
    if ":" not in connect_ip and connect_ip in get_gateway_ipv4_set():
        flash('Gateway IP cannot be assigned to a PC target.', 'error')
        return redirect(url_for('index'))

    raw_port = (request.form.get('connect_port') or '').strip()
    connect_port = normalize_agent_port(raw_port) if raw_port else None
    if raw_port and connect_port is None:
        flash('Invalid agent port.', 'error')
        return redirect(url_for('index'))

    pc.lan_ip = connect_ip
    if connect_port is not None:
        pc.lan_port = connect_port

    db.session.add(AdminLog(
        admin_name=current_user.username,
        action=(
            f"Saved/connect target for {pc.name}: "
            f"{connect_ip}" + (f":{connect_port}" if connect_port else "")
        )
    ))
    db.session.commit()

    payload = {
        "requested_by": current_user.username,
        "target_ip": connect_ip,
        "target_port": connect_port or pc.lan_port or normalize_agent_port(os.getenv("LAN_AGENT_DEFAULT_PORT", "5001")) or 5001,
        "skip_user_approval": True,
    }
    ok, message = send_lan_command(pc.name, "connect_request", payload)

    db.session.add(AdminLog(
        admin_name=current_user.username,
        action=f"Connect request for {pc.name}: {message}"
    ))
    db.session.commit()

    flash(
        f"{pc.name} target saved to {connect_ip}" + (f":{connect_port}" if connect_port else "") + f". {message}",
        'success' if ok else 'error'
    )
    return redirect(url_for('index'))


@app.route('/admin/clear_pc_commands/<int:pc_id>', methods=['POST'])
@login_required
def admin_clear_pc_commands(pc_id):
    if not current_user.is_admin:
        return redirect(url_for('index'))

    pc = db.session.get(PC, pc_id)
    if not pc:
        flash('PC not found.', 'error')
        return redirect(url_for('index'))

    pending_commands = LanCommand.query.filter(
        LanCommand.pc_name == pc.name,
        LanCommand.status.in_(["queued", "sent"])
    ).all()

    if not pending_commands:
        flash(f'No pending commands for {pc.name}.', 'info')
        return redirect(url_for('index'))

    now_dt = datetime.now()
    cleared_count = 0
    for cmd in pending_commands:
        cmd.status = "cancelled"
        cmd.completed_at = now_dt
        cmd.result_message = "Cancelled by admin"
        cleared_count += 1

    db.session.add(AdminLog(
        admin_name=current_user.username,
        action=f"Cleared {cleared_count} pending LAN command(s) for {pc.name}"
    ))
    db.session.commit()

    flash(f'Cleared {cleared_count} pending command(s) for {pc.name}.', 'success')
    return redirect(url_for('index'))


@app.route('/pc_command', methods=['POST'])
@login_required
def pc_command():
    if not current_user.is_admin:
        return redirect(url_for('index'))

    pc_id = request.form.get('pc_id', type=int)
    command = (request.form.get('command') or '').strip().lower()
    reason = (request.form.get('reason') or '').strip()
    pc = db.session.get(PC, pc_id) if pc_id else None

    if not pc:
        flash('Invalid PC selected.', 'error')
        return redirect(url_for('index'))

    if command not in ALLOWED_LAN_COMMANDS:
        flash('Invalid command.', 'error')
        return redirect(url_for('index'))

    if command == 'wake':
        if not pc.mac_address or not send_wake_packet(pc.mac_address, pc.lan_ip):
            flash('Wake-on-LAN requires a saved MAC address and a reachable LAN.', 'error')
            return redirect(url_for('index'))
        flash(f'Wake packet sent to {pc.name}.', 'success')
        return redirect(url_for('index'))
    if not is_pc_online(pc, datetime.now(), 45):
        flash(f'{pc.name} is offline. This action requires an online agent.', 'error')
        return redirect(url_for('index'))

    payload = {
        "requested_by": current_user.username,
        "skip_user_approval": command in {"lock", "restart", "shutdown"}
    }
    if reason:
        payload["reason"] = reason

    ok, message = send_lan_command(pc.name, command, payload)
    db.session.add(AdminLog(admin_name=current_user.username, action=f"LAN command '{command}' to {pc.name}: {message}"))
    db.session.commit()

    flash(message if ok else f'Command failed: {message}', 'success' if ok else 'error')
    return redirect(url_for('index'))


@app.route('/api/pc-command', methods=['POST'])
@login_required
def api_pc_command():
    if not current_user.is_admin:
        return jsonify({"ok": False, "error": "admin-only endpoint"}), 403

    data = request.get_json(silent=True) or {}
    pc_name = str(data.get("pc_name", "")).strip()
    command = str(data.get("command", "")).strip().lower()
    payload = data.get("payload", {})

    if not pc_name:
        return jsonify({"ok": False, "error": "pc_name is required"}), 400
    if command not in ALLOWED_LAN_COMMANDS:
        return jsonify({
            "ok": False,
            "error": "Invalid command",
            "allowed_commands": sorted(ALLOWED_LAN_COMMANDS)
        }), 400
    pc = PC.query.filter_by(name=pc_name).first()
    if not pc:
        return jsonify({'ok': False, 'error': 'unknown PC'}), 404
    if command == 'wake':
        if not pc.mac_address or not send_wake_packet(pc.mac_address, pc.lan_ip):
            return jsonify({'ok': False, 'error': 'Wake-on-LAN requires a saved MAC address'}), 409
        return jsonify({'ok': True, 'message': f'Wake packet sent to {pc.name}'}), 200
    if command in {'lock', 'restart', 'shutdown'} and not is_pc_online(pc, datetime.now(), 45):
        return jsonify({'ok': False, 'error': 'PC is offline'}), 409
    if payload is not None and not isinstance(payload, dict):
        return jsonify({"ok": False, "error": "payload must be an object"}), 400

    payload_data = dict(payload or {})
    payload_data.setdefault("requested_by", current_user.username)
    if command in {"lock", "restart", "shutdown"}:
        payload_data["skip_user_approval"] = True

    ok, message = send_lan_command(pc_name, command, payload_data)
    db.session.add(AdminLog(admin_name=current_user.username, action=f"API LAN command '{command}' to {pc_name}: {message}"))
    db.session.commit()

    if not ok:
        return jsonify({"ok": False, "error": message}), 502
    return jsonify({"ok": True, "message": message, "pc_name": pc_name, "command": command}), 200


@app.route('/start_session/<int:pc_id>/<int:user_id>')
@login_required
def start_session(pc_id, user_id):
    if not current_user.is_admin: return redirect(url_for('index'))
    user = db.session.get(User, user_id)
    pc = db.session.get(PC, pc_id)
    if not user or not pc:
        flash('Invalid user or PC.', 'error')
        return redirect(url_for('index'))
    existing_active = Session.query.filter_by(user_id=user.id, end_time=None).first()
    if existing_active:
        flash('User already has an active session.', 'error')
        return redirect(url_for('index'))
    if pc.is_occupied:
        flash('PC is already occupied.', 'error')
        return redirect(url_for('index'))
    new_session = Session(user_id=user.id, pc_id=pc.id)
    db.session.add(new_session)
    pc.is_occupied = True
    db.session.add(AdminLog(admin_name=current_user.username, action=f"Started session for {user.username} on {pc.name}"))
    db.session.commit()
    flash(f'Session started for {user.username} on {pc.name}.', 'success')
    return redirect(url_for('index'))


@app.route('/end_session/<int:session_id>')
@login_required
def end_session(session_id):
    if not current_user.is_admin: return redirect(url_for('index'))
    session = db.session.get(Session, session_id)
    if not session: return redirect(url_for('index'))
    finalize_session(session)
    db.session.add(AdminLog(admin_name=current_user.username, action=f"Ended session #{session.id}"))
    db.session.commit()
    flash('Session ended.', 'info')
    return redirect(url_for('index'))


@app.route('/force_stop_user/<int:user_id>')
@login_required
def force_stop_user(user_id):
    if not current_user.is_admin:
        return redirect(url_for('index'))

    user = db.session.get(User, user_id)
    if not user:
        flash('User not found.', 'error')
        return redirect(url_for('index'))

    active_sessions = Session.query.filter_by(user_id=user_id, end_time=None).all()
    if not active_sessions:
        flash(f'No active session for {user.username}.', 'info')
        return redirect(url_for('index'))

    for session in active_sessions:
        finalize_session(session)

    db.session.add(AdminLog(
        admin_name=current_user.username,
        action=f"Force-stopped {len(active_sessions)} active session(s) for {user.username}"
    ))
    db.session.commit()
    flash(f'Force-stopped {user.username}.', 'success')
    return redirect(url_for('index'))


@app.route('/api/admin/force-stop-user', methods=['POST'])
@login_required
def api_force_stop_user():
    if not current_user.is_admin:
        return jsonify({"ok": False, "error": "admin-only endpoint"}), 403

    data = request.get_json(silent=True) or {}
    user_id = data.get("user_id")
    username = str(data.get("username", "")).strip()

    user = None
    if user_id is not None:
        try:
            user = db.session.get(User, int(user_id))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "user_id must be an integer"}), 400
    elif username:
        user = User.query.filter_by(username=username).first()
    else:
        return jsonify({"ok": False, "error": "provide user_id or username"}), 400

    if not user:
        return jsonify({"ok": False, "error": "user not found"}), 404

    active_sessions = Session.query.filter_by(user_id=user.id, end_time=None).all()
    if not active_sessions:
        return jsonify({"ok": True, "message": "No active sessions", "stopped_sessions": 0, "username": user.username}), 200

    for session in active_sessions:
        finalize_session(session)

    db.session.add(AdminLog(
        admin_name=current_user.username,
        action=f"API force-stopped {len(active_sessions)} active session(s) for {user.username}"
    ))
    db.session.commit()

    return jsonify({
        "ok": True,
        "message": "User force-stopped",
        "username": user.username,
        "stopped_sessions": len(active_sessions)
    }), 200


@app.route('/api/admin/lan-discovery', methods=['GET'])
@login_required
def api_admin_lan_discovery():
    if not current_user.is_admin:
        return jsonify({"ok": False, "error": "admin-only endpoint"}), 403

    pcs = PC.query.order_by(PC.id.asc()).all()
    now_dt = datetime.now()
    online_window_seconds = get_agent_online_window_seconds()
    pending_counts = {}
    for cmd in LanCommand.query.filter(LanCommand.status.in_(["queued", "sent"])).all():
        pending_counts[cmd.pc_name] = pending_counts.get(cmd.pc_name, 0) + 1
    discovered_all = discover_lan_addresses()
    gateway_ips = get_default_gateway_ips()
    force_scan = str(request.args.get("force_scan", "")).strip().lower() in {"1", "true", "yes"}
    fast_mode = str(request.args.get("fast", "")).strip().lower() in {"1", "true", "yes"}
    return jsonify({
        "ok": True,
        "local_ips": get_local_lan_addresses(),
        "discovered_ips": discovered_all,
        "gateway_ips": gateway_ips,
        "discovered_pc_ips": [ip for ip in discovered_all if ip not in set(gateway_ips)],
        "lan_summary": build_primary_ipv4_network_summary(),
        "gateway_scan": get_gateway_client_scan(force=force_scan, non_blocking=(not force_scan and fast_mode)),
        "pc_assignments": [{
            "pc_id": pc.id,
            "pc_name": pc.name,
            "lan_ip": pc.lan_ip,
            "lan_port": pc.lan_port,
            "room": pc.room or room_for_ip(pc.lan_ip),
            "last_agent_seen_at": pc.last_agent_seen_at.isoformat() if pc.last_agent_seen_at else None,
            "online_since_at": pc.online_since_at.isoformat() if pc.online_since_at else None,
            "online": is_pc_online(pc, now_dt, online_window_seconds),
            "queued_count": pending_counts.get(pc.name, 0)
        } for pc in pcs]
    }), 200


@app.route('/api/admin/auto-assign-ips', methods=['POST'])
@login_required
def api_admin_auto_assign_ips():
    if not current_user.is_admin:
        return jsonify({"ok": False, "error": "admin-only endpoint"}), 403

    discovered_ipv4 = get_assignable_pc_ipv4_addresses(online_only=True)
    detected_for_sync = set(discovered_ipv4)
    cleared = clear_undetected_pc_ips(detected_for_sync)

    if not discovered_ipv4 and not cleared:
        return jsonify({"ok": False, "error": "no online LAN IPv4 PCs detected"}), 404

    pcs = PC.query.order_by(PC.id.asc()).all()
    already_used = {pc.lan_ip for pc in pcs if pc.lan_ip}
    available = [ip for ip in discovered_ipv4 if ip not in already_used]

    assigned = []
    for pc in pcs:
        if pc.lan_ip or not available:
            continue
        ip = available.pop(0)
        pc.lan_ip = ip
        assigned.append({"pc_id": pc.id, "pc_name": pc.name, "lan_ip": ip})

    db.session.add(AdminLog(
        admin_name=current_user.username,
        action=f"API auto-assign LAN online sync: cleared {len(cleared)} offline/stale IP(s), assigned {len(assigned)} online IP(s)"
    ))
    db.session.commit()
    return jsonify({
        "ok": True,
        "cleared_count": len(cleared),
        "cleared": cleared,
        "assigned_count": len(assigned),
        "assigned": assigned
    }), 200


@app.route('/api/agent/register-lan', methods=['POST'])
def api_agent_register_lan():
    if not agent_request_allowed():
        return jsonify({'ok': False, 'error': 'HTTPS and the configured LAN subnet are required'}), 403
    enrollment_key = get_lan_agent_token()
    supplied_key = request.headers.get('X-Enrollment-Key', '').strip()
    if not enrollment_key or not secrets.compare_digest(supplied_key, enrollment_key):
        return jsonify({'ok': False, 'error': 'invalid enrollment key'}), 401
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'ok': False, 'error': 'a JSON object is required'}), 400
    pc_name = str(data.get('pc_name') or '').strip()
    mac = re.sub(r'[^0-9A-Fa-f]', '', str(data.get('mac_address') or '')).upper()
    if not pc_name or len(pc_name) > 20 or not re.fullmatch(r'[0-9A-F]{12}', mac):
        return jsonify({'ok': False, 'error': 'valid saved PC name and MAC address are required'}), 400
    with PC_REGISTRATION_LOCK:
        pc = PC.query.filter_by(name=pc_name).first()
        if not pc:
            return jsonify({'ok': False, 'error': 'PC must be saved by an administrator before enrollment'}), 403
        duplicate_mac = PC.query.filter(PC.mac_address == ':'.join(mac[i:i+2] for i in range(0, 12, 2)), PC.id != pc.id).first()
        if duplicate_mac:
            return jsonify({'ok': False, 'error': 'this PC is already enrolled under another record'}), 409
        formatted_mac = ':'.join(mac[i:i+2] for i in range(0, 12, 2))
        if pc.mac_address and pc.mac_address.lower() != formatted_mac.lower():
            return jsonify({'ok': False, 'error': 'PC name and MAC do not match the saved PC record'}), 409
        token = secrets.token_urlsafe(40)
        pc.agent_token_hash = hashlib.sha256(token.encode('utf-8')).hexdigest()
        pc.mac_address = formatted_mac
        detected_ip = normalize_lan_ip(request.remote_addr or '')
        if detected_ip:
            pc.lan_ip = detected_ip
            pc.lan_port = normalize_agent_port(os.getenv('LAN_AGENT_DEFAULT_PORT', '5001'))
            pc.room = room_for_ip(detected_ip) or pc.room
        mark_pc_agent_seen(pc)
        db.session.add(AdminLog(admin_name=f'agent:{pc_name}', action=f'Enrolled LAN agent for {pc.name} ({formatted_mac})'))
        db.session.commit()
    return jsonify({'ok': True, 'pc_name': pc.name, 'agent_token': token}), 200


@app.route('/api/agent/pull-command', methods=['POST'])
def api_agent_pull_command():
    pc = authenticated_lan_pc()
    if not pc:
        return jsonify({'ok': False, 'error': 'unknown or unauthorized agent'}), 401
    mark_pc_agent_seen(pc)
    caller_ip = normalize_lan_ip(request.remote_addr or '')
    if caller_ip and pc.lan_ip != caller_ip:
        pc.lan_ip = caller_ip
        pc.room = room_for_ip(caller_ip) or pc.room
    db.session.commit()
    cmd = pick_next_lan_command_for_names([pc.name])
    if cmd is None:
        return jsonify({'ok': True, 'no_command': True}), 200
    try:
        payload = json.loads(cmd.payload_json or '{}')
    except (TypeError, ValueError):
        payload = {}
    return jsonify({'ok': True, 'no_command': False, 'command_id': cmd.id,
        'pc_name': pc.name, 'command': cmd.command, 'payload': payload}), 200


@app.route('/api/agent/ack-command', methods=['POST'])
def api_agent_ack_command():
    pc = authenticated_lan_pc()
    if not pc:
        return jsonify({'ok': False, 'error': 'unknown or unauthorized agent'}), 401
    data = request.get_json(silent=True) or {}
    try:
        command_id = int(data.get('command_id'))
    except (TypeError, ValueError):
        return jsonify({'ok': False, 'error': 'command_id must be an integer'}), 400
    cmd = db.session.get(LanCommand, command_id)
    if not cmd or cmd.pc_name != pc.name:
        return jsonify({'ok': False, 'error': 'command identity mismatch'}), 403
    ok_flag = bool(data.get('ok', False))
    message = str(data.get('message', '')).strip()[:500]
    mark_pc_agent_seen(pc)
    diagnostics = data.get('diagnostics')
    if isinstance(diagnostics, dict):
        pc.motherboard = str(diagnostics.get('motherboard') or diagnostics.get('mainboard') or '')[:255] or pc.motherboard
        pc.ram_type = str(diagnostics.get('ram_type') or '')[:80] or pc.ram_type
        pc.ram_capacity = str(diagnostics.get('ram_capacity') or diagnostics.get('ram_size') or '')[:80] or pc.ram_capacity
        if isinstance(diagnostics.get('error_logs'), list):
            pc.error_logs = json.dumps(diagnostics['error_logs'][:100], ensure_ascii=False)[:50000]
        pc.hardware_scanned_at = datetime.now()
    cmd.status = 'done' if ok_flag else 'failed'
    cmd.completed_at = datetime.now()
    cmd.result_message = message or ('ok' if ok_flag else 'failed')
    db.session.add(AdminLog(admin_name=f'agent:{pc.name}', action=f'Ack LAN command #{cmd.id} ({cmd.command}) -> {cmd.status}: {cmd.result_message}'))
    db.session.commit()
    return jsonify({'ok': True, 'command_id': cmd.id, 'status': cmd.status}), 200


if __name__ == '__main__':
    # Suppress Flask verbose logging
    import logging
    log = logging.getLogger('werkzeug')
    log.setLevel(logging.ERROR)
    
    with app.app_context():
        initialize_database()

    run_mode = os.getenv('TECHPULSE_MODE', 'local').strip().lower()
    if run_mode == 'local':
        app_host = '127.0.0.1'
        app_port = 5000
        app_url = f'http://127.0.0.1:{app_port}'
        tls_context = None
        print(f'TechPulse mode: Local development (this PC only)\nOpen: {app_url}', flush=True)
    elif run_mode == 'lan':
        app_host = str(LAN_AGENT_CONFIG.get('server_bind_ip') or '').strip()
        if not app_host:
            raise RuntimeError('LAN server address is missing from lan_agent_config.json.')
        app_port = int(LAN_AGENT_CONFIG.get('server_port') or os.getenv('APP_PORT') or '5000')

        def configured_path(config_key):
            configured = str(LAN_AGENT_CONFIG.get(config_key) or '').strip()
            if not configured:
                return ''
            path = configured if os.path.isabs(configured) else os.path.join(basedir, configured)
            return os.path.abspath(path)

        cert_path = configured_path('tls_cert')
        key_path = configured_path('tls_key')
        if not (cert_path and key_path and os.path.isfile(cert_path) and os.path.isfile(key_path)):
            raise RuntimeError(
                'LAN HTTPS certificate or key is missing. Run setup_lan_server_tls.ps1 '
                'from the PythonProject folder before starting LAN mode.'
            )
        tls_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls_context.minimum_version = ssl.TLSVersion.TLSv1_2
        tls_context.load_cert_chain(certfile=cert_path, keyfile=key_path)
        app_url = f'https://{app_host}:{app_port}'
        print(f'TechPulse mode: LAN (HTTPS, debug off)\nOpen: {app_url}', flush=True)
    else:
        raise RuntimeError("Invalid TECHPULSE_MODE. Use 'local' or 'lan'.")

    app.run(host=app_host, port=app_port, debug=False, use_reloader=False,
            threaded=True, ssl_context=tls_context)
