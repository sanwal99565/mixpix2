"""Professional-Conversion Account Bot — SINGLE FILE (sab kuch isi me).

Chalane ke liye:
    python profbot\\bot.py

SETUP (ek baar):
  1) Telegram par @BotFather se NAYA bot banao → token copy karo.
  2) Project root me .env file banao (repo me `.env.example` dekh lo):
       BOT_TOKEN=<token>
       ADMIN_IDS=<apni telegram numeric id>     # bot ko /myid bhejo to pata chal jayegi
     (Ya hosting platform par yahi env vars set kar do.)
  3) Chalao:  python profbot\\bot.py

  NOTE: .env file .gitignore me hai — GitHub par push nahi hogi (token safe rahega).

Flow:
  ADMIN : /admin panel → txt file bhejkar accounts add, /stats, /get (done txt),
          /errors (problem txt), /users, /adduser <id>, /removeuser <id>, /release <id>,
          proof approve/reject, /setpoints <n>, /setrate <₹>, /wallets,
          /cleartasks (saare tasks/accounts delete — confirm ke saath)
  USER  : /start → (admin approve karega) → "Get Account" → id+pass (copy) →
          "Get OTP" (jab chahe, task done hone tak) → "Task Done" → screenshot (proof)
          bhejo → admin approve karega → wallet me points add → next account
          ("Problem" dabane par account admin ko submit ho jata hai)

WALLET / POINTS:
  Har account par user kaam karke "✅ Task Done" dabata hai, phir kaam ka screenshot
  bhejta hai. Bot wo screenshot admin ko Approve/Reject buttons ke saath bhejta hai.
  Admin "✅ Approve" kare to hi account done hota hai aur user ke wallet me points
  add hote hain (per-task points aur ₹ rate admin set karta hai: /setpoints , /setrate).

Sab kuch ek hi file: config + TOTP + Telegram API + SQLite storage + bot logic.
Dependencies: python-dotenv (.env ke liye) — `pip install -r profbot/requirements.txt`
Baaki sab Python standard library (urllib, sqlite3, hmac...) hai.
"""
import base64
import hashlib
import hmac
import html
import json
import os
import re
import sqlite3
import struct
import threading
import time
import traceback
import urllib.error
import urllib.request
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

# ================== CONFIG ==================
BASE_DIR = Path(__file__).resolve().parent

# --- .env loading ---
# python-dotenv mile to wahi use karo, warna built-in chhota loader (fallback).
try:
    from dotenv import load_dotenv as _dotenv_load
except ImportError:
    _dotenv_load = None


def _load_env_file(path: Path):
    """Fallback .env loader (jab python-dotenv install na ho). Pehle se set env override nahi."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v


def load_env():
    """profbot/.env aur project root .env dono load karo (existing env vars override nahi)."""
    for p in (BASE_DIR / ".env", BASE_DIR.parent / ".env"):
        if _dotenv_load:
            _dotenv_load(p)          # default: existing env vars ko override nahi karta
        else:
            _load_env_file(p)


# Hosting par seedhe platform ke env vars (BOT_TOKEN, ADMIN_IDS) bhi set kar sakte ho.
load_env()

# Naya bot token (BotFather) — .env / env var se
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()

# Admin telegram numeric ids — comma ya space se alag kar sakte ho
ADMIN_IDS = {int(x) for x in re.split(r"[,\s]+", os.environ.get("ADMIN_IDS", "")) if x.strip().isdigit()}

DATA_DIR = BASE_DIR / "data"
EXPORT_DIR = DATA_DIR / "exports"
DATA_DIR.mkdir(exist_ok=True)
EXPORT_DIR.mkdir(exist_ok=True)

DB_PATH = DATA_DIR / "profbot.db"

# ---- OTP ----
OTP_PERIOD = 30     # seconds (standard TOTP)
OTP_DIGITS = 6


# ================== TOTP (RFC 6238) ==================
def base32_decode(secret: str) -> bytes:
    """Base32 secret → bytes. Spaces/padding/grouping handle karta hai."""
    s = (secret or "").strip().replace(" ", "").replace("-", "").upper()
    s = s.rstrip("=")
    if not s:
        raise ValueError("empty 2FA secret")
    pad = "=" * ((8 - len(s) % 8) % 8)
    return base64.b32decode(s + pad)


def totp(secret: str, digits: int = None, period: int = None, when: float = None) -> str:
    """Current OTP string (default 6 digits / 30s)."""
    digits = digits or OTP_DIGITS
    period = period or OTP_PERIOD
    key = base32_decode(secret)
    counter = int((when if when is not None else time.time()) // period)
    msg = struct.pack(">Q", counter)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    off = digest[-1] & 0x0F
    code = struct.unpack(">I", digest[off:off + 4])[0] & 0x7FFFFFFF
    return str(code % (10 ** digits)).zfill(digits)


def totp_with_remaining(secret: str, digits: int = None, period: int = None):
    """Return (otp, seconds_remaining) — user ko batane ke liye kitna time bacha hai."""
    period = period or OTP_PERIOD
    now = time.time()
    remaining = period - int(now % period)
    return totp(secret, digits, period, now), remaining


# ================== TELEGRAM API CLIENT ==================
class TelegramError(Exception):
    pass


class Telegram:
    def __init__(self, token: str):
        self.token = token
        self.base = f"https://api.telegram.org/bot{token}"
        self.file_base = f"https://api.telegram.org/file/bot{token}"

    # ---------- core ----------
    # Transient network glitches (connection reset, timeout, DNS blip) par retry karo,
    # taki ek hi network hiccup se update flow (jaise approve) na ruke.
    # URLError/ConnectionResetError/TimeoutError sab OSError ke subclass hain.
    _RETRYABLE = (urllib.error.URLError, ConnectionResetError, ConnectionError,
                  TimeoutError, OSError)

    def call(self, method: str, params: dict = None, timeout: int = 60, retries: int = 3):
        url = f"{self.base}/{method}"
        data = None
        headers = {}
        if params is not None:
            data = json.dumps(params).encode("utf-8")
            headers["Content-Type"] = "application/json"

        last_err = None
        for attempt in range(retries):
            req = urllib.request.Request(url, data=data, headers=headers, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    res = json.loads(resp.read().decode("utf-8"))
                if not res.get("ok"):
                    raise TelegramError(f"{method} failed: {res}")
                return res.get("result")
            except TelegramError:
                raise  # API-level error (bad request etc.) — retry se fayda nahi
            except self._RETRYABLE as e:
                last_err = e
                if attempt < retries - 1:
                    time.sleep(0.8 * (2 ** attempt))  # 0.8s, 1.6s backoff
                    continue
                raise
        raise last_err if last_err else TelegramError(f"{method} failed")

    # ---------- updates ----------
    def get_updates(self, offset=None, timeout: int = 30):
        params = {"timeout": timeout, "allowed_updates": ["message", "callback_query"]}
        if offset is not None:
            params["offset"] = offset
        return self.call("getUpdates", params, timeout=timeout + 20)

    def get_me(self):
        return self.call("getMe")

    # ---------- sending ----------
    def send_message(self, chat_id, text: str, reply_markup: dict = None, parse_mode: str = None):
        params = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
        if parse_mode:
            params["parse_mode"] = parse_mode
        if reply_markup:
            params["reply_markup"] = reply_markup
        return self.call("sendMessage", params)

    def edit_message_text(self, chat_id, message_id, text: str, reply_markup: dict = None,
                          parse_mode: str = None):
        params = {"chat_id": chat_id, "message_id": message_id, "text": text}
        if parse_mode:
            params["parse_mode"] = parse_mode
        if reply_markup is not None:
            params["reply_markup"] = reply_markup
        try:
            return self.call("editMessageText", params)
        except Exception:
            return None

    def answer_callback(self, callback_id, text: str = None, show_alert: bool = False):
        # Ye purely cosmetic call hai (spinner band karna / toast) — ismein kabhi bhi
        # exception na aaye, warna asli kaam (jaise approve → points) ruk jayega.
        params = {"callback_query_id": callback_id}
        if text:
            params["text"] = text
        if show_alert:
            params["show_alert"] = True
        try:
            return self.call("answerCallbackQuery", params)
        except Exception:
            return None

    def send_chat_action(self, chat_id, action: str = "typing"):
        try:
            return self.call("sendChatAction", {"chat_id": chat_id, "action": action})
        except Exception:
            return None

    # ---------- files ----------
    def get_file_path(self, file_id: str) -> str:
        res = self.call("getFile", {"file_id": file_id})
        return res["file_path"]

    def download_file(self, file_id: str) -> bytes:
        fp = self.get_file_path(file_id)
        url = f"{self.file_base}/{fp}"
        with urllib.request.urlopen(url, timeout=120) as resp:
            return resp.read()

    def send_document(self, chat_id, file_path, caption: str = None):
        file_path = Path(file_path)
        content = file_path.read_bytes()
        boundary = "----profbot" + uuid.uuid4().hex

        def _field(name, value):
            return (f"--{boundary}\r\n"
                    f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                    f"{value}\r\n").encode("utf-8")

        body = b""
        body += _field("chat_id", str(chat_id))
        if caption:
            body += _field("caption", caption)
        body += (f"--{boundary}\r\n"
                 f'Content-Disposition: form-data; name="document"; '
                 f'filename="{file_path.name}"\r\n'
                 f"Content-Type: text/plain\r\n\r\n").encode("utf-8")
        body += content
        body += f"\r\n--{boundary}--\r\n".encode("utf-8")

        req = urllib.request.Request(
            f"{self.base}/sendDocument", data=body, method="POST",
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
        with urllib.request.urlopen(req, timeout=180) as resp:
            res = json.loads(resp.read().decode("utf-8"))
        if not res.get("ok"):
            raise TelegramError(f"sendDocument failed: {res}")
        return res.get("result")

    # ---------- forward by file_id (koi upload nahi — Telegram ka file_id reuse) ----------
    def send_photo(self, chat_id, photo: str, caption: str = None, reply_markup: dict = None):
        params = {"chat_id": chat_id, "photo": photo}
        if caption:
            params["caption"] = caption[:1024]
        if reply_markup:
            params["reply_markup"] = reply_markup
        return self.call("sendPhoto", params)

    def send_document_by_id(self, chat_id, document: str, caption: str = None, reply_markup: dict = None):
        params = {"chat_id": chat_id, "document": document}
        if caption:
            params["caption"] = caption[:1024]
        if reply_markup:
            params["reply_markup"] = reply_markup
        return self.call("sendDocument", params)


tg = Telegram(BOT_TOKEN)


# ================== STORAGE (SQLite) ==================
# Tables:
#   users    → telegram users (approval + display info)
#   accounts → account pool (username/password/2FA secret) + status/assignment
# Account status flow:  available → assigned → done → archived

_db_lock = threading.Lock()


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


@contextmanager
def _conn():
    c = sqlite3.connect(str(DB_PATH), timeout=30)
    c.row_factory = sqlite3.Row
    try:
        yield c
        c.commit()
    finally:
        c.close()


def db_init():
    with _conn() as c:
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                telegram_id  INTEGER PRIMARY KEY,
                username     TEXT,
                first_name   TEXT,
                approved     INTEGER DEFAULT 0,
                blocked      INTEGER DEFAULT 0,
                requested_at TEXT,
                added_at     TEXT
            );

            CREATE TABLE IF NOT EXISTS accounts (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                username     TEXT UNIQUE,
                password     TEXT,
                twofa_secret TEXT,
                session_id   TEXT,
                email        TEXT,
                status       TEXT DEFAULT 'available',
                assigned_to  INTEGER,
                assigned_at  TEXT,
                done_by      INTEGER,
                done_at      TEXT,
                error_by     INTEGER,
                error_at     TEXT,
                added_at     TEXT
            );

            CREATE INDEX IF NOT EXISTS idx_accounts_status ON accounts(status);
            CREATE INDEX IF NOT EXISTS idx_accounts_assigned ON accounts(assigned_to);

            -- ---- proof-of-work (screenshot) submissions ----
            CREATE TABLE IF NOT EXISTS submissions (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id     INTEGER,
                account_id  INTEGER,
                username    TEXT,
                file_id     TEXT,
                kind        TEXT DEFAULT 'photo',
                status      TEXT DEFAULT 'pending',
                points      INTEGER DEFAULT 0,
                reason      TEXT,
                created_at  TEXT,
                reviewed_at TEXT,
                reviewed_by INTEGER
            );
            CREATE INDEX IF NOT EXISTS idx_sub_status ON submissions(status);
            CREATE INDEX IF NOT EXISTS idx_sub_user ON submissions(user_id);

            -- ---- wallet ledger (har point movement ka record) ----
            CREATE TABLE IF NOT EXISTS wallet_log (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id       INTEGER,
                delta         INTEGER,
                reason        TEXT,
                submission_id INTEGER,
                at            TEXT
            );

            -- ---- settings (points_per_task, rupee_per_point ...) ----
            CREATE TABLE IF NOT EXISTS settings (
                key   TEXT PRIMARY KEY,
                value TEXT
            );
            """
        )
        # purane DB par naye columns (migration)
        ucols = {r["name"] for r in c.execute("PRAGMA table_info(users)").fetchall()}
        if "points" not in ucols:
            c.execute("ALTER TABLE users ADD COLUMN points INTEGER DEFAULT 0")
        if "await_proof" not in ucols:
            c.execute("ALTER TABLE users ADD COLUMN await_proof INTEGER DEFAULT 0")


# ---------- users ----------
def upsert_user(tid: int, username: str = "", first_name: str = ""):
    with _db_lock, _conn() as c:
        row = c.execute("SELECT telegram_id FROM users WHERE telegram_id=?", (tid,)).fetchone()
        if row:
            c.execute("UPDATE users SET username=?, first_name=? WHERE telegram_id=?",
                      (username, first_name, tid))
        else:
            c.execute(
                "INSERT INTO users(telegram_id, username, first_name, approved, requested_at, added_at) "
                "VALUES(?,?,?,0,?,?)",
                (tid, username, first_name, now_str(), now_str()),
            )


def get_user(tid: int):
    with _conn() as c:
        r = c.execute("SELECT * FROM users WHERE telegram_id=?", (tid,)).fetchone()
        return dict(r) if r else None


def is_approved(tid: int) -> bool:
    with _conn() as c:
        r = c.execute("SELECT approved FROM users WHERE telegram_id=?", (tid,)).fetchone()
        return bool(r and r["approved"])


def set_approved(tid: int, approved: bool, username: str = "", first_name: str = ""):
    with _db_lock, _conn() as c:
        row = c.execute("SELECT telegram_id FROM users WHERE telegram_id=?", (tid,)).fetchone()
        if row:
            c.execute("UPDATE users SET approved=?, blocked=0 WHERE telegram_id=?",
                      (1 if approved else 0, tid))
        else:
            c.execute(
                "INSERT INTO users(telegram_id, username, first_name, approved, added_at) "
                "VALUES(?,?,?,?,?)",
                (tid, username, first_name, 1 if approved else 0, now_str()),
            )


def remove_user(tid: int) -> bool:
    with _db_lock, _conn() as c:
        cur = c.execute("DELETE FROM users WHERE telegram_id=?", (tid,))
        return cur.rowcount > 0


def list_users():
    with _conn() as c:
        rows = c.execute("SELECT * FROM users ORDER BY approved DESC, added_at").fetchall()
        return [dict(r) for r in rows]


# ---------- settings ----------
DEFAULT_POINTS_PER_TASK = 1
DEFAULT_RUPEE_PER_POINT = 1.0


def get_setting(key: str, default: str = "") -> str:
    with _conn() as c:
        r = c.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return r["value"] if r else default


def set_setting(key: str, value):
    with _db_lock, _conn() as c:
        c.execute("INSERT OR REPLACE INTO settings(key, value) VALUES(?,?)", (key, str(value)))


def points_per_task() -> int:
    """Ek approved task par kitne points — admin set karta hai (/setpoints)."""
    try:
        return max(0, int(float(get_setting("points_per_task", DEFAULT_POINTS_PER_TASK))))
    except (TypeError, ValueError):
        return DEFAULT_POINTS_PER_TASK


def rupee_per_point() -> float:
    """1 point = kitne rupees — admin set karta hai (/setrate)."""
    try:
        return float(get_setting("rupee_per_point", DEFAULT_RUPEE_PER_POINT))
    except (TypeError, ValueError):
        return DEFAULT_RUPEE_PER_POINT


# ---------- wallet ----------
def get_points(tid: int) -> int:
    with _conn() as c:
        r = c.execute("SELECT points FROM users WHERE telegram_id=?", (tid,)).fetchone()
        return int(r["points"] or 0) if r else 0


def add_points(tid: int, delta: int, reason: str = "", submission_id: int = None) -> int:
    """Points add (+) / minus (-) karo, ledger me entry, naya balance return."""
    with _db_lock, _conn() as c:
        cur = c.execute("UPDATE users SET points=COALESCE(points,0)+? WHERE telegram_id=?", (delta, tid))
        if cur.rowcount == 0:
            c.execute("INSERT INTO users(telegram_id, approved, points, added_at) VALUES(?,1,?,?)",
                      (tid, delta, now_str()))
        c.execute("INSERT INTO wallet_log(user_id, delta, reason, submission_id, at) VALUES(?,?,?,?,?)",
                  (tid, delta, reason, submission_id, now_str()))
        r = c.execute("SELECT points FROM users WHERE telegram_id=?", (tid,)).fetchone()
        return int(r["points"] or 0)


def wallet_history(tid: int, limit: int = 10) -> list:
    with _conn() as c:
        rows = c.execute("SELECT * FROM wallet_log WHERE user_id=? ORDER BY id DESC LIMIT ?",
                         (tid, limit)).fetchall()
        return [dict(r) for r in rows]


def top_wallets() -> list:
    """[(telegram_id, username, first_name, points), ...] — points wale users."""
    with _conn() as c:
        rows = c.execute(
            "SELECT telegram_id, username, first_name, COALESCE(points,0) AS p FROM users "
            "WHERE COALESCE(points,0) <> 0 ORDER BY p DESC"
        ).fetchall()
        return [dict(r) for r in rows]


# ---------- submissions (proof of task completion) ----------
def set_await_proof(tid: int, on: bool):
    """User se screenshot ka wait kar rahe hain?"""
    with _db_lock, _conn() as c:
        c.execute("UPDATE users SET await_proof=? WHERE telegram_id=?", (1 if on else 0, tid))


def is_awaiting_proof(tid: int) -> bool:
    with _conn() as c:
        r = c.execute("SELECT await_proof FROM users WHERE telegram_id=?", (tid,)).fetchone()
        return bool(r and r["await_proof"])


def create_submission(tid: int, acc: dict, file_id: str, kind: str = "photo") -> int:
    with _db_lock, _conn() as c:
        cur = c.execute(
            "INSERT INTO submissions(user_id, account_id, username, file_id, kind, status, created_at) "
            "VALUES(?,?,?,?,?, 'pending', ?)",
            (tid, acc.get("id"), acc.get("username", ""), file_id, kind, now_str()),
        )
        return int(cur.lastrowid)


def get_submission(sid: int):
    with _conn() as c:
        r = c.execute("SELECT * FROM submissions WHERE id=?", (sid,)).fetchone()
        return dict(r) if r else None


def get_pending_submission(tid: int):
    with _conn() as c:
        r = c.execute(
            "SELECT * FROM submissions WHERE user_id=? AND status='pending' ORDER BY id DESC LIMIT 1",
            (tid,),
        ).fetchone()
        return dict(r) if r else None


def review_submission(sid: int, status: str, reviewer: int, points: int = 0, reason: str = "") -> bool:
    """Sirf pending submission review ho sakti hai (double-approve se bachao)."""
    with _db_lock, _conn() as c:
        cur = c.execute(
            "UPDATE submissions SET status=?, points=?, reason=?, reviewed_at=?, reviewed_by=? "
            "WHERE id=? AND status='pending'",
            (status, points, reason, now_str(), reviewer, sid),
        )
        return cur.rowcount > 0


# ---------- accounts ----------
def add_accounts(rows: list) -> tuple:
    """rows = [{username,password,twofa_secret,session_id,email}] → (added, skipped)."""
    added = skipped = 0
    with _db_lock, _conn() as c:
        for r in rows:
            u = (r.get("username") or "").strip().lstrip("@")
            p = (r.get("password") or "").strip()
            if not u or not p:
                skipped += 1
                continue
            try:
                cur = c.execute(
                    "INSERT INTO accounts(username, password, twofa_secret, session_id, email, "
                    "status, added_at) VALUES(?,?,?,?,?, 'available', ?)",
                    (u, p, (r.get("twofa_secret") or "").strip(),
                     (r.get("session_id") or "").strip(),
                     (r.get("email") or "").strip(), now_str()),
                )
                if cur.rowcount:
                    added += 1
                else:
                    skipped += 1
            except sqlite3.IntegrityError:
                skipped += 1
    return added, skipped


def stats() -> dict:
    with _conn() as c:
        rows = c.execute("SELECT status, COUNT(*) n FROM accounts GROUP BY status").fetchall()
        d = {"available": 0, "assigned": 0, "done": 0, "archived": 0, "error": 0}
        for r in rows:
            d[r["status"]] = r["n"]
        d["total"] = sum(d.values())
        return d


def assign_account(tid: int):
    """Ek available account user ko do (atomic). None agar available nahi."""
    with _db_lock, _conn() as c:
        r = c.execute("SELECT * FROM accounts WHERE status='available' ORDER BY id LIMIT 1").fetchone()
        if not r:
            return None
        c.execute("UPDATE accounts SET status='assigned', assigned_to=?, assigned_at=? WHERE id=?",
                  (tid, now_str(), r["id"]))
        d = dict(r)
        d["status"] = "assigned"
        d["assigned_to"] = tid
        return d


def get_active_for_user(tid: int):
    """User ke paas jo abhi assigned account hai (ek hi hoga)."""
    with _conn() as c:
        r = c.execute(
            "SELECT * FROM accounts WHERE status='assigned' AND assigned_to=? ORDER BY id LIMIT 1",
            (tid,),
        ).fetchone()
        return dict(r) if r else None


def mark_done(username: str, tid: int) -> bool:
    with _db_lock, _conn() as c:
        cur = c.execute(
            "UPDATE accounts SET status='done', done_at=?, done_by=?, assigned_to=NULL "
            "WHERE username=? AND status='assigned'",
            (now_str(), tid, username),
        )
        return cur.rowcount > 0


def release_user(tid: int) -> int:
    """User ka assigned account wapas available kar do."""
    with _db_lock, _conn() as c:
        cur = c.execute(
            "UPDATE accounts SET status='available', assigned_to=NULL, assigned_at=NULL "
            "WHERE status='assigned' AND assigned_to=?",
            (tid,),
        )
        return cur.rowcount


def report_problem(username: str, tid: int) -> bool:
    """User ne 'problem/not complete' report kiya → account admin ko submit,
    user ka access khatam (status='error')."""
    with _db_lock, _conn() as c:
        cur = c.execute(
            "UPDATE accounts SET status='error', error_at=?, error_by=?, assigned_to=NULL "
            "WHERE username=? AND status='assigned'",
            (now_str(), tid, username),
        )
        return cur.rowcount > 0


def last_finished(tid: int):
    """User ka sabse recent khatam hua account (done ya error)."""
    with _conn() as c:
        r = c.execute(
            "SELECT * FROM accounts WHERE done_by=? OR error_by=? "
            "ORDER BY COALESCE(done_at, error_at) DESC LIMIT 1",
            (tid, tid),
        ).fetchone()
        return dict(r) if r else None


def list_errors():
    with _conn() as c:
        rows = c.execute("SELECT * FROM accounts WHERE status='error' ORDER BY error_at").fetchall()
        return [dict(r) for r in rows]


def archive_errors() -> int:
    with _db_lock, _conn() as c:
        cur = c.execute("UPDATE accounts SET status='archived' WHERE status='error'")
        return cur.rowcount


def list_done():
    with _conn() as c:
        rows = c.execute("SELECT * FROM accounts WHERE status='done' ORDER BY done_at").fetchall()
        return [dict(r) for r in rows]


def archive_done() -> int:
    with _db_lock, _conn() as c:
        cur = c.execute("UPDATE accounts SET status='archived' WHERE status='done'")
        return cur.rowcount


def clear_all_accounts() -> dict:
    """Saare tasks/accounts delete (kisi bhi status me ho) + pending proofs.
    Users, wallets (points) aur settings safe rehte hain."""
    with _db_lock, _conn() as c:
        counts = {r["status"]: r["n"] for r in
                  c.execute("SELECT status, COUNT(*) n FROM accounts GROUP BY status").fetchall()}
        total = sum(counts.values())
        c.execute("DELETE FROM accounts")
        pend = c.execute("DELETE FROM submissions WHERE status='pending'").rowcount
        c.execute("UPDATE users SET await_proof=0")     # screenshot-wait flag clear
        return {"counts": counts, "total": total, "pending_subs": pend}


def per_user_done() -> list:
    """[(telegram_id, username, first_name, completed_count), ...]"""
    with _conn() as c:
        rows = c.execute(
            """
            SELECT a.done_by AS tid, u.username AS uname, u.first_name AS fname, COUNT(*) AS n
            FROM accounts a
            LEFT JOIN users u ON u.telegram_id = a.done_by
            WHERE a.status IN ('done','archived') AND a.done_by IS NOT NULL
            GROUP BY a.done_by
            ORDER BY n DESC
            """
        ).fetchall()
        return [(r["tid"], r["uname"], r["fname"], r["n"]) for r in rows]


def current_holders() -> list:
    """[(telegram_id, username, first_name, count), ...] — abhi kis user ke paas kitne."""
    with _conn() as c:
        rows = c.execute(
            """
            SELECT a.assigned_to AS tid, u.username AS uname, u.first_name AS fname, COUNT(*) AS n
            FROM accounts a
            LEFT JOIN users u ON u.telegram_id = a.assigned_to
            WHERE a.status='assigned'
            GROUP BY a.assigned_to
            ORDER BY n DESC
            """
        ).fetchall()
        return [(r["tid"], r["uname"], r["fname"], r["n"]) for r in rows]


# ---------- txt parser ----------
def _strip_prefix(s: str) -> str:
    """Line ke aage ka emoji/symbol hata do: '👤 User: x' → 'User: x'."""
    return re.sub(r"^[^A-Za-z0-9]+", "", (s or "").strip()).strip()


def parse_accounts_text(text: str) -> list:
    """Admin ki txt ko accounts list me convert karo. Formats support:

    A) test.py format (emoji ke saath ya bina):
         👤 User: @username
         🔑 Pass: password
         🔐 2FA Key: BASE32
         🆔 Session ID: ...      (optional)
         📧 Email: ...           (optional)
    B) simple pipe:  username|password|2fa   (aur  username:password)
    """
    lines = [ln.rstrip() for ln in (text or "").splitlines()]
    if not lines:
        return []

    has_kv = any(_strip_prefix(ln).lower().startswith(("user:", "pass:")) for ln in lines)
    out = []

    if has_kv:
        cur = {}

        def flush():
            nonlocal cur
            if cur.get("username") and cur.get("password"):
                out.append({
                    "username": cur["username"],
                    "password": cur["password"],
                    "twofa_secret": cur.get("twofa_secret", ""),
                    "session_id": cur.get("session_id", ""),
                    "email": cur.get("email", ""),
                })
            cur = {}

        for ln in lines:
            n = _strip_prefix(ln)
            if not n:
                continue
            low = n.lower()
            if low.startswith("user:"):
                if cur.get("username"):
                    flush()
                cur["username"] = n.split(":", 1)[1].strip().lstrip("@")
            elif low.startswith("pass:"):
                cur["password"] = n.split(":", 1)[1].strip()
            elif low.startswith("2fa key:") or low.startswith("2fa:"):
                cur["twofa_secret"] = n.split(":", 1)[1].strip()
            elif low.startswith("session id:"):
                v = n.split(":", 1)[1].strip()
                if v and v.upper() != "N/A":
                    cur["session_id"] = v
            elif low.startswith("email:"):
                cur["email"] = n.split(":", 1)[1].strip()
        flush()
        return out

    # pipe / colon format
    for ln in lines:
        s = ln.strip()
        if not s or s.startswith("#"):
            continue
        if "|" in s:
            parts = [p.strip() for p in s.split("|")]
            if len(parts) >= 2 and parts[0] and parts[1]:
                out.append({
                    "username": parts[0].lstrip("@"),
                    "password": parts[1],
                    "twofa_secret": parts[2] if len(parts) > 2 else "",
                    "session_id": parts[3] if len(parts) > 3 else "",
                    "email": "",
                })
        elif s.count(":") == 1:
            u, p = s.split(":", 1)
            if u.strip() and p.strip():
                out.append({"username": u.strip().lstrip("@"), "password": p.strip(),
                            "twofa_secret": "", "session_id": "", "email": ""})
    return out


# ================== BOT LOGIC ==================
def is_admin(tid: int) -> bool:
    return tid in ADMIN_IDS


def can_work(tid: int) -> bool:
    return is_admin(tid) or is_approved(tid)


def notify_admins(text: str, reply_markup: dict = None):
    for aid in ADMIN_IDS:
        try:
            tg.send_message(aid, text, reply_markup=reply_markup)
        except Exception as e:
            print(f"[!] admin notify failed ({aid}): {e}")


def name_of(u: dict) -> str:
    if not u:
        return "?"
    return u.get("username") or u.get("first_name") or str(u.get("telegram_id"))


# ---------- keyboards ----------
def user_kb(tid: int) -> dict:
    has = get_active_for_user(tid) is not None
    rows = []
    if has:
        rows.append([{"text": "🔐 Get OTP", "callback_data": "u:otp"},
                     {"text": "👤 My Account", "callback_data": "u:myacc"}])
        rows.append([{"text": "✅ Task Done", "callback_data": "u:done"},
                     {"text": "⚠️ Problem", "callback_data": "u:problem"}])
    else:
        rows.append([{"text": "📥 Get Account", "callback_data": "u:get"}])
        rows.append([{"text": "👤 My Account", "callback_data": "u:myacc"}])
    rows.append([{"text": "💰 Wallet", "callback_data": "u:wallet"}])
    return {"inline_keyboard": rows}


def admin_kb() -> dict:
    return {"inline_keyboard": [
        [{"text": "📊 Stats", "callback_data": "a:stats"},
         {"text": "⬇️ Get Done", "callback_data": "a:get"}],
        [{"text": "⚠️ Get Problems", "callback_data": "a:errors"},
         {"text": "👥 Users", "callback_data": "a:users"}],
        [{"text": "🪙 Points Setup", "callback_data": "a:points"},
         {"text": "💰 Wallets", "callback_data": "a:wallets"}],
        [{"text": "🗑 Clear All Tasks", "callback_data": "a:cleartasks"},
         {"text": "📤 Upload Help", "callback_data": "a:upload"}],
        [{"text": "❓ Admin Help", "callback_data": "a:help"}],
    ]}


def approve_kb(tid: int) -> dict:
    return {"inline_keyboard": [[
        {"text": "✅ Approve", "callback_data": f"a:approve:{tid}"},
        {"text": "❌ Reject", "callback_data": f"a:reject:{tid}"},
    ]]}


# ---------- user actions ----------
def esc(s) -> str:
    return html.escape(str(s if s is not None else ""), quote=False)


def account_text(acc: dict) -> str:
    """User ko account (tap-to-copy) — test.py jaisa format."""
    return (f"👤 User: @<code>{esc(acc['username'])}</code>\n"
            f"🔑 Pass: <code>{esc(acc['password'])}</code>\n")


def _account_full_text(acc: dict) -> str:
    """Admin ke liye poore details (plain text)."""
    lines = [f"👤 User: @{acc.get('username', '')}", f"🔑 Pass: {acc.get('password', '')}"]
    if acc.get("session_id"):
        lines.append(f"🆔 Session ID: {acc['session_id']}")
    if acc.get("twofa_secret"):
        lines.append(f"🔐 2FA Key: {acc['twofa_secret']}")
    if acc.get("email"):
        lines.append(f"📧 Email: {acc['email']}")
    return "\n".join(lines)


def do_get_account(tid: int, chat_id: int):
    if not can_work(tid):
        tg.send_message(chat_id, "⛔ Aapko access nahi hai. Admin se approve karwao — /start bhejo.")
        return
    # Pichhla task abhi admin approval ka wait kar raha hai → naya account mat do.
    pend = get_pending_submission(tid)
    if pend:
        tg.send_message(
            chat_id,
            f"⏳ Aapka pichhla task (submission #{pend['id']}) admin approval ka wait kar raha hai.\n"
            "Approve hone ke baad hi naya account milega — tab tak ruko.",
            reply_markup=user_kb(tid),
        )
        return
    active = get_active_for_user(tid)
    if active:
        tg.send_message(
            chat_id,
            "⚠️ Aapke paas pehle se ek account active hai. Pehle use '✅ Task Done' karo.\n\n"
            + account_text(active),
            reply_markup=user_kb(tid),
            parse_mode="HTML",
        )
        return
    acc = assign_account(tid)
    if not acc:
        tg.send_message(chat_id, "📭 Abhi koi account available nahi hai. Admin se naye accounts daalne ko bolo.",
                        reply_markup=user_kb(tid))
        return
    tg.send_message(
        chat_id,
        "🎯 Account mil gaya\n\n"
        + account_text(acc)
        + "\n2FA OTP chahiye to '🔐 Get OTP' dabao (jab tak chahiye).\n"
          "Kaam poorA hone par '✅ Task Done' dabao.",
        reply_markup=user_kb(tid),
        parse_mode="HTML",
    )


def do_otp(tid: int, chat_id: int):
    active = get_active_for_user(tid)
    if not active:
        tg.send_message(chat_id, "Koi active account nahi. Pehle '📥 Get Account' dabao.",
                        reply_markup=user_kb(tid))
        return
    secret = (active.get("twofa_secret") or "").strip()
    if not secret:
        tg.send_message(chat_id, f"ℹ️ @{active['username']} me 2FA set nahi hai (koi key nahi).",
                        reply_markup=user_kb(tid))
        return
    try:
        code, remaining = totp_with_remaining(secret)
    except Exception as e:
        tg.send_message(chat_id, f"[!] OTP generate nahi hua: {e}", reply_markup=user_kb(tid))
        return
    tg.send_message(
        chat_id,
        f"🔐 OTP: <code>{code}</code>\n"
        f"⏳ Valid ~{remaining}s\n\n"
        f"(@{esc(active['username'])} ke liye — turant use karo, 30s me badal jayega)",
        reply_markup=user_kb(tid),
        parse_mode="HTML",
    )


def do_done(tid: int, chat_id: int):
    """Task Done → pehle kaam ka screenshot (proof) mangwao; admin approve karega."""
    active = get_active_for_user(tid)
    if not active:
        tg.send_message(chat_id, "Koi active account nahi. Pehle '📥 Get Account' dabao.",
                        reply_markup=user_kb(tid))
        return
    pend = get_pending_submission(tid)
    if pend:
        tg.send_message(
            chat_id,
            f"⏳ Aapka proof (submission #{pend['id']}) admin ke paas review me hai.\n"
            "Approve hone par points wallet me add ho jayenge.",
            reply_markup=user_kb(tid),
        )
        return
    set_await_proof(tid, True)
    tg.send_message(
        chat_id,
        "📸 Proof bhejo\n\n"
        f"@{esc(active['username'])} ka final screenshot abhi bhej do "
        "(photo ke roop me, ya image file).\n"
        "Admin verify karke approve karega — phir wallet me points add honge.",
        reply_markup={"inline_keyboard": [[{"text": "❌ Cancel", "callback_data": "u:cancelproof"}]]},
        parse_mode="HTML",
    )


def do_cancel_proof(tid: int, chat_id: int):
    set_await_proof(tid, False)
    tg.send_message(chat_id, "❌ Proof submit cancel kar diya.", reply_markup=user_kb(tid))


def handle_proof_message(tid: int, chat_id: int, msg: dict) -> bool:
    """User ka screenshot → submission banao + admin ko Approve/Reject buttons bhejo.
    True = message yahin handle ho gaya."""
    if not is_awaiting_proof(tid):
        return False

    file_id, kind, label = None, "", ""
    if msg.get("photo"):
        file_id = msg["photo"][-1]["file_id"]       # sabse bada size
        kind, label = "photo", "🖼 Photo"
    elif msg.get("document"):
        doc = msg["document"]
        if (doc.get("mime_type") or "").startswith("image/"):
            file_id = doc["file_id"]
            kind, label = "document", f"📎 {doc.get('file_name') or 'image'}"
        else:
            tg.send_message(chat_id, "⚠️ Ye image nahi hai. Screenshot photo ke roop me bhejo.",
                            reply_markup=user_kb(tid))
            return True

    if not file_id:
        return False

    active = get_active_for_user(tid)
    if not active:
        set_await_proof(tid, False)
        tg.send_message(chat_id, "⚠️ Koi active account nahi mila — proof submit nahi hua.",
                        reply_markup=user_kb(tid))
        return True
    if get_pending_submission(tid):
        set_await_proof(tid, False)
        tg.send_message(chat_id, "⏳ Aapka pichhla proof abhi review me hai. Uske result ka wait karo.",
                        reply_markup=user_kb(tid))
        return True

    sid = create_submission(tid, active, file_id, kind)
    set_await_proof(tid, False)

    pts = points_per_task()
    rate = rupee_per_point()
    cap = (f"🧾 Task completion proof  #{sid}\n"
           f"👤 User: {name_of(get_user(tid))} ({tid})\n"
           f"🎯 Account: @{active['username']}\n"
           f"🖼 Type: {label}\n"
           f"🕒 {now_str()}\n\n"
           f"Approve karne par user ko +{pts} points ({pts * rate:g} ₹) milenge.")
    kb = {"inline_keyboard": [[
        {"text": "✅ Approve", "callback_data": f"a:oktask:{sid}"},
        {"text": "❌ Reject", "callback_data": f"a:notask:{sid}"},
    ]]}
    sent = 0
    for aid in ADMIN_IDS:
        try:
            if kind == "photo":
                tg.send_photo(aid, file_id, caption=cap, reply_markup=kb)
            else:
                tg.send_document_by_id(aid, file_id, caption=cap, reply_markup=kb)
            sent += 1
        except Exception as e:
            print(f"[!] proof forward fail ({aid}): {e}")
            try:
                tg.send_message(aid, cap, reply_markup=kb)
                sent += 1
            except Exception as e2:
                print(f"[!] admin text fallback fail ({aid}): {e2}")

    tg.send_message(
        chat_id,
        f"📨 Proof admin ko bhej diya (submission #{sid}).\n"
        + ("Approve hote hi points wallet me aa jayenge." if sent else
           "⚠️ Admin ko bhejne me dikkat aayi — admin se sampark karo."),
        reply_markup=user_kb(tid),
    )
    return True


def do_review_submission(admin_id: int, chat_id: int, sid: int, approve: bool,
                         message_id=None, reason: str = ""):
    """Admin ne proof approve/reject kiya → wallet points + account status."""
    sub = get_submission(sid)
    if not sub:
        tg.send_message(chat_id, f"[!] Submission #{sid} nahi mila.", reply_markup=admin_kb())
        return
    if sub["status"] != "pending":
        tg.send_message(chat_id, f"ℹ️ Submission #{sid} already {sub['status']} hai.",
                        reply_markup=admin_kb())
        return

    uid = int(sub["user_id"])
    uname = sub["username"] or "?"

    if approve:
        pts = points_per_task()
        if not review_submission(sid, "approved", admin_id, points=pts):
            tg.send_message(chat_id, f"ℹ️ #{sid} already review ho chuka.", reply_markup=admin_kb())
            return
        mark_done(uname, uid)                       # account done + user ka access band
        bal = add_points(uid, pts, reason=f"Task approved (submission #{sid})", submission_id=sid)
        if message_id:
            tg.edit_message_text(chat_id, message_id,
                                 f"✅ Approved — submission #{sid}\n"
                                 f"🎯 @{uname}  👤 {uid}\n"
                                 f"🪙 +{pts} points → balance {bal}",
                                 reply_markup={"inline_keyboard": []})
        try:
            tg.send_message(
                uid,
                f"✅ Task approved!\n\n"
                f"🎯 @{esc(uname)}\n"
                f"🪙 +{pts} points\n"
                f"💼 Wallet: {bal} points (₹{bal * rupee_per_point():g})\n\n"
                "Next account lene ke liye '📥 Get Account' dabao.",
                reply_markup=user_kb(uid),
                parse_mode="HTML",
            )
        except Exception as e:
            print(f"[!] user notify fail ({uid}): {e}")
    else:
        if not review_submission(sid, "rejected", admin_id, reason=reason):
            tg.send_message(chat_id, f"ℹ️ #{sid} already review ho chuka.", reply_markup=admin_kb())
            return
        if message_id:
            tg.edit_message_text(chat_id, message_id,
                                 f"❌ Rejected — submission #{sid}\n🎯 @{uname}  👤 {uid}",
                                 reply_markup={"inline_keyboard": []})
        try:
            tg.send_message(
                uid,
                f"❌ Proof reject ho gaya (submission #{sid}).\n\n"
                "Sahi screenshot (final profile / reels screen) dobara bhejne ke liye "
                "'✅ Task Done' dabao — account abhi aapke paas hi hai.",
                reply_markup=user_kb(uid),
            )
        except Exception as e:
            print(f"[!] user notify fail ({uid}): {e}")


def do_wallet(tid: int, chat_id: int):
    """User ka wallet — points + ₹ value + recent entries."""
    pts = get_points(tid)
    rate = rupee_per_point()
    hist = wallet_history(tid, 10)
    lines = [
        f"💰 Wallet — {name_of(get_user(tid))}",
        f"🪙 Points: {pts}",
        f"💵 Value: ₹{pts * rate:g}   (1 point = ₹{rate:g})",
    ]
    if hist:
        lines.append("")
        lines.append("📜 Recent:")
        for h in hist:
            d = int(h["delta"] or 0)
            lines.append(f"  {'+' if d >= 0 else ''}{d}  {h['reason'] or ''}  ({h['at']})")
    tg.send_message(chat_id, "\n".join(lines),
                    reply_markup=admin_kb() if is_admin(tid) else user_kb(tid))


def do_points_setup(chat_id: int):
    """Admin: abhi ka points/rate config + kaise badle."""
    pts = points_per_task()
    rate = rupee_per_point()
    tg.send_message(
        chat_id,
        "🪙 Points Setup\n\n"
        f"• Per task points: {pts}\n"
        f"• 1 point = ₹{rate:g}\n\n"
        "Badalne ke liye:\n"
        "  /setpoints <n>   → ek approved task par kitne points\n"
        "  /setrate <₹>     → 1 point kitne rupaye\n\n"
        "User ko points tabhi milte hain jab aap uska screenshot proof Approve karo.",
        reply_markup=admin_kb(),
    )


def do_wallets(chat_id: int):
    """Admin: kis user ke wallet me kitne points."""
    rows = top_wallets()
    if not rows:
        tg.send_message(chat_id, "💰 Abhi kisi ke paas points nahi hain.", reply_markup=admin_kb())
        return
    rate = rupee_per_point()
    lines = ["💰 WALLETS", ""]
    for r in rows:
        p = int(r["p"] or 0)
        lines.append(f"• {r['username'] or r['first_name'] or r['telegram_id']} "
                     f"({r['telegram_id']}) → {p} points (₹{p * rate:g})")
    lines.append(f"\n1 point = ₹{rate:g} | per task = {points_per_task()} points")
    tg.send_message(chat_id, "\n".join(lines), reply_markup=admin_kb())


def do_report_problem(tid: int, chat_id: int):
    """Task me problem → account admin ko submit, user ka access khatam."""
    active = get_active_for_user(tid)
    if not active:
        tg.send_message(chat_id, "Koi active account nahi. Pehle '📥 Get Account' dabao.",
                        reply_markup=user_kb(tid))
        return
    # Proof pending hai to pehle uska result aane do (warna account free hoke naya task shuru ho jata).
    if get_pending_submission(tid):
        tg.send_message(
            chat_id,
            "⏳ Aapka proof abhi admin ke paas review me hai. Pehle uska result aane do — "
            "phir problem report karo.",
            reply_markup=user_kb(tid),
        )
        return
    uname = active["username"]
    if report_problem(uname, tid):
        tg.send_message(
            chat_id,
            f"⚠️ @{uname} admin ko submit kar diya (problem / not complete).\n\n"
            "Ab is account ka aapka access khatam. Naya account lene ke liye '📥 Get Account' dabao.",
            reply_markup=user_kb(tid),
        )
        notify_admins(
            "⚠️ Problem / Not-complete report\n"
            f"Reported by: {name_of(get_user(tid))} ({tid})\n\n"
            + _account_full_text(active)
        )
    else:
        tg.send_message(chat_id, "⚠️ Report nahi ho paaya.", reply_markup=user_kb(tid))


def do_my_account(tid: int, chat_id: int):
    active = get_active_for_user(tid)
    if active:
        tg.send_message(chat_id, "👤 Your current account\n\n" + account_text(active),
                        reply_markup=user_kb(tid), parse_mode="HTML")
        return
    last = last_finished(tid)
    if last and last.get("done_by") == tid:
        tg.send_message(chat_id, f"✅ Completed: @{esc(last['username'])}",
                        reply_markup=user_kb(tid), parse_mode="HTML")
        return
    if last:
        tg.send_message(chat_id, f"⚠️ Reported (admin ko submit): @{esc(last['username'])}",
                        reply_markup=user_kb(tid), parse_mode="HTML")
        return
    tg.send_message(chat_id, "Aapke paas abhi koi account nahi hai.", reply_markup=user_kb(tid))


# ---------- admin actions ----------
def do_stats(chat_id: int):
    s = stats()
    per = per_user_done()
    holders = current_holders()
    lines = [
        "📊 BOT STATS",
        f"📦 Total: {s['total']}",
        f"📥 Available: {s['available']}",
        f"🔄 In-progress (assigned): {s['assigned']}",
        f"✅ Done: {s['done']}",
        f"⚠️ Problems (error): {s['error']}",
        f"🗄 Archived (exported): {s['archived']}",
        "",
        "👥 Completed per user:",
    ]
    if per:
        for tid, uname, fname, n in per:
            lines.append(f"  • {uname or fname or tid} ({tid}) → {n}")
    else:
        lines.append("  (abhi kisi ne complete nahi kiya)")
    lines.append("")
    lines.append("🔄 Currently holding:")
    if holders:
        for tid, uname, fname, n in holders:
            lines.append(f"  • {uname or fname or tid} ({tid}) → {n}")
    else:
        lines.append("  (koi account kisi ke paas nahi)")
    tg.send_message(chat_id, "\n".join(lines), reply_markup=admin_kb())


def do_get_done(chat_id: int):
    rows = list_done()
    if not rows:
        tg.send_message(chat_id, "📭 Abhi koi 'done' account nahi hai.", reply_markup=admin_kb())
        return
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    fn = EXPORT_DIR / f"done_{time.strftime('%Y%m%d_%H%M%S')}.txt"
    out = [f"FURMAN DONE EXPORT — {stamp}", f"Total: {len(rows)} account(s)", "=" * 50]
    for i, r in enumerate(rows, 1):
        out.append(f"\n[{i}]")
        out.append(f"👤 User: @{r['username']}")
        out.append(f"🔑 Pass: {r['password']}")
        if r.get("session_id"):
            out.append(f"🆔 Session ID: {r['session_id']}")
        if r.get("twofa_secret"):
            out.append(f"🔐 2FA Key: {r['twofa_secret']}")
        if r.get("email"):
            out.append(f"📧 Email: {r['email']}")
        out.append(f"✅ Done by: {r.get('done_by')}")
        out.append(f"🕒 Done at: {r.get('done_at')}")
    fn.write_text("\n".join(out), encoding="utf-8")
    try:
        tg.send_document(chat_id, fn, caption=f"⬇️ {len(rows)} done account(s)\n🕒 {stamp}")
    except Exception as e:
        tg.send_message(chat_id, f"[!] file bhejne me error: {e}")
        return
    n = archive_done()
    tg.send_message(chat_id, f"🗄 {n} account(s) archived (ab active list se hat gaye).",
                    reply_markup=admin_kb())


def do_get_errors(chat_id: int):
    """Problem/not-complete accounts admin ko txt me do, phir archive."""
    rows = list_errors()
    if not rows:
        tg.send_message(chat_id, "📭 Abhi koi problem/error account nahi hai.", reply_markup=admin_kb())
        return
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    fn = EXPORT_DIR / f"errors_{time.strftime('%Y%m%d_%H%M%S')}.txt"
    out = [f"FURMAN PROBLEM/ERROR EXPORT — {stamp}", f"Total: {len(rows)} account(s)", "=" * 50]
    for i, r in enumerate(rows, 1):
        out.append(f"\n[{i}]")
        out.append(f"👤 User: @{r['username']}")
        out.append(f"🔑 Pass: {r['password']}")
        if r.get("session_id"):
            out.append(f"🆔 Session ID: {r['session_id']}")
        if r.get("twofa_secret"):
            out.append(f"🔐 2FA Key: {r['twofa_secret']}")
        if r.get("email"):
            out.append(f"📧 Email: {r['email']}")
        out.append(f"⚠️ Reported by: {r.get('error_by')}")
        out.append(f"🕒 Reported at: {r.get('error_at')}")
    fn.write_text("\n".join(out), encoding="utf-8")
    try:
        tg.send_document(chat_id, fn, caption=f"⚠️ {len(rows)} problem account(s)\n🕒 {stamp}")
    except Exception as e:
        tg.send_message(chat_id, f"[!] file bhejne me error: {e}")
        return
    n = archive_errors()
    tg.send_message(chat_id, f"🗄 {n} problem account(s) archived.", reply_markup=admin_kb())


def do_users(chat_id: int):
    users = list_users()
    if not users:
        tg.send_message(chat_id, "Koi user nahi. (Admin ko chhod kar)", reply_markup=admin_kb())
        return
    per = {tid: n for tid, _, _, n in per_user_done()}
    lines = ["👥 USERS", ""]
    for u in users:
        tid = u["telegram_id"]
        mark = "✅" if u["approved"] else "⏳"
        tag = " (admin)" if is_admin(tid) else ""
        lines.append(f"{mark} {name_of(u)} — {tid}{tag}\n"
                     f"     completed: {per.get(tid, 0)} | 🪙 points: {int(u.get('points') or 0)}")
    lines.append("\n✅ = approved, ⏳ = pending")
    tg.send_message(chat_id, "\n".join(lines), reply_markup=admin_kb())


def do_clear_tasks(chat_id: int, confirm: bool = False):
    """Admin: saare tasks/accounts ek saath hata do (confirm ke baad)."""
    s = stats()
    if not confirm:
        if s["total"] == 0:
            tg.send_message(chat_id, "📭 Abhi koi task/account hi nahi hai.", reply_markup=admin_kb())
            return
        tg.send_message(
            chat_id,
            "🗑 Clear All Tasks\n\n"
            f"📦 Total: {s['total']}\n"
            f"📥 Available: {s['available']}\n"
            f"🔄 In-progress: {s['assigned']}\n"
            f"✅ Done: {s['done']}\n"
            f"⚠️ Problems: {s['error']}\n"
            f"🗄 Archived: {s['archived']}\n\n"
            "Sab accounts (kisi bhi status ke) delete ho jayenge aur pending proofs bhi.\n"
            "⚠️ Users, wallets/points aur settings safe rahenge.\n\n"
            "Pakka?",
            reply_markup={"inline_keyboard": [[
                {"text": "🗑 Haan, sab delete karo", "callback_data": "a:cleartasks2"},
                {"text": "❌ Cancel", "callback_data": "a:cancel"},
            ]]},
        )
        return

    res = clear_all_accounts()
    parts = " | ".join(f"{k}: {v}" for k, v in sorted(res["counts"].items())) or "0"
    tg.send_message(
        chat_id,
        f"🗑 Clear ho gaya\n\n"
        f"🗑 Accounts deleted: {res['total']}  ({parts})\n"
        f"🧾 Pending proofs hataye: {res['pending_subs']}\n\n"
        "Ab naye accounts upload karo (/upload).",
        reply_markup=admin_kb(),
    )


def do_upload_help(chat_id: int):
    tg.send_message(
        chat_id,
        "📤 Accounts add karna\n\n"
        "Do tarike — dono chalenge:\n"
        "• Ek `.txt` file bhejo (document ke roop me), YA\n"
        "• Account ka text seedha yahan paste karke bhej do.\n\n"
        "Format (emoji ke saath ya bina):\n"
        "   👤 User: @username\n"
        "   🔑 Pass: password\n"
        "   🔐 2FA Key: BASE32SECRET\n"
        "   🆔 Session ID: ...      (optional)\n"
        "   📧 Email: ...           (optional)\n\n"
        "2) Simple pipe:\n"
        "   username|password|2fa_secret\n\n"
        "Ek hi file me bahut accounts ho sakte hain. Duplicate username skip ho jayega.",
        reply_markup=admin_kb(),
    )


def do_admin_help(chat_id: int):
    tg.send_message(
        chat_id,
        "🛠 <b>ADMIN HELP — saari commands</b>\n\n"
        "<b>▸ Panel &amp; overview</b>\n"
        "/admin  (ya /panel)  — button panel kholo\n"
        "/stats  — total/available/working/done/error counts\n"
        "/users  — saare users list (status ke saath)\n"
        "/ahelp  — yahi help dobara\n\n"
        "<b>▸ Accounts</b>\n"
        "/upload  — accounts add karne ka tareeka (txt file ya paste)\n"
        "/get  — done accounts ki .txt file\n"
        "/errors  — problem accounts ki .txt file\n"
        "/release &lt;telegram_id&gt;  — user ke accounts wapas available karo\n\n"
        "<b>▸ Users approve/remove</b>\n"
        "/adduser &lt;telegram_id&gt;  — user ko access do\n"
        "/removeuser &lt;telegram_id&gt;  — user hatao\n"
        "(naya user /start kare to Approve/Reject buttons khud aate hain)\n\n"
        "<b>▸ Points &amp; wallet</b>\n"
        "/setpoints &lt;n&gt;  — ek approved task = kitne points (default 1)\n"
        "/setrate &lt;₹&gt;  — 1 point = kitne rupaye (default ₹1)\n"
        "/points  (ya /settings)  — abhi ke settings dekho\n"
        "/wallets  — top wallets (points × ₹)\n"
        "/wallet &lt;telegram_id&gt;  — kisi ek user ka wallet + history\n\n"
        "<b>▸ Tasks clear</b>\n"
        "/cleartasks  — saare accounts/tasks delete (users &amp; wallet SAFE)\n"
        "   → confirm karne ke liye: <code>/cleartasks yes</code>\n\n"
        "<b>📌 Proof approve karna (points ka flow)</b>\n"
        "1) User kaam karke <b>✅ Task Done</b> dabata hai\n"
        "2) Phir screenshot bhejta hai\n"
        "3) Aapko wahi screenshot <b>✅ Approve / ❌ Reject</b> buttons ke saath aata hai\n"
        "4) <b>Approve</b> → account done + user ke wallet me points add\n"
        "   <b>Reject</b> → account user ke paas hi rehta hai (dobara try kar sakta hai)\n\n"
        "Tip: har command bina slash ke button se bhi milti hai — /admin dabao.",
        parse_mode="HTML",
        reply_markup=admin_kb(),
    )


# ---------- routing ----------
def handle_message(msg: dict):
    chat = msg.get("chat", {})
    tid = chat.get("id")
    if tid is None:
        return
    frm = msg.get("from", {})
    upsert_user(tid, frm.get("username", ""), frm.get("first_name", ""))

    # user ka proof (screenshot) → submission + admin approval buttons
    if (msg.get("photo") or msg.get("document")) and is_awaiting_proof(tid):
        if handle_proof_message(tid, tid, msg):
            return

    # admin sends a txt file → ingest accounts
    if msg.get("document"):
        if not is_admin(tid):
            tg.send_message(tid, "⛔ Sirf admin accounts upload kar sakta hai.")
            return
        ingest_document(tid, msg["document"])
        return

    text = (msg.get("text") or "").strip()
    if not text:
        return
    cmd = text.split()[0].lower().split("@")[0]
    args = text.split()[1:]

    # ---- admin commands ----
    if is_admin(tid):
        # admin ne seedha text paste kiya (account data) → add karo
        if not text.startswith("/") and looks_like_accounts(text):
            ingest_text(tid, text, source="pasted text")
            return
        if cmd in ("/admin", "/panel"):
            tg.send_message(tid, "🛠 Admin Panel", reply_markup=admin_kb())
            return
        if cmd == "/stats":
            do_stats(tid)
            return
        if cmd in ("/get", "/done"):
            do_get_done(tid)
            return
        if cmd in ("/errors", "/problems"):
            do_get_errors(tid)
            return
        if cmd == "/users":
            do_users(tid)
            return
        if cmd == "/setpoints":
            if not args:
                tg.send_message(tid, "Usage: /setpoints <n>   (ek approved task par kitne points)")
                return
            try:
                n = max(0, int(float(args[0])))
            except ValueError:
                tg.send_message(tid, "⚠️ Number do, jaise: /setpoints 2")
                return
            set_setting("points_per_task", n)
            tg.send_message(tid, f"✅ Ab har approved task par {n} points milenge.", reply_markup=admin_kb())
            return
        if cmd == "/setrate":
            if not args:
                tg.send_message(tid, "Usage: /setrate <₹>   (1 point kitne rupaye)")
                return
            try:
                r = float(args[0])
            except ValueError:
                tg.send_message(tid, "⚠️ Rate do, jaise: /setrate 1")
                return
            set_setting("rupee_per_point", r)
            tg.send_message(tid, f"✅ Ab 1 point = ₹{r:g}", reply_markup=admin_kb())
            return
        if cmd in ("/points", "/settings"):
            do_points_setup(tid)
            return
        if cmd == "/wallets":
            do_wallets(tid)
            return
        if cmd == "/wallet" and args:
            try:
                uid = int(args[0])
            except ValueError:
                tg.send_message(tid, "Usage: /wallet <telegram_id>")
                return
            do_wallet(uid, tid)
            return
        if cmd == "/upload":
            do_upload_help(tid)
            return
        if cmd in ("/help", "/ahelp", "/adminhelp"):
            do_admin_help(tid)
            return
        if cmd in ("/cleartasks", "/resettasks", "/clearall"):
            do_clear_tasks(tid, confirm=(len(args) > 0 and args[0].lower() in ("yes", "confirm", "ok")))
            return
        if cmd == "/adduser" and args:
            try:
                uid = int(args[0])
            except ValueError:
                tg.send_message(tid, "Usage: /adduser <telegram_id>")
                return
            set_approved(uid, True)
            tg.send_message(tid, f"✅ User {uid} approved.")
            try:
                tg.send_message(uid, "✅ Aapko access mil gaya! /start dabao aur account lo.")
            except Exception:
                pass
            return
        if cmd == "/removeuser" and args:
            try:
                uid = int(args[0])
            except ValueError:
                tg.send_message(tid, "Usage: /removeuser <telegram_id>")
                return
            remove_user(uid)
            tg.send_message(tid, f"🗑 User {uid} hata diya.")
            return
        if cmd == "/release" and args:
            try:
                uid = int(args[0])
            except ValueError:
                tg.send_message(tid, "Usage: /release <telegram_id>")
                return
            n = release_user(uid)
            tg.send_message(tid, f"♻️ {n} account(s) wapas available kiye (user {uid}).")
            return

    # ---- basic commands ----
    if cmd in ("/start", "/help"):
        on_start(tid, frm)
        return
    if cmd in ("/myid", "/id"):
        tg.send_message(tid, f"🆔 Aapki Telegram ID: {tid}")
        return
    if cmd in ("/get", "/getaccount"):
        do_get_account(tid, tid)
        return
    if cmd == "/otp":
        do_otp(tid, tid)
        return
    if cmd == "/done":
        do_done(tid, tid)
        return
    if cmd == "/wallet":
        do_wallet(tid, tid)
        return
    if cmd in ("/myaccount", "/my"):
        do_my_account(tid, tid)
        return

    # fallback
    if not can_work(tid):
        tg.send_message(tid, "⛔ Access nahi hai. /start bhejo (admin approve karega).")
    else:
        tg.send_message(tid, "Samajh nahi aaya. /start dabao.", reply_markup=user_kb(tid))


def on_start(tid: int, frm: dict):
    if is_admin(tid):
        tg.send_message(tid, "🛠 Admin Panel\n"
                             "/stats /get /errors /users /wallets /upload\n"
                             "/setpoints <n>  /setrate <₹>  /adduser <id>  /release <id>\n"
                             "/cleartasks  → saare tasks delete (confirm ke saath)\n"
                             "❓ Poori help: /ahelp",
                        reply_markup=admin_kb())
        return
    if can_work(tid):
        tg.send_message(
            tid,
            "👋 Welcome!\n\n"
            "Yahan se Instagram account lekar uska 2FA OTP log le sakte ho aur professional "
            "banane ke baad '✅ Task Done' + screenshot bhej sakte ho.\n\n"
            "Ek time par ek hi account milega. Admin proof approve karega, phir wallet me "
            "points add honge.",
            reply_markup=user_kb(tid),
        )
        return
    # pending
    upsert_user(tid, frm.get("username", ""), frm.get("first_name", ""))
    tg.send_message(tid, "⏳ Aapka access request bhej diya gaya hai. Admin approve karega, phir try karo.")
    notify_admins(
        f"🔔 Access request\n{name_of(get_user(tid))} ({tid}) ne access maanga.",
        reply_markup=approve_kb(tid),
    )


def looks_like_accounts(text: str) -> bool:
    """Message me account data lagta hai? (User:/Pass: ya pipe format)"""
    t = text or ""
    if "|" in t and " " not in t.split("|", 1)[0].strip():
        return True
    for ln in t.splitlines():
        n = _strip_prefix(ln).lower()
        if n.startswith(("user:", "pass:")):
            return True
    return False


def ingest_text(tid: int, text: str, source: str = "text"):
    """Text (ya txt file) se accounts pool me add karo."""
    rows = parse_accounts_text(text)
    if not rows:
        tg.send_message(tid, f"⚠️ {source} me koi valid account nahi mila. Format check karo (/upload).")
        return
    added, skipped = add_accounts(rows)
    s = stats()
    tg.send_message(
        tid,
        f"✅ Upload done ({source})\n"
        f"➕ Added: {added}\n"
        f"⏭ Skipped (duplicate/invalid): {skipped}\n\n"
        f"📥 Available now: {s['available']} | 🔄 Assigned: {s['assigned']} | ✅ Done: {s['done']}",
        reply_markup=admin_kb(),
    )


def ingest_document(tid: int, doc: dict):
    name = doc.get("file_name", "file.txt")
    if not name.lower().endswith((".txt", ".csv")):
        tg.send_message(tid, f"⚠️ '{name}' txt nahi lagti. Phir bhi try kar raha hoon...")
    tg.send_chat_action(tid, "typing")
    try:
        raw = tg.download_file(doc["file_id"])
    except Exception as e:
        tg.send_message(tid, f"[!] file download fail: {e}")
        return
    ingest_text(tid, raw.decode("utf-8", errors="ignore"), source=name)


def handle_callback(cb: dict):
    data = cb.get("data", "")
    frm = cb.get("from", {})
    tid = frm.get("id")
    cb_id = cb.get("id")
    msg = cb.get("message", {})
    chat_id = msg.get("chat", {}).get("id", tid)

    if data.startswith("u:"):
        action = data[2:]
        if not can_work(tid):
            tg.answer_callback(cb_id, "Access nahi hai. /start bhejo.", show_alert=True)
            return
        tg.answer_callback(cb_id)
        if action == "get":
            do_get_account(tid, chat_id)
        elif action == "otp":
            do_otp(tid, chat_id)
        elif action == "done":
            do_done(tid, chat_id)
        elif action == "cancelproof":
            do_cancel_proof(tid, chat_id)
        elif action == "wallet":
            do_wallet(tid, chat_id)
        elif action == "problem":
            do_report_problem(tid, chat_id)
        elif action == "myacc":
            do_my_account(tid, chat_id)
        return

    if data.startswith("a:"):
        if not is_admin(tid):
            tg.answer_callback(cb_id, "Sirf admin.", show_alert=True)
            return
        parts = data.split(":")
        action = parts[1]
        if action == "stats":
            tg.answer_callback(cb_id)
            do_stats(chat_id)
        elif action == "get":
            tg.answer_callback(cb_id)
            do_get_done(chat_id)
        elif action == "errors":
            tg.answer_callback(cb_id)
            do_get_errors(chat_id)
        elif action == "users":
            tg.answer_callback(cb_id)
            do_users(chat_id)
        elif action == "points":
            tg.answer_callback(cb_id)
            do_points_setup(chat_id)
        elif action == "wallets":
            tg.answer_callback(cb_id)
            do_wallets(chat_id)
        elif action == "cleartasks":
            tg.answer_callback(cb_id)
            do_clear_tasks(chat_id)
        elif action == "cleartasks2":
            tg.answer_callback(cb_id, "Clear kar diya 🗑")
            do_clear_tasks(chat_id, confirm=True)
        elif action == "cancel":
            tg.answer_callback(cb_id, "Cancel ❌")
        elif action in ("oktask", "notask"):
            sid = int(parts[2])
            approve = action == "oktask"
            tg.answer_callback(cb_id, "Approved ✅" if approve else "Rejected ❌")
            do_review_submission(tid, chat_id, sid, approve, message_id=msg.get("message_id"))
        elif action == "upload":
            tg.answer_callback(cb_id)
            do_upload_help(chat_id)
        elif action == "help":
            tg.answer_callback(cb_id)
            do_admin_help(chat_id)
        elif action in ("approve", "reject"):
            uid = int(parts[2])
            if action == "approve":
                set_approved(uid, True)
                tg.answer_callback(cb_id, "Approved ✅")
                tg.edit_message_text(chat_id, msg.get("message_id"), f"✅ Approved user {uid}")
                try:
                    tg.send_message(uid, "✅ Aapko access mil gaya! /start dabao.")
                except Exception:
                    pass
            else:
                remove_user(uid)
                tg.answer_callback(cb_id, "Rejected ❌")
                tg.edit_message_text(chat_id, msg.get("message_id"), f"❌ Rejected user {uid}")
                try:
                    tg.send_message(uid, "❌ Aapki request reject kar di gayi.")
                except Exception:
                    pass
        else:
            tg.answer_callback(cb_id)
        return

    tg.answer_callback(cb_id)


# ================== MAIN ==================
def main():
    if "PASTE" in BOT_TOKEN or not BOT_TOKEN.strip():
        print("=" * 60)
        print("SETUP NEEDED:")
        print("  1) @BotFather se NAYA bot banao → token copy karo")
        print("  2) Project root me .env banao (ya env var set karo):")
        print("       BOT_TOKEN=<token>")
        print("       ADMIN_IDS=<apni telegram id>       # /myid se pata chalti hai")
        print("  3) Phir chalao:  python profbot\\bot.py")
        print("=" * 60)
        return

    db_init()
    try:
        me = tg.get_me()
    except Exception as e:
        print(f"[!] bot token check fail: {e}")
        return
    print(f"[*] bot @{me.get('username')} chal raha hai. Admin ids: {sorted(ADMIN_IDS)}")
    print("[*] rukne ke liye Ctrl+C")

    offset = None
    while True:
        try:
            updates = tg.get_updates(offset, timeout=30)
        except KeyboardInterrupt:
            print("\n[*] bye")
            break
        except Exception as e:
            print(f"[!] getUpdates error: {e}")
            time.sleep(3)
            continue
        for u in updates:
            offset = u["update_id"] + 1
            try:
                if "message" in u:
                    handle_message(u["message"])
                elif "callback_query" in u:
                    handle_callback(u["callback_query"])
            except Exception:
                traceback.print_exc()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n[*] bye")
