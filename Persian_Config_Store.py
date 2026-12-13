import os
import re
import sys
import logging
import traceback
import json
import shutil
import zipfile
import tempfile
import datetime
from urllib.parse import urlparse
import sqlite3
import io
import time
import asyncio
import urllib3
import requests
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
    InputFile,
)
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# ==============================================================================
# Main bot settings, pricing and PasarGuard panel
# ==============================================================================
TOKEN = (os.environ.get("BOT_TOKEN") or "9190790652:AAFQXQKickcwlf6bFZN3AmZZDJ4yrDwl-RU").strip()
OWNER_IDS = [7907603451]
OWNER_ID = OWNER_IDS[0]

DEFAULT_CHANNEL_LINK = " "
DEFAULT_CHANNEL_NUMERIC_ID = 0
CARD_NUMBER_DEFAULT = "Card number"
CARD_NAME_DEFAULT = "Card holder name"

PRICE_PER_GB = 3000          # Price per GB (Toman)
MIN_CUSTOM_GB = 10           # Minimum custom volume (GB)
TEST_USER_PREFIX = "100MG-"
TEST_DATA_LIMIT_GB = 0.1

# ##############################################################################
# ##############################################################################
# 🔴🔴🔴  PANEL INFO  —  to change the panel edit only these 3 lines  🔴🔴🔴
# ##############################################################################
# ##############################################################################
PANEL_BASE_URL = "https://p.tiptop-1.top:8000"      # 👈 Panel link (no trailing /)
PANEL_USERNAME = "@modir_tik"                       # 👈 Panel username
PANEL_PASSWORD = "@modir_tik#JFMdl39oqk1"                # 👈 Panel password
PANEL_GROUP_NAME = "vip-users"                      # (optional) Name of the users group in the panel
PANEL_GROUP_ID = None                               # (optional) Numeric id of the vip-users group, e.g. 1
# ##############################################################################
# ################################  END OF PANEL SECTION  ########################
# ##############################################################################

# ---- Database path: on Railway create a Volume mounted at /data so users are not wiped ----
_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_NAME = os.environ.get("DB_PATH") or ("/data/pasarguard_bot.db" if os.path.isdir("/data") else os.path.join(_BASE_DIR, "pasarguard_bot.db"))
_BUNDLED_DB = os.path.join(_BASE_DIR, "pasarguard_bot.db")
try:
    os.makedirs(os.path.dirname(os.path.abspath(DB_NAME)), exist_ok=True)
    _t = os.path.join(os.path.dirname(os.path.abspath(DB_NAME)), ".w_test")
    open(_t, "w").close()
    os.remove(_t)
except Exception as _e:
    print(f"[DB] Path {DB_NAME} is not writable ({_e}) -> using local path (wiped on every deploy! Create a Volume mounted at /data)")
    DB_NAME = os.path.join(_BASE_DIR, "pasarguard_bot.db")
# If a database bundled in the zip (from the Session Source button) ships with the source and the target DB is empty, it is restored
try:
    if (not os.path.exists(DB_NAME)) and os.path.exists(_BUNDLED_DB) and os.path.abspath(_BUNDLED_DB) != os.path.abspath(DB_NAME):
        os.makedirs(os.path.dirname(os.path.abspath(DB_NAME)), exist_ok=True)
        shutil.copy2(_BUNDLED_DB, DB_NAME)
        print(f"[DB] Bundled database restored to {DB_NAME}")
except Exception as _e:
    print(f"[DB] restore err={_e}")
BOT_START_TIME = time.time()
LAST_MENU = {}   # chat_id -> message_id of the last glass keyboard panel
user_states = {}
support_threads = {}
receipt_threads = {}
BOT_SETTINGS = {"locked": False}


def to_en_digits(text) -> str:
    return str(text).translate(
        str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
    )


def btn(text: str, callback_data: str = None, url: str = None, style: str = "primary") -> InlineKeyboardButton:
    kwargs = {}
    if url:
        kwargs["url"] = url
    elif callback_data:
        kwargs["callback_data"] = callback_data

    if style not in ("primary", "success", "danger"):
        style = "primary"

    # Method 1: native library support (new python-telegram-bot versions)
    try:
        return InlineKeyboardButton(text, style=style, **kwargs)
    except TypeError:
        pass

    # Method 2: send the style field directly to the Telegram API (older versions)
    try:
        return InlineKeyboardButton(text, api_kwargs={"style": style}, **kwargs)
    except TypeError:
        return InlineKeyboardButton(text, **kwargs)


# ==============================================================================
# SQLite database
# ==============================================================================
def init_db():
    conn = sqlite3.connect(DB_NAME)
    cur = conn.cursor()
    cur.execute(
        """CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            balance INTEGER DEFAULT 0,
            is_banned INTEGER DEFAULT 0,
            has_accepted_terms INTEGER DEFAULT 0,
            has_received_test INTEGER DEFAULT 0
        )"""
    )
    cur.execute("CREATE TABLE IF NOT EXISTS admins (user_id INTEGER PRIMARY KEY)")
    for oid in OWNER_IDS:
        cur.execute("INSERT OR IGNORE INTO admins (user_id) VALUES (?)", (oid,))

    cur.execute(
        """CREATE TABLE IF NOT EXISTS products (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT,
            volume_gb REAL,
            price INTEGER
        )"""
    )
    cur.execute(
        """CREATE TABLE IF NOT EXISTS user_services (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            panel_username TEXT,
            sub_url TEXT,
            volume_gb REAL,
            price INTEGER,
            service_kind TEXT
        )"""
    )
    cur.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)")

    defaults = {
        "force_join_enabled": "0",
        "card_number": CARD_NUMBER_DEFAULT,
        "card_name": CARD_NAME_DEFAULT,
        "channel_link": DEFAULT_CHANNEL_LINK,
        "channel_numeric_id": str(DEFAULT_CHANNEL_NUMERIC_ID),
        "test_user_counter": "1",
    }
    for k, v in defaults.items():
        cur.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", (k, v))

    # Keep product prices in sync with PRICE_PER_GB
    cur.execute("UPDATE products SET price = CAST(ROUND(volume_gb * ?) AS INTEGER)", (PRICE_PER_GB,))
    conn.commit()
    conn.close()


init_db()


def get_setting(key, default=None):
    conn = sqlite3.connect(DB_NAME)
    row = conn.cursor().execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    conn.close()
    return row[0] if row else default


def set_setting(key, value):
    conn = sqlite3.connect(DB_NAME)
    conn.cursor().execute(
        "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, to_en_digits(value)),
    )
    conn.commit()
    conn.close()


def normalize_channel_id(value):
    try:
        n = int(to_en_digits(value).strip())
    except Exception:
        return None
    if n > 0:
        return int(f"-100{n}")
    if -1000000000000 < n < 0 and not str(n).startswith("-100"):
        return int(f"-100{abs(n)}")
    return n


CHANNEL_LINK = get_setting("channel_link", DEFAULT_CHANNEL_LINK)
_ch_id = get_setting("channel_numeric_id", str(DEFAULT_CHANNEL_NUMERIC_ID))
CHANNEL_NUMERIC_ID = normalize_channel_id(_ch_id) if _ch_id else 0
CARD_NUMBER = get_setting("card_number", CARD_NUMBER_DEFAULT)
CARD_NAME = get_setting("card_name", CARD_NAME_DEFAULT)


def _save_raw_setting(key, value):
    """Save without converting digits (for the panel password and link)."""
    conn = sqlite3.connect(DB_NAME)
    conn.cursor().execute(
        "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, str(value)),
    )
    conn.commit()
    conn.close()


def load_panel_settings():
    """If the admin changed the panel with the "Change Panel" button, those values replace the ones at the top of the file."""
    global PANEL_BASE_URL, PANEL_USERNAME, PANEL_PASSWORD
    u, n, p = get_setting("panel_base_url"), get_setting("panel_username"), get_setting("panel_password")
    if u and n and p:
        PANEL_BASE_URL, PANEL_USERNAME, PANEL_PASSWORD = u, n, p
        print(f"[PANEL] Active panel from database: {PANEL_BASE_URL}")


load_panel_settings()


def is_force_join_enabled():
    return get_setting("force_join_enabled", "0") == "1"


def calc_price(volume_gb: float) -> int:
    return max(0, int(round(float(volume_gb) * PRICE_PER_GB)))


def is_admin(user_id):
    if user_id in OWNER_IDS:
        return True
    conn = sqlite3.connect(DB_NAME)
    res = conn.cursor().execute("SELECT user_id FROM admins WHERE user_id = ?", (user_id,)).fetchone()
    conn.close()
    return res is not None


def get_user(user_id):
    conn = sqlite3.connect(DB_NAME)
    cur = conn.cursor()
    row = cur.execute(
        "SELECT balance, is_banned, has_accepted_terms, has_received_test FROM users WHERE user_id = ?",
        (user_id,),
    ).fetchone()
    if not row:
        cur.execute("INSERT OR IGNORE INTO users (user_id) VALUES (?)", (user_id,))
        conn.commit()
        row = (0, 0, 0, 0)
    conn.close()
    return {
        "balance": int(row[0] or 0),
        "is_banned": int(row[1] or 0),
        "has_accepted_terms": int(row[2] or 0),
        "has_received_test": int(row[3] or 0),
    }


def get_user_config_count(user_id: int) -> int:
    conn = sqlite3.connect(DB_NAME)
    cnt = conn.cursor().execute("SELECT COUNT(*) FROM user_services WHERE user_id = ?", (user_id,)).fetchone()[0]
    conn.close()
    return int(cnt or 0)


def set_accepted_terms(user_id):
    conn = sqlite3.connect(DB_NAME)
    cur = conn.cursor()
    cur.execute("INSERT OR IGNORE INTO users (user_id) VALUES (?)", (user_id,))
    cur.execute("UPDATE users SET has_accepted_terms = 1 WHERE user_id = ?", (user_id,))
    conn.commit()
    conn.close()


def mark_test_received(user_id):
    conn = sqlite3.connect(DB_NAME)
    cur = conn.cursor()
    cur.execute("INSERT OR IGNORE INTO users (user_id) VALUES (?)", (user_id,))
    cur.execute("UPDATE users SET has_received_test = 1 WHERE user_id = ?", (user_id,))
    conn.commit()
    conn.close()


def set_user_banned(user_id: int, banned: int):
    conn = sqlite3.connect(DB_NAME)
    cur = conn.cursor()
    cur.execute("INSERT OR IGNORE INTO users (user_id) VALUES (?)", (user_id,))
    cur.execute("UPDATE users SET is_banned = ? WHERE user_id = ?", (int(banned), user_id))
    conn.commit()
    conn.close()


def update_user_balance(user_id, amount):
    conn = sqlite3.connect(DB_NAME)
    cur = conn.cursor()
    cur.execute("INSERT OR IGNORE INTO users (user_id, balance) VALUES (?, 0)", (user_id,))
    cur.execute("UPDATE users SET balance = MAX(0, balance + ?) WHERE user_id = ?", (int(amount), user_id))
    conn.commit()
    conn.close()


def fa_int(value):
    t = to_en_digits(value)
    t = re.sub(r"[,٬،\s]", "", t)
    return int(float(t))


def fa_float(value):
    t = to_en_digits(value)
    t = t.replace("٬", "").replace(",", "").strip()
    return float(t)


def sanitize_panel_username(raw: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]", "", to_en_digits(raw or "").strip())
    if not cleaned:
        cleaned = "user"
    if not re.match(r"^[a-zA-Z]", cleaned):
        cleaned = "u" + cleaned
    return cleaned[:24]


def get_products():
    conn = sqlite3.connect(DB_NAME)
    rows = conn.cursor().execute("SELECT id, name, volume_gb, price FROM products ORDER BY id ASC").fetchall()
    conn.close()
    return rows


def _get_next_test_num() -> int:
    try:
        return max(1, int(to_en_digits(get_setting("test_user_counter", "1"))))
    except Exception:
        return 1


def _set_next_test_num(n: int):
    set_setting("test_user_counter", str(max(1, int(n))))


# ==============================================================================
# Direct, self-healing client for the PasarGuard panel
# ==============================================================================
def _format_bytes(size_bytes):
    try:
        b = float(size_bytes or 0)
    except Exception:
        return "0 B"
    if b <= 0:
        return "0 B"
    units = ["B", "KB", "MB", "GB", "TB"]
    idx = 0
    while b >= 1024 and idx < len(units) - 1:
        b /= 1024.0
        idx += 1
    return f"{b:.2f} {units[idx]}"


class PasarGuardAPI:
    def __init__(self):
        self.session = requests.Session()
        self.session.verify = False
        self.token = None
        self.last_group_error = ""
        self.group_diag = []
        self.headers = {
            "Accept": "application/json",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126.0.0.0 Safari/537.36",
        }

    def login(self) -> bool:
        endpoints = [
            f"{PANEL_BASE_URL}/api/admin/token",
            f"{PANEL_BASE_URL}/api/admins/token",
            f"{PANEL_BASE_URL}/api/token",
            f"{PANEL_BASE_URL}/api/auth/login",
        ]
        for url in endpoints:
            for kwargs in [
                {
                    "data": {"username": PANEL_USERNAME, "password": PANEL_PASSWORD, "grant_type": "password"},
                    "headers": {"Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded"},
                },
                {
                    "json": {"username": PANEL_USERNAME, "password": PANEL_PASSWORD},
                    "headers": {"Accept": "application/json", "Content-Type": "application/json"},
                },
            ]:
                try:
                    res = self.session.post(url, timeout=15, **kwargs)
                    if res.status_code == 200:
                        data = res.json()
                        tok = data.get("access_token") or data.get("token")
                        if tok:
                            self.token = tok
                            self.headers["Authorization"] = f"Bearer {tok}"
                            return True
                except Exception:
                    pass
        return False

    def _ensure_auth(self) -> bool:
        if self.token:
            return True
        for _ in range(3):
            if self.login():
                return True
            time.sleep(1)
        return False

    def _discover_paths(self, keyword: str):
        """Find GET paths containing the keyword from the panel's openapi.json."""
        found = []
        for u in [f"{PANEL_BASE_URL}/openapi.json", f"{PANEL_BASE_URL}/api/openapi.json"]:
            try:
                r = self.session.get(u, headers=self.headers, timeout=15)
                if r.status_code != 200:
                    continue
                for path, methods in (r.json().get("paths") or {}).items():
                    if keyword in path.lower() and "get" in methods and "{" not in path:
                        found.append(path)
                if found:
                    break
            except Exception:
                pass
        return found

    def _fetch_groups(self):
        """Fetch the panel group list using several paths/modes and record why it failed."""
        self.group_diag = []
        if not self._ensure_auth():
            self.group_diag.append("login failed")
            return []
        paths = ["/api/groups/simple", "/api/groups", "/api/admin/groups", "/api/group"] + self._discover_paths("group")
        seen, urls = set(), []
        for pth in paths:
            for variant in (pth.rstrip("/"), pth.rstrip("/") + "/"):
                if variant not in seen:
                    seen.add(variant)
                    urls.append(f"{PANEL_BASE_URL}{variant}")
        param_variants = [{"all": "true"}, None, {"offset": 0, "limit": 100}, {"skip": 0, "limit": 100}]
        for url in urls:
            for params in param_variants:
                try:
                    res = self.session.get(url, headers=self.headers, params=params, timeout=15)
                    if res.status_code == 401:
                        self.token = None
                        if not self._ensure_auth():
                            return []
                        res = self.session.get(url, headers=self.headers, params=params, timeout=15)
                    if res.status_code != 200:
                        self.group_diag.append(f"{url.replace(PANEL_BASE_URL, '')}={res.status_code}")
                        print(f"[PG GROUPS] {url} params={params} -> {res.status_code} {res.text[:150]}")
                        continue
                    data = res.json()
                    items = data if isinstance(data, list) else (
                        data.get("groups") or data.get("items") or data.get("data") or []
                    )
                    items = [g for g in items if isinstance(g, dict) and g.get("id") is not None]
                    if items:
                        return items
                    self.group_diag.append(f"{url.replace(PANEL_BASE_URL, '')}=200 empty")
                except Exception as e:
                    self.group_diag.append(f"{url.replace(PANEL_BASE_URL, '')}: {type(e).__name__}")
                    print(f"[PG GROUPS] err={e}")
        return []

    def _groups_from_existing_users(self):
        """Automatic fallback: find the group id from users who are currently in the vip-users group."""
        def norm(x):
            return re.sub(r"[\s_\-]+", "", str(x or "")).lower()
        target = norm(PANEL_GROUP_NAME)
        for url in [f"{PANEL_BASE_URL}/api/users", f"{PANEL_BASE_URL}/api/users/"]:
            offset, total_seen = 0, 0
            while offset < 2000:
                try:
                    res = self.session.get(url, headers=self.headers,
                                           params={"offset": offset, "limit": 50}, timeout=20)
                except Exception as e:
                    self.group_diag.append(f"users scan: {type(e).__name__}")
                    break
                if res.status_code != 200:
                    self.group_diag.append(f"{url.replace(PANEL_BASE_URL, '')}={res.status_code}")
                    break
                data = res.json()
                users = data.get("users") if isinstance(data, dict) else data
                if not users:
                    break
                for u in users:
                    ids = u.get("group_ids") or []
                    names = u.get("group_names") or []
                    # Other response shapes: groups = [{id,name}] or a list of names
                    for g in (u.get("groups") or []):
                        if isinstance(g, dict):
                            if norm(g.get("name")) == target and g.get("id") is not None:
                                return [g["id"]]
                        elif isinstance(g, str):
                            names = list(names) + [g]
                    if len(ids) == len(names):
                        for gid, gname in zip(ids, names):
                            if norm(gname) == target:
                                return [gid]
                total_seen += len(users)
                if len(users) < 50:
                    break
                offset += 50
            if total_seen:
                self.group_diag.append(f"{total_seen} users checked but none were in group {PANEL_GROUP_NAME}")
                break
        return []

    def _get_group_ids(self):
        """
        Returns only the vip-users group (PANEL_GROUP_NAME); no other group is selected.
        If not found an empty list is returned and create_user refuses to create the user.
        """
        if PANEL_GROUP_ID is not None:
            return [int(PANEL_GROUP_ID)]

        def norm(x):
            return re.sub(r"[\s_\-ـ‌]+", "", str(x or "")).lower()

        wanted = {norm(PANEL_GROUP_NAME), "vipusers", "کاربرانویژه"}
        wanted.discard("")

        groups = self._fetch_groups()
        if groups:
            matched = [g["id"] for g in groups if norm(g.get("name")) in wanted]
            if matched:
                return matched
            names = [g.get("name") for g in groups]
            self.last_group_error = f"Group '{PANEL_GROUP_NAME}' not found in panel. Available groups: {names}"
            print(f"[PG GROUPS] {self.last_group_error}")
            return []

        print("[PG GROUPS] ⚠️ Group list not returned by /api/groups; trying via existing users...")
        found = self._groups_from_existing_users()
        if found:
            return found
        diag = ", ".join(dict.fromkeys(self.group_diag))[:350]
        self.last_group_error = f"Could not get the group list from the panel. Details: {diag or 'unknown'}"
        return []

    def _ensure_user_groups(self, username: str, group_ids: list) -> bool:
        """
        Equivalent to opening the user in the panel, ticking vip-users and pressing Modify.
        After the user is created, sets the group with PUT and verifies it with GET.
        """
        if not group_ids:
            print(f"[PG ENSURE GROUPS] {username}: group_ids is empty, group not set!")
            return False
        want = set(group_ids)
        for attempt in range(4):
            for url in [f"{PANEL_BASE_URL}/api/user/{username}", f"{PANEL_BASE_URL}/api/users/{username}"]:
                try:
                    res = self.session.get(url, headers=self.headers, timeout=15)
                    if res.status_code == 401:
                        self.token = None
                        self._ensure_auth()
                        res = self.session.get(url, headers=self.headers, timeout=15)
                    if res.status_code != 200:
                        continue
                    cur = res.json()
                    have = set(cur.get("group_ids") or [])
                    if want <= have:
                        return True
                    body = {"group_ids": sorted(want | have)}
                    for k in ("status", "data_limit", "expire", "note", "data_limit_reset_strategy"):
                        if cur.get(k) is not None:
                            body[k] = cur[k]
                    put = self.session.put(url, json=body, headers=self.headers, timeout=15)
                    print(f"[PG ENSURE GROUPS] try={attempt} PUT {url} -> {put.status_code} {put.text[:200]}")
                    if put.status_code in (200, 201):
                        chk = self.session.get(url, headers=self.headers, timeout=15)
                        if chk.status_code == 200 and want <= set(chk.json().get("group_ids") or []):
                            return True
                    elif put.status_code == 422:
                        put = self.session.put(url, json={"group_ids": sorted(want | have)},
                                               headers=self.headers, timeout=15)
                        print(f"[PG ENSURE GROUPS] retry minimal -> {put.status_code} {put.text[:200]}")
                except Exception as e:
                    print(f"[PG ENSURE GROUPS] err={e}")
            time.sleep(1)
        print(f"[PG ENSURE GROUPS] ⚠️ {username}: group was not saved")
        return False

    def _delete_user(self, username: str):
        for url in [f"{PANEL_BASE_URL}/api/user/{username}", f"{PANEL_BASE_URL}/api/users/{username}"]:
            try:
                r = self.session.delete(url, headers=self.headers, timeout=15)
                print(f"[PG DELETE] {username} -> {r.status_code}")
                if r.status_code in (200, 204):
                    return True
            except Exception as e:
                print(f"[PG DELETE] err={e}")
        return False

    def _get_protocol_defaults(self):
        proxies = {"vless": {"flow": ""}, "vmess": {}, "trojan": {}, "shadowsocks": {}}
        inbounds = {}
        for url in [
            f"{PANEL_BASE_URL}/api/inbounds",
            f"{PANEL_BASE_URL}/api/core/inbounds",
            f"{PANEL_BASE_URL}/api/system/inbounds",
        ]:
            try:
                res = self.session.get(url, headers=self.headers, timeout=15)
                if res.status_code == 200:
                    data = res.json()
                    if isinstance(data, dict):
                        inbounds = {
                            k: [x.get("tag") if isinstance(x, dict) else x for x in v]
                            for k, v in data.items()
                            if isinstance(v, list)
                        }
                        if inbounds:
                            proxies = {k: ({} if k != "vless" else {"flow": ""}) for k in inbounds.keys()}
                    break
            except Exception:
                pass
        return proxies, inbounds

    def get_user_info(self, username: str):
        if not self._ensure_auth():
            return None
        for url in [f"{PANEL_BASE_URL}/api/user/{username}", f"{PANEL_BASE_URL}/api/users/{username}"]:
            try:
                res = self.session.get(url, headers=self.headers, timeout=15)
                if res.status_code == 401:
                    self.token = None
                    if not self._ensure_auth():
                        return None
                    res = self.session.get(url, headers=self.headers, timeout=15)
                if res.status_code == 200:
                    d = res.json()
                    sub_url = d.get("subscription_url") or d.get("sub_url") or d.get("link") or ""
                    if sub_url and sub_url.startswith("/"):
                        sub_url = f"{PANEL_BASE_URL}{sub_url}"
                    used = int(d.get("used_traffic") or 0)
                    limit = int(d.get("data_limit") or 0)
                    remaining = max(0, limit - used) if limit > 0 else -1
                    return {
                        "username": username,
                        "subscription_url": sub_url,
                        "used_traffic": used,
                        "data_limit": limit,
                        "remaining_traffic": remaining,
                        "status": d.get("status") or "active",
                    }
            except Exception:
                pass
        return None

    def create_user(self, username: str, volume_gb: float):
        if not self._ensure_auth():
            return None, "Authentication with the PasarGuard panel failed"

        self.last_group_error = ""
        group_ids = self._get_group_ids()
        if not group_ids:
            # No user is created without selecting the vip-users group
            return None, f"⛔ Group {PANEL_GROUP_NAME} was not selected; user was not created. {self.last_group_error}"
        proxies, inbounds = self._get_protocol_defaults()
        base_clean = sanitize_panel_username(username)

        for suffix in range(0, 25):
            candidate = base_clean if suffix == 0 else f"{base_clean[:20]}{suffix}"
            limit_bytes = int(round(float(volume_gb) * (1024**3)))

            payload = {
                "username": candidate,
                "data_limit": limit_bytes,
                "data_limit_reset_strategy": "no_reset",
                "status": "active",
                "proxy_settings": {},
            }
            if group_ids:
                payload["group_ids"] = group_ids

            for attempt in range(3):
                try:
                    created = False
                    resp_data = {}
                    for url in [f"{PANEL_BASE_URL}/api/user", f"{PANEL_BASE_URL}/api/users"]:
                        res = self.session.post(url, json=payload, headers=self.headers, timeout=20)
                        if res.status_code == 401:
                            self.token = None
                            self._ensure_auth()
                            res = self.session.post(url, json=payload, headers=self.headers, timeout=20)
                        if res.status_code in (200, 201):
                            created = True
                            resp_data = res.json() if res.text else {}
                            break
                        if res.status_code in (400, 409, 422):
                            txt = (res.text or "").lower()
                            if "already exists" in txt or "duplicate" in txt or "exist" in txt:
                                created = "duplicate"
                                break
                            simple_payload = {"username": candidate, "data_limit": limit_bytes, "proxies": proxies}
                            if inbounds:
                                simple_payload["inbounds"] = inbounds
                            if group_ids:
                                simple_payload["group_ids"] = group_ids
                            res_s = self.session.post(url, json=simple_payload, headers=self.headers, timeout=20)
                            if res_s.status_code in (200, 201):
                                created = True
                                resp_data = res_s.json() if res_s.text else {}
                                break
                            if "already exists" in (res_s.text or "").lower() or "exist" in (res_s.text or "").lower():
                                created = "duplicate"
                                break

                    if created == "duplicate":
                        break

                    if created is True:
                        if not self._ensure_user_groups(candidate, group_ids):
                            # Group was not applied: delete the incomplete user and return an error
                            self._delete_user(candidate)
                            return None, f"⛔ Group {PANEL_GROUP_NAME} could not be applied to the user; user was not created."
                        info = self.get_user_info(candidate)
                        sub_url = (info or {}).get("subscription_url") or resp_data.get("subscription_url") or ""
                        if sub_url and sub_url.startswith("/"):
                            sub_url = f"{PANEL_BASE_URL}{sub_url}"
                        return {
                            "username": candidate,
                            "subscription_url": sub_url,
                            "used_traffic": int((info or resp_data).get("used_traffic") or 0),
                            "data_limit": int((info or resp_data).get("data_limit") or limit_bytes),
                            "remaining_traffic": int(
                                (info or {}).get("remaining_traffic", max(0, limit_bytes))
                            ),
                            "status": (info or resp_data).get("status") or "active",
                        }, None

                except Exception as e:
                    print(f"[PG CREATE] attempt={attempt} err={e}")
                    time.sleep(1.2)

        return None, "Could not create the user in the panel after automatic retries."

    def renew_user_add_volume(self, username: str, add_volume_gb: float):
        if not self._ensure_auth():
            return None, "Authentication with the panel failed"

        add_bytes = int(round(float(add_volume_gb) * (1024**3)))
        current = self.get_user_info(username)
        new_limit = (current["data_limit"] if current and current.get("data_limit") else 0) + add_bytes

        for url in [f"{PANEL_BASE_URL}/api/user/{username}", f"{PANEL_BASE_URL}/api/users/{username}"]:
            try:
                res = self.session.put(
                    url,
                    json={"data_limit": new_limit, "status": "active"},
                    headers=self.headers,
                    timeout=18,
                )
                if res.status_code in (200, 201):
                    updated = self.get_user_info(username)
                    return updated or {
                        "username": username,
                        "subscription_url": (current or {}).get("subscription_url", ""),
                        "used_traffic": (current or {}).get("used_traffic", 0),
                        "data_limit": new_limit,
                        "remaining_traffic": max(0, new_limit - ((current or {}).get("used_traffic", 0))),
                        "status": "active",
                    }, None
            except Exception as e:
                print(f"[PG RENEW] err={e}")

        return None, "Volume renewal failed on the panel"


async def create_test_account_on_panel():
    api = PasarGuardAPI()
    num = _get_next_test_num()
    for _ in range(15):
        uname = f"{TEST_USER_PREFIX}{num}"
        info, err = await asyncio.to_thread(api.create_user, uname, TEST_DATA_LIMIT_GB)
        if info:
            _set_next_test_num(num + 1)
            return info, None
        if err and "⛔" in str(err):
            return None, err
        num += 1
        _set_next_test_num(num)
    return None, err or "Error creating test account"


# ==============================================================================
# Session Source (full bot export + database) and panel change
# ==============================================================================
# Start command (kept simple; the bot file sits at the repo root)
START_CMD = "python -u Persian_Config_Store.py"
SESSION_REQUIREMENTS = "python-telegram-bot>=21.0,<23\nrequests>=2.31\nurllib3>=2.0\n"

SESSION_README = """Railway deployment guide
==========================
1) Upload all files of this zip to a GitHub repo (or deploy with the Railway CLI).
2) In Railway: New Project > Deploy from GitHub repo.
3) In the service Settings leave Custom Start Command empty (the command is read from railway.json). Keep the service type as Worker (no port needed).
4) Important to keep users: in the service, Settings > Volumes > New Volume and set Mount Path to /data.
5) In the Variables tab set:
     BOT_TOKEN = your bot token
     DB_PATH   = /data/pasarguard_bot.db
6) The pasarguard_bot.db inside this zip is your latest database. The first time it runs on an empty Volume,
   it is restored automatically into /data (users, services, balances, products, settings and the active panel).
7) From now on, whenever you want a fresh zip, press "Session Source" in the bot admin panel.

Security note: this zip contains the bot token and panel password; do not upload it to a Public repo.
"""


def _normalize_panel_url(text: str) -> str:
    t = to_en_digits(text).strip().strip("<>").rstrip("/")
    if not re.match(r"^https?://", t, re.I):
        t = "https://" + t
    pr = urlparse(t)
    path = pr.path or ""
    if "/dashboard" in path:
        path = path.split("/dashboard")[0]
    return f"{pr.scheme}://{pr.netloc}{path}".rstrip("/")


def apply_new_panel(url: str, username: str, password: str):
    """
    Tests login with the new credentials; if successful, saves and activates the panel.
    Returns: (ok, message)
    """
    global PANEL_BASE_URL, PANEL_USERNAME, PANEL_PASSWORD, PANEL_GROUP_ID
    old = (PANEL_BASE_URL, PANEL_USERNAME, PANEL_PASSWORD, PANEL_GROUP_ID)
    PANEL_BASE_URL, PANEL_USERNAME, PANEL_PASSWORD, PANEL_GROUP_ID = url, username, password, None
    ok, gids, gerr = False, [], ""
    try:
        api = PasarGuardAPI()
        ok = api.login()
        if ok:
            gids = api._get_group_ids()
            gerr = api.last_group_error
    except Exception as e:
        gerr = str(e)
    if not ok:
        PANEL_BASE_URL, PANEL_USERNAME, PANEL_PASSWORD, PANEL_GROUP_ID = old
        return False, "❌ Login to the new panel failed (check the link, username or password). The previous panel is still active."
    _save_raw_setting("panel_base_url", url)
    _save_raw_setting("panel_username", username)
    _save_raw_setting("panel_password", password)
    _set_next_test_num(1)
    msg = f"✅ New panel activated:\n{url}\n\n"
    if gids:
        msg += f"✅ Group {PANEL_GROUP_NAME} found (id={gids}); it will be ticked for new users."
    else:
        msg += f"⚠️ Group {PANEL_GROUP_NAME} was not found in this panel, so no users will be created until it is found.\n{gerr}"
    msg += "\n\nFrom now on new users will be created on this panel."
    return True, msg


def _snapshot_db_bytes() -> bytes:
    """A consistent copy of the database at this moment (even while the bot is online)."""
    fd, tmp = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    try:
        src = sqlite3.connect(DB_NAME)
        dst = sqlite3.connect(tmp)
        src.backup(dst)
        dst.close()
        src.close()
        with open(tmp, "rb") as f:
            return f.read()
    finally:
        try:
            os.remove(tmp)
        except Exception:
            pass


def check_panel_vs_db():
    """Checks the panel: login, number of panel users and a comparison with services stored in the database."""
    lines = [f"Time: {datetime.datetime.now():%Y-%m-%d %H:%M:%S}", f"Panel: {PANEL_BASE_URL}", f"Panel admin: {PANEL_USERNAME}"]
    api = PasarGuardAPI()
    if not api._ensure_auth():
        lines.append("Login status: ❌ failed")
        return "\n".join(lines), "❌ Panel: login failed"
    lines.append("Login status: ✅ success")
    panel_users, offset = set(), 0
    while offset < 20000:
        try:
            r = api.session.get(f"{PANEL_BASE_URL}/api/users", headers=api.headers,
                                params={"offset": offset, "limit": 100}, timeout=25)
            if r.status_code != 200:
                lines.append(f"Reading panel users: code {r.status_code}")
                break
            d = r.json()
            us = d.get("users") if isinstance(d, dict) else d
            if not us:
                break
            panel_users.update(str(u.get("username")) for u in us)
            if len(us) < 100:
                break
            offset += 100
        except Exception as e:
            lines.append(f"Reading panel users: error {type(e).__name__}")
            break
    conn = sqlite3.connect(DB_NAME)
    rows = conn.cursor().execute("SELECT user_id, panel_username FROM user_services").fetchall()
    conn.close()
    db_names = {str(r[1]) for r in rows if r[1]}
    missing = sorted(db_names - panel_users)
    lines.append(f"Panel users: {len(panel_users)}")
    lines.append(f"Services recorded in the bot: {len(db_names)}")
    lines.append(f"Bot services not found in the panel: {len(missing)}")
    for n in missing[:200]:
        lines.append(f"  - {n}")
    summary = f"✅ Panel connected | Panel users: {len(panel_users)} | Bot services: {len(db_names)} | Missing in panel: {len(missing)}"
    return "\n".join(lines), summary


def build_session_zip():
    """Full zip: current source + live database + Railway files + panel check report."""
    src_name = os.path.basename(os.path.abspath(__file__))
    with open(os.path.abspath(__file__), "rb") as f:
        src_bytes = f.read()
    db_bytes = _snapshot_db_bytes()
    panel_report, summary = check_panel_vs_db()

    conn = sqlite3.connect(DB_NAME)
    c = conn.cursor()
    n_users = c.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    n_srv = c.execute("SELECT COUNT(*) FROM user_services").fetchone()[0]
    n_prod = c.execute("SELECT COUNT(*) FROM products").fetchone()[0]
    conn.close()
    info = {
        "created_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "source_file": src_name,
        "bot_users": n_users, "services": n_srv, "products": n_prod,
        "panel_url": PANEL_BASE_URL, "panel_username": PANEL_USERNAME,
    }
    procfile = f"worker: {START_CMD}\n"
    railway_json = json.dumps({
        "$schema": "https://railway.com/railway.schema.json",
        "deploy": {"startCommand": START_CMD, "restartPolicyType": "ALWAYS"},
    }, indent=2)

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(src_name, src_bytes)
        z.writestr("pasarguard_bot.db", db_bytes)
        z.writestr("requirements.txt", SESSION_REQUIREMENTS)
        z.writestr("railway.json", railway_json)
        z.writestr("runtime.txt", "python-3.11\n")
        z.writestr(".gitignore", "__pycache__/\n*.pyc\n")
        z.writestr("README_RAILWAY.txt", SESSION_README)
        z.writestr("panel_check.txt", panel_report)
        z.writestr("session_info.json", json.dumps(info, ensure_ascii=False, indent=2))
    buf.seek(0)
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    caption = (f"💾 Session Source ({stamp})\n👥 Bot users: {n_users} | 🛒 Services: {n_srv} | 📦 Products: {n_prod}\n{summary}")
    return buf, f"session_source_{stamp}.zip", caption



def get_qr_bytes(data: str, size=320):
    if not data:
        return None
    try:
        url = f"https://api.qrserver.com/v1/create-qr-code/?size={size}x{size}&data={requests.utils.quote(data)}"
        r = requests.get(url, timeout=12)
        if r.status_code == 200:
            return r.content
    except Exception:
        pass
    return None


def build_service_caption(info: dict, title: str = "Your service is ready") -> str:
    username = info.get("username", "-")
    used = _format_bytes(info.get("used_traffic", 0))
    limit = _format_bytes(info.get("data_limit", 0))
    rem = info.get("remaining_traffic", -1)
    rem_str = "Unlimited" if rem < 0 else _format_bytes(rem)
    st_raw = str(info.get("status", "active")).lower()
    st_fa = "Active" if st_raw == "active" else ("Limited" if st_raw == "limited" else st_raw)
    sub_url = info.get("subscription_url", "")

    return (
        f"<b>{title}</b>\n\n"
        f"Username: <code>{username}</code>\n"
        f"Status: {st_fa}\n"
        f"Total volume: {limit}\n"
        f"Used: {used}\n"
        f"Remaining: {rem_str}\n\n"
        f"Subscription link:\n<code>{sub_url}</code>"
    )


def build_username_banner(volume_gb: float, price: int) -> str:
    """7-line banner with a bold title asking for a name"""
    return (
        f"<b>Send the name you want!</b>\n"
        f"{volume_gb:g} GB\n"
        f"Price: {price:,} Toman\n"
        f"Allowed characters: English letters and digits\n"
        f"Service type: PasarGuard VIP\n"
        f"Delivery: instant after payment\n"
        f"Send your preferred name below:"
    )


# ==============================================================================
# Glass-style colored keyboards
# ==============================================================================
def get_main_inline_keyboard(user_id):
    rows = [
        [
            btn("🛒 Buy Subscription", callback_data="nav_buy", style="primary"),
            btn("🔑 Test Account", callback_data="nav_test", style="success"),
        ],
        [
            btn("🛍 My Services", callback_data="nav_services", style="primary"),
            btn("🏦 Wallet", callback_data="nav_wallet", style="success"),
        ],
        [
            btn("☎️ Support", callback_data="nav_support", style="primary"),
        ],
    ]
    if is_admin(user_id):
        rows.append([btn("👨‍💼 Admin Panel", callback_data="menu_admin_inline", style="danger")])
    return InlineKeyboardMarkup(rows)


def get_back_main_inline():
    return InlineKeyboardMarkup([[btn("🏠 Back to Main Menu", callback_data="go_main", style="danger")]])


def get_cancel_inline():
    return InlineKeyboardMarkup([[btn("❌ Cancel", callback_data="go_main", style="danger")]])


def get_buy_menu_inline():
    rows = []
    for p_id, name, vol_gb, _ in get_products():
        price = calc_price(vol_gb)
        rows.append([btn(f"📦 {name} ({vol_gb:g} GB) | {price:,} Toman", callback_data=f"pick_prod_{p_id}", style="primary")])
    rows.append([btn(f"⚡ Custom volume ({MIN_CUSTOM_GB} GB)", callback_data="pick_custom_vol", style="success")])
    rows.append([btn("🏠 Back to Main Menu", callback_data="go_main", style="danger")])
    return InlineKeyboardMarkup(rows)


def get_pay_methods_inline(price: int):
    return InlineKeyboardMarkup(
        [
            [btn(f"🏦 Pay from wallet ({price:,} Toman)", callback_data="pay_wallet", style="success")],
            [btn("💳 Card to card (send receipt)", callback_data="pay_card", style="primary")],
            [btn("🏠 Back to Main Menu", callback_data="go_main", style="danger")],
        ]
    )


def get_join_inline_keyboard():
    return InlineKeyboardMarkup(
        [
            [btn("📢 Join Channel", url=CHANNEL_LINK, style="primary")],
            [btn("✅ Confirm Membership", callback_data="check_join", style="success")],
        ]
    )


def get_admin_inline_keyboard():
    return InlineKeyboardMarkup(
        [
            [
                btn("📦 Products", callback_data="adm_products", style="success"),
                btn("📊 Bot Stats", callback_data="adm_stats", style="primary"),
            ],
            [
                btn("👥 Manage Users", callback_data="adm_advanced", style="primary"),
                btn("📢 Broadcast", callback_data="adm_broadcast", style="primary"),
            ],
            [
                btn("⚙️ General Settings", callback_data="adm_settings", style="primary"),
                btn("🔒 Force Join", callback_data="adm_forcejoin", style="danger"),
            ],
            [
                btn("💾 Session Source", callback_data="adm_session_source", style="success"),
                btn("🔄 Change Panel", callback_data="adm_change_panel", style="danger"),
            ],
            [btn("🏠 Back to User Menu", callback_data="go_main", style="danger")],
        ]
    )


def get_advanced_users_inline():
    return InlineKeyboardMarkup(
        [
            [
                btn("🔍 User Info", callback_data="cap_1", style="primary"),
                btn("➕ Add Balance", callback_data="cap_2", style="success"),
            ],
            [
                btn("➖ Deduct Balance", callback_data="cap_3", style="danger"),
                btn("🚫 Ban", callback_data="cap_4", style="danger"),
            ],
            [
                btn("🟢 Unban", callback_data="cap_5", style="success"),
                btn("🎁 Bulk Credit", callback_data="cap_8", style="primary"),
            ],
            [
                btn("➕ Add Admin", callback_data="cap_11", style="success"),
                btn("❌ Remove Admin", callback_data="cap_12", style="danger"),
            ],
            [
                btn("🔒 Temporary Lock", callback_data="cap_16", style="danger"),
                btn("🔙 Back", callback_data="menu_admin_inline", style="primary"),
            ],
        ]
    )


def get_receipt_keyboard(target_user_id: int, kind: str, extra: str = ""):
    return InlineKeyboardMarkup(
        [
            [
                btn("✅ Approve", callback_data=f"adm_ok_{kind}_{target_user_id}_{extra}", style="success"),
                btn("❌ Reject", callback_data=f"adm_no_{kind}_{target_user_id}", style="danger"),
            ],
            [
                btn("💰 Manual Balance (reply)", callback_data=f"adm_manbal_{target_user_id}", style="primary"),
                btn("🚫 Ban", callback_data=f"adm_ban_{target_user_id}", style="danger"),
            ],
        ]
    )


def back_kb(target: str = "menu_admin_inline", style: str = "primary"):
    return InlineKeyboardMarkup([[btn("🔙 Back", callback_data=target, style=style)]])


def format_uptime(seconds: float) -> str:
    sec = int(max(0, seconds))
    d, rem = divmod(sec, 86400)
    h, rem = divmod(rem, 3600)
    m, sc = divmod(rem, 60)
    return f"{d} days, {h} hours, {m} minutes, {sc} seconds"


async def send_menu(bot, chat_id, text: str, reply_markup=None, parse_mode=None):
    """Sends a new message with a glass keyboard and deletes the previous glass keyboard message in that chat."""
    msg = await bot.send_message(
        chat_id=chat_id, text=text, parse_mode=parse_mode,
        reply_markup=reply_markup, disable_web_page_preview=True,
    )
    old = LAST_MENU.get(chat_id)
    LAST_MENU[chat_id] = msg.message_id
    if old and old != msg.message_id:
        try:
            await bot.delete_message(chat_id=chat_id, message_id=old)
        except Exception:
            pass
    return msg


async def safe_edit_or_send(bot, query, text: str, reply_markup=None, parse_mode="HTML"):
    chat_id = query.message.chat_id
    try:
        await query.edit_message_text(
            text=text,
            parse_mode=parse_mode,
            reply_markup=reply_markup,
            disable_web_page_preview=True,
        )
        if reply_markup is not None:
            LAST_MENU[chat_id] = query.message.message_id
    except Exception:
        try:
            await query.message.delete()
        except Exception:
            pass
        await send_menu(bot, chat_id, text, reply_markup, parse_mode)


def _channel_username_from_link():
    m = re.search(r"t\.me/(?!\+|joinchat)([A-Za-z0-9_]{4,})", str(CHANNEL_LINK or ""))
    return f"@{m.group(1)}" if m else None


async def check_join(bot, user_id):
    if not is_force_join_enabled() or not CHANNEL_NUMERIC_ID:
        return True
    targets = [CHANNEL_NUMERIC_ID]
    uname = _channel_username_from_link()
    if uname:
        targets.append(uname)
    for target in targets:
        try:
            member = await bot.get_chat_member(target, user_id)
            if member.status in ("creator", "administrator", "member"):
                return True
            if member.status == "restricted" and getattr(member, "is_member", False):
                return True
            return False
        except Exception:
            pass
    return True


async def deliver_pg_service(bot, chat_id, info: dict, title: str = "Your service is ready", include_main_btn: bool = True):
    caption = build_service_caption(info, title=title)
    sub_url = info.get("subscription_url", "")
    uname = info.get("username", "service")
    rows = []
    if sub_url and sub_url.startswith("http"):
        rows.append([btn("🔗 Subscription Link", url=sub_url, style="primary")])
    if uname:
        rows.append([btn("🔄 Refresh Usage", callback_data=f"refresh_pg_{uname}", style="success")])
    if include_main_btn:
        rows.append([btn("🏠 Back to Main Menu", callback_data="go_main", style="danger")])
    kb = InlineKeyboardMarkup(rows)

    qr_bytes = await asyncio.to_thread(get_qr_bytes, sub_url) if sub_url else None
    if qr_bytes:
        await bot.send_photo(
            chat_id=chat_id,
            photo=InputFile(io.BytesIO(qr_bytes), filename=f"{uname}.png"),
            caption=caption,
            parse_mode="HTML",
            reply_markup=kb,
        )
    else:
        await bot.send_message(chat_id=chat_id, text=caption, parse_mode="HTML", reply_markup=kb)


# ==============================================================================
# /start handler
# ==============================================================================
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        user_id = update.effective_user.id
        user_states[user_id] = None
        u = get_user(user_id)
        if u["is_banned"] == 1:
            return
        if BOT_SETTINGS["locked"] and not is_admin(user_id):
            await update.message.reply_html("<b>The bot is temporarily under maintenance</b>")
            return

        bot_info = await context.bot.get_me()
        bot_title = bot_info.first_name or bot_info.username or "Config Store"

        if not u["has_accepted_terms"] and not is_admin(user_id):
            kb = InlineKeyboardMarkup([[btn("✅ Accept Terms & Continue", callback_data="accept_terms", style="success")]])
            await update.message.reply_html(
                f"<b>Welcome to {bot_title}</b>\n\n"
                f"• Services may only be used for lawful purposes.\n"
                f"• Keeping account information secure is the user's responsibility.\n\n"
                f"Please accept the terms to continue:",
                reply_markup=kb,
                reply_to_message_id=update.message.message_id,
            )
            return

        if not await check_join(context.bot, user_id):
            await update.message.reply_html(
                "<b>Channel membership is required</b>\n\nJoin first, then press the confirm button:",
                reply_markup=get_join_inline_keyboard(),
                reply_to_message_id=update.message.message_id,
            )
            return

        await send_menu(
            context.bot, update.effective_chat.id,
            f"<b>🏠 Welcome to {bot_title}</b>\n\nChoose one of the options below:",
            get_main_inline_keyboard(user_id), "HTML",
        )
    except Exception as e:
        print(f"[START ERR] {e}")
        traceback.print_exc()


# ==============================================================================
# Glass button handler (all navigation and the admin panel on the same message)
# ==============================================================================
class _QProxy:
    def __init__(self, q, data=None):
        object.__setattr__(self, "_q", q)
        object.__setattr__(self, "data", q.data if data is None else data)
        object.__setattr__(self, "_answered", [False])

    async def answer(self, *a, **k):
        if isinstance(self._q, _QProxy):
            return await self._q.answer(*a, **k)
        if self._answered[0]:
            return
        self._answered[0] = True
        try:
            await self._q.answer(*a, **k)
        except Exception:
            pass

    def __getattr__(self, name):
        return getattr(self._q, name)


async def _redispatch(update, context, query, new_data):
    await _handle_callbacks_body(update, context, _QProxy(query, new_data))


async def handle_callbacks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = _QProxy(update.callback_query)
    try:
        await _handle_callbacks_body(update, context, query)
    except Exception as e:
        print(f"[CALLBACK ERR] {e}")
    finally:
        await query.answer()


async def _handle_callbacks_body(update, context, query):
    global CHANNEL_LINK, CHANNEL_NUMERIC_ID, CARD_NUMBER, CARD_NAME
    user_id = query.from_user.id
    u = get_user(user_id)
    if u["is_banned"] == 1:
        await query.answer("Your account has been banned.", show_alert=True)
        return
    if BOT_SETTINGS["locked"] and not is_admin(user_id):
        await query.answer("The bot is temporarily under maintenance.", show_alert=True)
        return

    data = query.data

    if data == "go_main":
        user_states[user_id] = None
        bot_info = await context.bot.get_me()
        bot_title = bot_info.first_name or bot_info.username or "Config Store"
        await safe_edit_or_send(
            context.bot,
            query,
            f"<b>🏠 {bot_title} Main Menu</b>\n\nChoose a section:",
            reply_markup=get_main_inline_keyboard(user_id),
        )
        return

    if data == "accept_terms":
        set_accepted_terms(user_id)
        if not await check_join(context.bot, user_id):
            await safe_edit_or_send(
                context.bot,
                query,
                "<b>Channel membership is required</b>",
                reply_markup=get_join_inline_keyboard(),
            )
            return
        await safe_edit_or_send(
            context.bot,
            query,
            "<b>✅ Terms accepted</b>\n\nChoose one of the options below:",
            reply_markup=get_main_inline_keyboard(user_id),
        )
        return

    if data == "check_join":
        if await check_join(context.bot, user_id):
            await safe_edit_or_send(
                context.bot,
                query,
                "<b>✅ Membership confirmed</b>",
                reply_markup=get_main_inline_keyboard(user_id),
            )
        else:
            await query.answer("You have not joined the channel yet!", show_alert=True)
        return

    if not is_admin(user_id) and not await check_join(context.bot, user_id):
        await safe_edit_or_send(
            context.bot,
            query,
            "<b>Channel membership is required</b>",
            reply_markup=get_join_inline_keyboard(),
        )
        return

    if data == "nav_test":
        if not is_admin(user_id) and u["has_received_test"] == 1:
            await query.answer("You have already received a test account.", show_alert=True)
            return

        next_n = _get_next_test_num()
        await safe_edit_or_send(
            context.bot,
            query,
            f"<b>⏳ Creating test account {TEST_USER_PREFIX}{next_n} on the panel...</b>",
        )

        info, err = await create_test_account_on_panel()
        if not info:
            await safe_edit_or_send(
                context.bot,
                query,
                f"<b>Error creating test account:</b>\n{err}",
                reply_markup=get_back_main_inline(),
            )
            return

        conn = sqlite3.connect(DB_NAME)
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO user_services (user_id, panel_username, sub_url, volume_gb, price, service_kind) VALUES (?, ?, ?, ?, 0, 'test')",
            (user_id, info["username"], info["subscription_url"], TEST_DATA_LIMIT_GB),
        )
        conn.commit()
        conn.close()
        if not is_admin(user_id):
            mark_test_received(user_id)

        try:
            await query.message.delete()
        except Exception:
            pass
        await deliver_pg_service(context.bot, query.message.chat_id, info, title="🎉 Your test account has been created")
        return

    if data.startswith("refresh_pg_"):
        uname = data.replace("refresh_pg_", "", 1)
        conn = sqlite3.connect(DB_NAME)
        saved_row = conn.cursor().execute(
            "SELECT sub_url, volume_gb FROM user_services WHERE panel_username = ? ORDER BY id DESC LIMIT 1",
            (uname,),
        ).fetchone()
        conn.close()
        saved_sub = saved_row[0] if saved_row and saved_row[0] else ""
        saved_vol = float(saved_row[1]) if saved_row and saved_row[1] else 0.0

        api = PasarGuardAPI()
        stats = await asyncio.to_thread(api.get_user_info, uname)
        if not stats:
            await query.answer("Could not fetch usage from the panel.", show_alert=True)
            return

        if not stats.get("subscription_url") and saved_sub:
            stats["subscription_url"] = saved_sub
        if not stats.get("data_limit") and saved_vol > 0:
            limit_b = int(round(saved_vol * (1024**3)))
            stats["data_limit"] = limit_b
            stats["remaining_traffic"] = max(0, limit_b - int(stats.get("used_traffic") or 0))

        caption = build_service_caption(stats, title="📊 Service usage status")
        sub_url = stats.get("subscription_url", "")
        rows = []
        if sub_url and sub_url.startswith("http"):
            rows.append([btn("🔗 Subscription Link", url=sub_url, style="primary")])
        rows.append([btn("🔄 Refresh usage again", callback_data=f"refresh_pg_{uname}", style="success")])
        rows.append([btn("🏠 Back to Main Menu", callback_data="go_main", style="danger")])
        try:
            if query.message.photo:
                await query.edit_message_caption(caption=caption, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(rows))
            else:
                await query.edit_message_text(caption, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(rows))
        except Exception:
            await query.answer("Usage is already up to date.")
        return

    if data == "nav_buy":
        await safe_edit_or_send(
            context.bot,
            query,
            f"<b>🛒 Buy Subscription</b>\n\n"
            f"Price per GB: {PRICE_PER_GB:,} Toman\n"
            f"Custom volume: {MIN_CUSTOM_GB} GB minimum\n\n"
            f"Choose a product or a custom volume:",
            reply_markup=get_buy_menu_inline(),
        )
        return

    if data.startswith("pick_prod_"):
        p_id = int(data.split("_")[2])
        conn = sqlite3.connect(DB_NAME)
        row = conn.cursor().execute("SELECT name, volume_gb FROM products WHERE id = ?", (p_id,)).fetchone()
        conn.close()
        if not row:
            await query.answer("Product not found.", show_alert=True)
            return
        name, vol_gb = row[0], float(row[1])
        price = calc_price(vol_gb)
        user_states[user_id] = {
            "action": "waiting_order_username",
            "title": name,
            "volume_gb": vol_gb,
            "price": price,
        }
        await safe_edit_or_send(
            context.bot,
            query,
            build_username_banner(vol_gb, price),
            reply_markup=get_cancel_inline(),
        )
        return

    if data == "pick_custom_vol":
        user_states[user_id] = {"action": "waiting_custom_volume"}
        await safe_edit_or_send(
            context.bot,
            query,
            f"<b>⚡ Buy Custom Volume</b>\n\n"
            f"Enter the volume in GB (minimum {MIN_CUSTOM_GB} GB)\n"
            f"Price per GB: {PRICE_PER_GB:,} Toman",
            reply_markup=get_cancel_inline(),
        )
        return

    if data == "pay_wallet":
        st = user_states.get(user_id)
        if not isinstance(st, dict) or st.get("action") != "selecting_payment":
            await query.answer("The order has expired.", show_alert=True)
            return
        price = int(st["price"])
        vol_gb = float(st["volume_gb"])
        req_user = st["req_username"]
        if u["balance"] < price:
            await query.answer(
                f"Insufficient balance! Balance: {u['balance']:,} | Price: {price:,}",
                show_alert=True,
            )
            return

        await safe_edit_or_send(context.bot, query, "<b>⏳ Creating the account on the panel...</b>")
        api = PasarGuardAPI()
        info, err = await asyncio.to_thread(api.create_user, req_user, vol_gb)
        if not info:
            await safe_edit_or_send(
                context.bot,
                query,
                f"<b>Error creating account:</b>\n{err}",
                reply_markup=get_back_main_inline(),
            )
            return

        update_user_balance(user_id, -price)
        conn = sqlite3.connect(DB_NAME)
        conn.cursor().execute(
            "INSERT INTO user_services (user_id, panel_username, sub_url, volume_gb, price, service_kind) VALUES (?, ?, ?, ?, ?, 'buy')",
            (user_id, info["username"], info["subscription_url"], vol_gb, price),
        )
        conn.commit()
        conn.close()
        user_states[user_id] = None

        try:
            await query.message.delete()
        except Exception:
            pass
        await deliver_pg_service(context.bot, query.message.chat_id, info, title="✅ Your service has been created")
        return

    if data == "pay_card":
        st = user_states.get(user_id)
        if not isinstance(st, dict) or st.get("action") != "selecting_payment":
            await query.answer("The order has expired.", show_alert=True)
            return
        price = int(st["price"])
        vol_gb = float(st["volume_gb"])
        req_user = st["req_username"]
        user_states[user_id] = {
            "action": "waiting_buy_receipt",
            "price": price,
            "volume_gb": vol_gb,
            "req_username": req_user,
        }
        await safe_edit_or_send(
            context.bot,
            query,
            f"<b>💳 Card-to-card payment</b>\n\n"
            f"Name: <code>{req_user}</code>\n"
            f"Volume: {vol_gb:g} GB\n"
            f"Amount: {price:,} Toman\n\n"
            f"Card: <code>{CARD_NUMBER}</code>\nHolder: {CARD_NAME}\n\n"
            f"Send the receipt photo:",
            reply_markup=get_cancel_inline(),
        )
        return

    if data == "nav_services":
        conn = sqlite3.connect(DB_NAME)
        rows = conn.cursor().execute(
            "SELECT id, panel_username, volume_gb FROM user_services WHERE user_id = ? ORDER BY id DESC",
            (user_id,),
        ).fetchall()
        conn.close()
        if not rows:
            await safe_edit_or_send(
                context.bot,
                query,
                "You have no registered services.",
                reply_markup=get_back_main_inline(),
            )
            return
        kb_rows = [
            [btn(f"🧾 {r[1]} ({r[2]:g} GB)", callback_data=f"srv_view_{r[0]}", style="primary")]
            for r in rows
        ]
        kb_rows.append([btn("🏠 Back to Main Menu", callback_data="go_main", style="danger")])
        await safe_edit_or_send(
            context.bot,
            query,
            "<b>🛍 My Services</b>\n\nChoose a service:",
            reply_markup=InlineKeyboardMarkup(kb_rows),
        )
        return

    if data.startswith("srv_view_"):
        srv_id = int(data.split("_")[2])
        conn = sqlite3.connect(DB_NAME)
        row = conn.cursor().execute(
            "SELECT id, panel_username, sub_url, volume_gb FROM user_services WHERE id = ? AND user_id = ?",
            (srv_id, user_id),
        ).fetchone()
        conn.close()
        if not row:
            await query.answer("Service not found.", show_alert=True)
            return
        _, uname, sub_url, vol_gb = row
        api = PasarGuardAPI()
        live = await asyncio.to_thread(api.get_user_info, uname)
        if live:
            live["subscription_url"] = live.get("subscription_url") or sub_url
            body = build_service_caption(live, title=f"🧾 Service {uname}")
        else:
            body = f"<b>🧾 Service:</b> <code>{uname}</code>\nVolume: {vol_gb:g} GB\nLink:\n<code>{sub_url}</code>"

        rows = []
        if sub_url and sub_url.startswith("http"):
            rows.append([btn("🔗 Subscription Link", url=sub_url, style="primary")])
            rows.append([btn("📷 Send QR Code", callback_data=f"srv_qr_{srv_id}", style="primary")])
        rows.append([btn("🔄 Renew Service", callback_data=f"srv_renew_{srv_id}", style="success")])
        rows.append([btn("🔙 Back", callback_data="nav_services", style="danger")])
        await safe_edit_or_send(context.bot, query, body, reply_markup=InlineKeyboardMarkup(rows))
        return

    if data.startswith("srv_qr_"):
        srv_id = int(data.split("_")[2])
        conn = sqlite3.connect(DB_NAME)
        row = conn.cursor().execute(
            "SELECT panel_username, sub_url FROM user_services WHERE id = ? AND user_id = ?", (srv_id, user_id)
        ).fetchone()
        conn.close()
        if not row or not row[1]:
            await query.answer("Subscription link not found.", show_alert=True)
            return
        qr_bytes = await asyncio.to_thread(get_qr_bytes, row[1])
        if qr_bytes:
            await context.bot.send_photo(
                query.message.chat_id,
                photo=InputFile(io.BytesIO(qr_bytes), filename=f"{row[0]}.png"),
                caption=f"QR code: <code>{row[0]}</code>\n<code>{row[1]}</code>",
                parse_mode="HTML",
                reply_markup=get_back_main_inline(),
            )
        return

    if data.startswith("srv_renew_"):
        srv_id = int(data.split("_")[2])
        conn = sqlite3.connect(DB_NAME)
        row = conn.cursor().execute(
            "SELECT panel_username, volume_gb FROM user_services WHERE id = ? AND user_id = ?", (srv_id, user_id)
        ).fetchone()
        conn.close()
        if not row:
            await query.answer("Service not found.", show_alert=True)
            return
        uname = row[0]
        renew_vol = float(row[1]) if float(row[1]) >= MIN_CUSTOM_GB else float(MIN_CUSTOM_GB)
        renew_price = calc_price(renew_vol)
        user_states[user_id] = {
            "action": "renew_choose_pay",
            "srv_id": srv_id,
            "panel_username": uname,
            "volume_gb": renew_vol,
            "price": renew_price,
        }
        await safe_edit_or_send(
            context.bot,
            query,
            f"<b>🔄 Renew service {uname}</b>\n\n"
            f"Volume: {renew_vol:g} GB\n"
            f"Amount: {renew_price:,} Toman\n"
            f"Balance: {u['balance']:,} Toman",
            reply_markup=InlineKeyboardMarkup(
                [
                    [btn("🏦 Renew with wallet", callback_data="renew_pay_wallet", style="success")],
                    [btn("💳 Renew card-to-card", callback_data="renew_pay_card", style="primary")],
                    [btn("🔙 Back", callback_data=f"srv_view_{srv_id}", style="danger")],
                ]
            ),
        )
        return

    if data == "renew_pay_wallet":
        st = user_states.get(user_id)
        if not isinstance(st, dict) or st.get("action") != "renew_choose_pay":
            await query.answer("The request has expired.", show_alert=True)
            return
        price = int(st["price"])
        uname = st["panel_username"]
        vol_gb = float(st["volume_gb"])
        if u["balance"] < price:
            await query.answer("Insufficient wallet balance!", show_alert=True)
            return
        api = PasarGuardAPI()
        res_info, err = await asyncio.to_thread(api.renew_user_add_volume, uname, vol_gb)
        if not res_info:
            await query.answer(f"Renewal error: {err}", show_alert=True)
            return
        update_user_balance(user_id, -price)
        conn = sqlite3.connect(DB_NAME)
        conn.cursor().execute(
            "UPDATE user_services SET volume_gb = volume_gb + ? WHERE id = ? AND user_id = ?",
            (vol_gb, st["srv_id"], user_id),
        )
        conn.commit()
        conn.close()
        user_states[user_id] = None
        await safe_edit_or_send(
            context.bot,
            query,
            build_service_caption(res_info, title=f"✅ Service {uname} renewed"),
            reply_markup=get_back_main_inline(),
        )
        return

    if data == "renew_pay_card":
        st = user_states.get(user_id)
        if not isinstance(st, dict) or st.get("action") != "renew_choose_pay":
            await query.answer("The request has expired.", show_alert=True)
            return
        user_states[user_id] = {
            "action": "waiting_renew_receipt",
            "srv_id": st["srv_id"],
            "panel_username": st["panel_username"],
            "volume_gb": st["volume_gb"],
            "price": st["price"],
        }
        await safe_edit_or_send(
            context.bot,
            query,
            f"<b>💳 Card-to-card renewal ({st['panel_username']})</b>\n\n"
            f"Amount: {st['price']:,} Toman\n"
            f"Card: <code>{CARD_NUMBER}</code>\nHolder: {CARD_NAME}\n\n"
            f"Send the receipt photo:",
            reply_markup=get_cancel_inline(),
        )
        return

    if data == "nav_wallet":
        await safe_edit_or_send(
            context.bot,
            query,
            f"<b>🏦 Wallet</b>\n\nBalance: {u['balance']:,} Toman",
            reply_markup=InlineKeyboardMarkup(
                [
                    [btn("➕ Top Up Wallet", callback_data="wallet_charge", style="success")],
                    [btn("🏠 Back to Main Menu", callback_data="go_main", style="danger")],
                ]
            ),
        )
        return

    if data == "wallet_charge":
        user_states[user_id] = "waiting_for_charge_amount"
        await safe_edit_or_send(
            context.bot,
            query,
            "<b>➕ Top Up Wallet</b>\n\nEnter the amount in Toman (example: 50000):",
            reply_markup=get_cancel_inline(),
        )
        return

    if data == "nav_support":
        user_states[user_id] = "waiting_for_support_msg"
        await safe_edit_or_send(
            context.bot,
            query,
            "<b>☎️ Support</b>\n\nSend your message:",
            reply_markup=get_cancel_inline(),
        )
        return

    # ==========================================================================
    # Admin panel + guide for each button (on the same message)
    # ==========================================================================
    if not is_admin(user_id):
        return

    if data == "menu_admin_inline":
        user_states[user_id] = None
        await safe_edit_or_send(
            context.bot,
            query,
            "<b>👨‍💼 Admin Panel</b>\n\nChoose a section 👇",
            reply_markup=get_admin_inline_keyboard(),
        )
        return

    if data in ("adm_products", "adm_settings", "adm_forcejoin", "adm_advanced"):
        user_states[user_id] = None

    if data == "adm_products":
        prods = get_products()
        rows = [
            [btn(f"🗑 Delete {p[1]} ({p[2]:g} GB)", callback_data=f"adm_del_prod_{p[0]}", style="danger")]
            for p in prods
        ]
        rows.append([btn("➕ Add New Product", callback_data="adm_add_prod", style="success")])
        rows.append([btn("🔙 Back", callback_data="menu_admin_inline", style="primary")])
        await safe_edit_or_send(
            context.bot,
            query,
            f"<b>📦 Manage Products</b>\n\n"
            f"📘 <b>Guide:</b> To add a product press \"Add New Product\", then enter the name and volume (GB); the price is calculated automatically.\n"
            f"Rate: {PRICE_PER_GB:,} Toman / GB",
            reply_markup=InlineKeyboardMarkup(rows),
        )
        return

    if data == "adm_add_prod":
        user_states[user_id] = "waiting_prod_name"
        await safe_edit_or_send(
            context.bot,
            query,
            "<b>➕ Add Product</b>\n\n📘 Guide: First send the product name, then enter the volume in GB in the next step.",
            reply_markup=InlineKeyboardMarkup([[btn("🔙 Back", callback_data="adm_products", style="primary")]]),
        )
        return

    if data.startswith("adm_del_prod_"):
        p_id = int(data.split("_")[3])
        conn = sqlite3.connect(DB_NAME)
        conn.cursor().execute("DELETE FROM products WHERE id = ?", (p_id,))
        conn.commit()
        conn.close()
        await query.answer("Product deleted.")
        await _redispatch(update, context, query, "adm_products")
        return

    if data == "adm_stats":
        conn = sqlite3.connect(DB_NAME)
        cur = conn.cursor()
        u_cnt = cur.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        s_cnt = cur.execute("SELECT COUNT(*) FROM user_services").fetchone()[0]
        p_cnt = cur.execute("SELECT COUNT(*) FROM products").fetchone()[0]
        conn.close()
        up = format_uptime(time.time() - BOT_START_TIME)
        started = datetime.datetime.fromtimestamp(BOT_START_TIME).strftime("%Y-%m-%d %H:%M:%S")
        await safe_edit_or_send(
            context.bot,
            query,
            "<b>📊 Bot Stats</b>\n\n"
            f"👥 Users: {u_cnt}\n🛒 Services: {s_cnt}\n📦 Products: {p_cnt}\n"
            f"🧪 Next test: {TEST_USER_PREFIX}{_get_next_test_num()}\n\n"
            f"⏱ <b>Online since:</b> {started}\n<b>Uptime:</b> {up}",
            reply_markup=InlineKeyboardMarkup([
                [btn("🔄 Refresh", callback_data="adm_stats", style="success")],
                [btn("🔙 Back", callback_data="menu_admin_inline", style="primary")],
            ]),
        )
        return

    if data == "adm_settings":
        await safe_edit_or_send(
            context.bot,
            query,
            f"<b>⚙️ General Settings</b>\n\n"
            f"📘 Guide: change the card number, card holder name or the starting number of test accounts here.\n\n"
            f"Card: <code>{CARD_NUMBER}</code> ({CARD_NAME})\n"
            f"Price per GB: {PRICE_PER_GB:,} Toman\n"
            f"Next test: {TEST_USER_PREFIX}{_get_next_test_num()}",
            reply_markup=InlineKeyboardMarkup(
                [
                    [btn("💳 Set Bank Card", callback_data="adm_set_card", style="primary")],
                    [btn("🔢 Set Test Counter", callback_data="adm_set_test_num", style="success")],
                    [btn("🔙 Back", callback_data="menu_admin_inline", style="danger")],
                ]
            ),
        )
        return

    if data == "adm_session_source":
        if user_id not in OWNER_IDS:
            await context.bot.send_message(chat_id=user_id, text="⛔ This section is for the bot owner only (the zip contains the token and panel password).")
            return
        wait = await context.bot.send_message(chat_id=user_id, text="⏳ Building the full zip and checking the panel...")
        try:
            buf, fname, caption = await asyncio.to_thread(build_session_zip)
            await context.bot.send_document(
                chat_id=user_id,
                document=InputFile(buf, filename=fname),
                caption=caption[:1000],
            )
        except Exception as e:
            await context.bot.send_message(chat_id=user_id, text=f"❌ Zip creation failed: {e}")
        try:
            await wait.delete()
        except Exception:
            pass
        return

    if data == "adm_change_panel":
        if user_id not in OWNER_IDS:
            await context.bot.send_message(chat_id=user_id, text="⛔ Changing the panel is for the bot owner only.")
            return
        user_states[user_id] = "waiting_panel_url"
        await safe_edit_or_send(
            context.bot,
            query,
            "<b>🔄 Change Panel</b>\n\n"
            "<b>Current panel:</b>\n"
            f"🔗 Link: <code>{PANEL_BASE_URL}</code>\n"
            f"👤 Username: <code>{PANEL_USERNAME}</code>\n"
            f"🔑 Password: <code>{PANEL_PASSWORD}</code>\n\n"
            "1️⃣ Send the <b>new panel link</b>.\n"
            "(To cancel: \"cancel\")",
            reply_markup=back_kb("menu_admin_inline", "danger"),
        )
        return

    if data == "adm_set_card":
        user_states[user_id] = "waiting_card_num"
        await safe_edit_or_send(
            context.bot,
            query,
            "<b>💳 Set Bank Card</b>\n\n📘 Guide: Send the new card number; then the card holder name will be requested.",
            reply_markup=back_kb("adm_settings"),
        )
        return

    if data == "adm_set_test_num":
        user_states[user_id] = "waiting_test_num"
        await safe_edit_or_send(
            context.bot,
            query,
            f"<b>🔢 Set Test Counter</b>\n\n📘 Guide: Enter the new starting number as a digit (example: 1 -> {TEST_USER_PREFIX}1).",
            reply_markup=back_kb("adm_settings"),
        )
        return

    if data == "adm_broadcast":
        user_states[user_id] = "waiting_broadcast"
        await safe_edit_or_send(
            context.bot,
            query,
            "<b>📢 Broadcast</b>\n\n📘 Guide: Send the message text to deliver it to all bot users.",
            reply_markup=back_kb("menu_admin_inline"),
        )
        return

    if data == "adm_forcejoin":
        st = "On" if is_force_join_enabled() else "Off"
        await safe_edit_or_send(
            context.bot,
            query,
            f"<b>🔒 Force Join</b>\n\n"
            f"📘 Guide: First set the channel, then turn force join on/off.\n\n"
            f"Status: {st}\nLink: {CHANNEL_LINK}\nChannel ID: <code>{CHANNEL_NUMERIC_ID}</code>",
            reply_markup=InlineKeyboardMarkup(
                [
                    [btn("🔄 Toggle Status", callback_data="adm_toggle_fj", style="primary")],
                    [btn("📢 Set Channel", callback_data="adm_set_ch", style="success")],
                    [btn("🔙 Back", callback_data="menu_admin_inline", style="danger")],
                ]
            ),
        )
        return

    if data == "adm_toggle_fj":
        set_setting("force_join_enabled", "0" if is_force_join_enabled() else "1")
        await _redispatch(update, context, query, "adm_forcejoin")
        return

    if data == "adm_set_ch":
        user_states[user_id] = "waiting_ch_link"
        await safe_edit_or_send(
            context.bot,
            query,
            "<b>📢 Set Channel</b>\n\n📘 Guide: Send the channel link; then the numeric channel ID will be requested.",
            reply_markup=back_kb("adm_forcejoin"),
        )
        return

    if data == "adm_advanced":
        await safe_edit_or_send(
            context.bot,
            query,
            "<b>👥 Manage Users</b>\n\n"
            "📘 <b>How to use the buttons:</b>\n"
            "• <b>User Info:</b> Send the user's numeric ID to see balance, ban status and <b>number of configs</b>.\n"
            "• <b>Add Balance:</b> Send the format <code>user_id amount</code> (example: <code>123456789 50000</code>).\n"
            "• <b>Deduct Balance:</b> Send the format <code>user_id amount</code> (example: <code>123456789 20000</code>).\n"
            "• <b>Ban / Unban:</b> Send the user's numeric ID.\n"
            "• <b>Bulk Credit:</b> Enter the amount as a number to add it to all users.\n"
            "• <b>Add / Remove Admin:</b> Send the user's numeric ID.",
            reply_markup=get_advanced_users_inline(),
        )
        return

    if data.startswith("cap_"):
        cid = data.split("_")[1]
        if cid == "16":
            BOT_SETTINGS["locked"] = not BOT_SETTINGS["locked"]
            await query.answer("Lock enabled." if BOT_SETTINGS["locked"] else "Lock disabled.", show_alert=True)
            return

        guides = {
            "1": "📘 Guide: Send the user's numeric ID (example: <code>123456789</code>).",
            "2": "📘 Guide: Send the user ID and amount separated by a space:\n<code>user_id amount</code>\nExample: <code>123456789 50000</code>",
            "3": "📘 Guide: Send the user ID and the amount to deduct separated by a space:\n<code>user_id amount</code>\nExample: <code>123456789 20000</code>",
            "4": "📘 Guide: Send the user's numeric ID to ban.",
            "5": "📘 Guide: Send the user's numeric ID to unban.",
            "8": "📘 Guide: Enter the bulk credit amount as a number (example: 10000).",
            "11": "📘 Guide: Send the numeric ID of the user to make admin.",
            "12": "📘 Guide: Send the numeric ID of the admin to remove.",
        }
        user_states[user_id] = f"cap_{cid}"
        await safe_edit_or_send(
            context.bot,
            query,
            guides.get(cid, "Enter the value:"),
            reply_markup=InlineKeyboardMarkup([[btn("🔙 Back", callback_data="adm_advanced", style="primary")]]),
        )
        return

    if data.startswith("adm_manbal_"):
        target_uid = int(data.split("_")[2])
        user_states[user_id] = {"action": "admin_manual_balance", "target_uid": target_uid}
        await context.bot.send_message(
            query.message.chat_id,
            f"<b>💰 Manual Balance</b>\n"
            f"📘 Guide: Reply to the receipt, or send the amount here as a number to add it to the balance of user <code>{target_uid}</code> (example: 50000).",
            parse_mode="HTML",
            reply_to_message_id=query.message.message_id,
        )
        return

    if data.startswith("adm_ban_"):
        target_uid = int(data.split("_")[2])
        set_user_banned(target_uid, 1)
        await query.answer("User banned.", show_alert=True)
        try:
            await query.edit_message_caption(caption=(query.message.caption or "") + "\n\n🚫 <b>User banned.</b>", parse_mode="HTML")
        except Exception:
            pass
        return

    if data.startswith("adm_no_"):
        parts = data.split("_")
        target_uid = int(parts[3])
        try:
            await context.bot.send_message(target_uid, "❌ Your receipt was rejected by the admins.")
        except Exception:
            pass
        try:
            await query.edit_message_caption(caption=(query.message.caption or "") + "\n\n❌ <b>Rejected.</b>", parse_mode="HTML")
        except Exception:
            await query.edit_message_text((query.message.text or "") + "\n\n❌ <b>Rejected.</b>", parse_mode="HTML")
        return

    if data.startswith("adm_ok_"):
        parts = data.split("_", 4)
        kind = parts[2]
        target_uid = int(parts[3])
        extra = parts[4] if len(parts) > 4 else ""

        if kind == "charge":
            amt = int(extra)
            update_user_balance(target_uid, amt)
            await context.bot.send_message(
                target_uid,
                f"✅ Your account was credited with {amt:,} Toman.",
                parse_mode="HTML",
                reply_markup=get_main_inline_keyboard(target_uid),
            )
            await query.edit_message_caption(
                caption=(query.message.caption or "") + f"\n\n✅ <b>Approved ({amt:,} Toman).</b>",
                parse_mode="HTML",
            )
            return

        if kind == "buy":
            vol_str, req_user, pr_str = extra.split("|", 2)
            vol_gb = float(vol_str)
            price = int(pr_str)
            api = PasarGuardAPI()
            info, err = await asyncio.to_thread(api.create_user, req_user, vol_gb)
            if not info:
                await query.answer(f"Error creating user on the panel: {err}", show_alert=True)
                return
            conn = sqlite3.connect(DB_NAME)
            conn.cursor().execute(
                "INSERT INTO user_services (user_id, panel_username, sub_url, volume_gb, price, service_kind) VALUES (?, ?, ?, ?, ?, 'buy')",
                (target_uid, info["username"], info["subscription_url"], vol_gb, price),
            )
            conn.commit()
            conn.close()
            await deliver_pg_service(context.bot, target_uid, info, title="✅ Receipt approved and service created")
            await query.edit_message_caption(
                caption=(query.message.caption or "") + f"\n\n✅ <b>Created ({info['username']}).</b>",
                parse_mode="HTML",
            )
            return

        if kind == "renew":
            srv_id_s, uname, vol_str = extra.split("|", 2)
            vol_gb = float(vol_str)
            api = PasarGuardAPI()
            res_info, err = await asyncio.to_thread(api.renew_user_add_volume, uname, vol_gb)
            if not res_info:
                await query.answer(f"Renewal error on the panel: {err}", show_alert=True)
                return
            conn = sqlite3.connect(DB_NAME)
            conn.cursor().execute(
                "UPDATE user_services SET volume_gb = volume_gb + ? WHERE id = ? AND user_id = ?",
                (vol_gb, int(srv_id_s), target_uid),
            )
            conn.commit()
            conn.close()
            await deliver_pg_service(context.bot, target_uid, res_info, title=f"✅ Renewal of {uname} approved")
            await query.edit_message_caption(
                caption=(query.message.caption or "") + f"\n\n✅ <b>Renewed ({uname}).</b>",
                parse_mode="HTML",
            )
            return


# ==============================================================================
# Text message handler
# ==============================================================================
async def handle_text_messages(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global CARD_NUMBER, CARD_NAME, CHANNEL_LINK, CHANNEL_NUMERIC_ID
    user_id = update.effective_user.id
    u = get_user(user_id)
    if u["is_banned"] == 1:
        return
    if BOT_SETTINGS["locked"] and not is_admin(user_id):
        return

    text = (update.message.text or "").strip()
    state = user_states.get(user_id)

    if is_admin(user_id):
        replied_msg_id = update.message.reply_to_message.message_id if update.message.reply_to_message else None
        if replied_msg_id and replied_msg_id in receipt_threads:
            try:
                amt = fa_int(text)
                target_uid = receipt_threads[replied_msg_id]
                update_user_balance(target_uid, amt)
                await context.bot.send_message(
                    target_uid,
                    f"✅ {amt:,} Toman was added to your balance.",
                    reply_markup=get_main_inline_keyboard(target_uid),
                )
                await update.message.reply_text(
                    f"✅ Balance of user {target_uid} increased by {amt:,} Toman.",
                    reply_to_message_id=replied_msg_id,
                )
                return
            except Exception:
                pass

        if isinstance(state, dict) and state.get("action") == "admin_manual_balance":
            try:
                amt = fa_int(text)
                target_uid = int(state["target_uid"])
                update_user_balance(target_uid, amt)
                user_states[user_id] = None
                await context.bot.send_message(
                    target_uid,
                    f"✅ {amt:,} Toman was added to your balance.",
                    reply_markup=get_main_inline_keyboard(target_uid),
                )
                await update.message.reply_text(
                    f"✅ Balance of user {target_uid} increased by {amt:,} Toman.",
                    reply_markup=get_admin_inline_keyboard(),
                )
                return
            except Exception:
                await update.message.reply_text("Enter a valid amount (example: 50000):")
                return

    if is_admin(user_id) and update.message.reply_to_message:
        tid = support_threads.get(update.message.reply_to_message.message_id)
        if tid:
            await context.bot.send_message(
                tid,
                f"<b>📩 Support reply:</b>\n\n{text}",
                parse_mode="HTML",
                reply_markup=get_main_inline_keyboard(tid),
            )
            await update.message.reply_text("✅ Reply sent.")
            return

    if isinstance(state, dict) and state.get("action") == "waiting_custom_volume":
        try:
            vol_gb = fa_float(text)
        except Exception:
            await update.message.reply_text("Enter numbers only (example: 15):")
            return
        if vol_gb < MIN_CUSTOM_GB:
            await update.message.reply_text(
                f"Custom volume must be at least {MIN_CUSTOM_GB} GB. Enter it again:"
            )
            return
        price = calc_price(vol_gb)
        user_states[user_id] = {
            "action": "waiting_order_username",
            "title": f"{vol_gb:g} GB",
            "volume_gb": vol_gb,
            "price": price,
        }
        await update.message.reply_html(
            build_username_banner(vol_gb, price),
            reply_markup=get_cancel_inline(),
        )
        return

    if isinstance(state, dict) and state.get("action") == "waiting_order_username":
        clean_u = sanitize_panel_username(text)
        vol_gb = float(state["volume_gb"])
        price = int(state["price"])
        title = state["title"]
        user_states[user_id] = {
            "action": "selecting_payment",
            "title": title,
            "volume_gb": vol_gb,
            "price": price,
            "req_username": clean_u,
        }
        await update.message.reply_html(
            f"<b>🧾 Final order confirmation</b>\n\n"
            f"Plan: {title}\n"
            f"Name: <code>{clean_u}</code>\n"
            f"Volume: {vol_gb:g} GB\n"
            f"Amount: {price:,} Toman\n"
            f"Balance: {u['balance']:,} Toman",
            reply_markup=get_pay_methods_inline(price),
        )
        return

    if state == "waiting_for_charge_amount":
        try:
            amt = fa_int(text)
        except Exception:
            await update.message.reply_text("Enter a number (example: 50000):")
            return
        if amt < 1000:
            await update.message.reply_text("The minimum amount is 1000 Toman:")
            return
        user_states[user_id] = {"action": "waiting_charge_receipt", "amount": amt}
        await update.message.reply_html(
            f"<b>💳 Wallet top-up</b>\n\nAmount: {amt:,} Toman\n"
            f"Card: <code>{CARD_NUMBER}</code>\nHolder: {CARD_NAME}\n\nSend the receipt photo:",
            reply_markup=get_cancel_inline(),
        )
        return

    if state == "waiting_for_support_msg":
        user_states[user_id] = None
        uname = f"@{update.effective_user.username}" if update.effective_user.username else "no_username"
        for aid in OWNER_IDS:
            try:
                m = await context.bot.send_message(
                    aid,
                    f"📩 <b>Support message</b>\nUser ID: <code>{user_id}</code> ({uname})\n\n{text}",
                    parse_mode="HTML",
                )
                support_threads[m.message_id] = user_id
            except Exception:
                pass
        await send_menu(context.bot, update.effective_chat.id, "✅ Your message was sent.", get_main_inline_keyboard(user_id))
        return

    if is_admin(user_id) and state is not None:
        if state in ("waiting_panel_url",) or (isinstance(state, dict) and str(state.get("action", "")).startswith("panel_")):
            if user_id not in OWNER_IDS:
                user_states[user_id] = None
                return
            if text.strip().lower() in ("/cancel", "cancel"):
                user_states[user_id] = None
                await send_menu(context.bot, update.effective_chat.id, "Cancelled.", get_admin_inline_keyboard())
                return
            if state == "waiting_panel_url":
                user_states[user_id] = {"action": "panel_user", "url": _normalize_panel_url(text)}
                await send_menu(context.bot, update.effective_chat.id,
                    f"✅ Link: {user_states[user_id]['url']}\n\n2️⃣ Now send the panel <b>username</b>:",
                    back_kb("adm_change_panel", "danger"), "HTML")
                return
            if state.get("action") == "panel_user":
                user_states[user_id] = {"action": "panel_pass", "url": state["url"], "user": text.strip()}
                await send_menu(context.bot, update.effective_chat.id, "3️⃣ Now send the panel <b>password</b> (your message will be deleted after login):", back_kb("adm_change_panel", "danger"), "HTML")
                return
            if state.get("action") == "panel_pass":
                pw = text.strip()
                try:
                    await update.message.delete()
                except Exception:
                    pass
                user_states[user_id] = None
                wait = await context.bot.send_message(chat_id=user_id, text="⏳ Logging in to the new panel...")
                ok, msg = await asyncio.to_thread(apply_new_panel, state["url"], state["user"], pw)
                try:
                    await wait.delete()
                except Exception:
                    pass
                await send_menu(context.bot, user_id, msg, get_admin_inline_keyboard())
                return
        if state == "waiting_prod_name":
            user_states[user_id] = {"action": "waiting_prod_vol", "name": text}
            await send_menu(context.bot, update.effective_chat.id, "Enter the product volume in GB (example: 20):", back_kb("adm_products"))
            return

        if isinstance(state, dict) and state.get("action") == "waiting_prod_vol":
            try:
                vol_gb = fa_float(text)
            except Exception:
                await update.message.reply_text("Enter numbers only:")
                return
            auto_price = calc_price(vol_gb)
            conn = sqlite3.connect(DB_NAME)
            conn.cursor().execute(
                "INSERT INTO products (name, volume_gb, price) VALUES (?, ?, ?)",
                (state["name"], vol_gb, auto_price),
            )
            conn.commit()
            conn.close()
            user_states[user_id] = None
            await update.message.reply_html(
                f"✅ Product <b>{state['name']}</b> ({vol_gb:g} GB) saved with price {auto_price:,} Toman.",
                reply_markup=get_admin_inline_keyboard(),
            )
            return

        if state == "waiting_card_num":
            user_states[user_id] = {"action": "waiting_card_name", "card": to_en_digits(text)}
            await send_menu(context.bot, update.effective_chat.id, "Enter the card holder name:", back_kb("adm_settings"))
            return

        if isinstance(state, dict) and state.get("action") == "waiting_card_name":
            CARD_NUMBER = state["card"]
            CARD_NAME = text
            set_setting("card_number", CARD_NUMBER)
            set_setting("card_name", CARD_NAME)
            user_states[user_id] = None
            await send_menu(context.bot, update.effective_chat.id, "✅ Card saved.", get_admin_inline_keyboard())
            return

        if state == "waiting_test_num":
            _set_next_test_num(fa_int(text))
            user_states[user_id] = None
            await send_menu(context.bot, update.effective_chat.id, "✅ Test counter saved.", get_admin_inline_keyboard())
            return

        if state == "waiting_broadcast":
            user_states[user_id] = None
            conn = sqlite3.connect(DB_NAME)
            users = conn.cursor().execute("SELECT user_id FROM users").fetchall()
            conn.close()
            cnt = 0
            for (uid,) in users:
                try:
                    await context.bot.send_message(uid, f"<b>📢 Announcement</b>\n\n{text}", parse_mode="HTML")
                    cnt += 1
                except Exception:
                    pass
            await send_menu(context.bot, update.effective_chat.id, f"✅ Sent to {cnt} users.", get_admin_inline_keyboard())
            return

        if state == "waiting_ch_link":
            user_states[user_id] = {"action": "waiting_ch_id", "link": text}
            await send_menu(context.bot, update.effective_chat.id, "Enter the numeric channel ID (example: -1001234567890):", back_kb("adm_forcejoin"))
            return

        if isinstance(state, dict) and state.get("action") == "waiting_ch_id":
            nid = normalize_channel_id(text)
            if nid:
                CHANNEL_LINK = state["link"]
                CHANNEL_NUMERIC_ID = nid
                set_setting("channel_link", CHANNEL_LINK)
                set_setting("channel_numeric_id", str(nid))
                user_states[user_id] = None
                await send_menu(context.bot, update.effective_chat.id, "✅ Channel saved.", get_admin_inline_keyboard())
            return

        if isinstance(state, str) and state.startswith("cap_"):
            cid = state.replace("cap_", "")
            user_states[user_id] = None
            try:
                if cid == "1":
                    tid = fa_int(text)
                    uu = get_user(tid)
                    cfg_cnt = get_user_config_count(tid)
                    await update.message.reply_text(
                        f"User ID: {tid}\n"
                        f"Configs: {cfg_cnt}\n"
                        f"Balance: {uu['balance']:,} Toman\n"
                        f"Banned: {uu['is_banned']}\n"
                        f"Received test: {uu['has_received_test']}",
                        reply_markup=get_admin_inline_keyboard(),
                    )
                elif cid == "2":
                    tid, amt = map(fa_int, text.split())
                    update_user_balance(tid, amt)
                    await send_menu(context.bot, update.effective_chat.id, f"✅ {amt:,} Toman added to the balance of {tid}.", get_admin_inline_keyboard())
                elif cid == "3":
                    tid, amt = map(fa_int, text.split())
                    update_user_balance(tid, -abs(amt))
                    await send_menu(context.bot, update.effective_chat.id, f"✅ {abs(amt):,} Toman deducted from the balance of {tid}.", get_admin_inline_keyboard())
                elif cid == "4":
                    set_user_banned(fa_int(text), 1)
                    await send_menu(context.bot, update.effective_chat.id, "✅ User banned.", get_admin_inline_keyboard())
                elif cid == "5":
                    set_user_banned(fa_int(text), 0)
                    await send_menu(context.bot, update.effective_chat.id, "✅ User unbanned.", get_admin_inline_keyboard())
                elif cid == "8":
                    amt = fa_int(text)
                    conn = sqlite3.connect(DB_NAME)
                    for (uid,) in conn.cursor().execute("SELECT user_id FROM users").fetchall():
                        update_user_balance(uid, amt)
                    conn.close()
                    await send_menu(context.bot, update.effective_chat.id, "✅ Bulk credit applied.", get_admin_inline_keyboard())
                elif cid == "11":
                    conn = sqlite3.connect(DB_NAME)
                    conn.cursor().execute("INSERT OR IGNORE INTO admins (user_id) VALUES (?)", (fa_int(text),))
                    conn.commit()
                    conn.close()
                    await send_menu(context.bot, update.effective_chat.id, "✅ Admin added.", get_admin_inline_keyboard())
                elif cid == "12":
                    conn = sqlite3.connect(DB_NAME)
                    conn.cursor().execute("DELETE FROM admins WHERE user_id = ?", (fa_int(text),))
                    conn.commit()
                    conn.close()
                    await send_menu(context.bot, update.effective_chat.id, "✅ Admin removed.", get_admin_inline_keyboard())
            except Exception:
                await send_menu(context.bot, update.effective_chat.id, "The entered format is invalid.", get_admin_inline_keyboard())
            return

    await update.message.reply_text(
        "I didn't understand!",
        reply_markup=get_main_inline_keyboard(user_id),
        reply_to_message_id=update.message.message_id,
    )


# ==============================================================================
# Receipt handler (photo / file)
# ==============================================================================
async def handle_receipt_media(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    state = user_states.get(user_id)
    if not isinstance(state, dict):
        return

    action = state.get("action")
    photo_id = update.message.photo[-1].file_id if update.message.photo else None
    doc_id = update.message.document.file_id if update.message.document else None
    if not photo_id and not doc_id:
        return

    uname = f"@{update.effective_user.username}" if update.effective_user.username else "no_username"
    user_states[user_id] = None

    if action == "waiting_charge_receipt":
        amt = int(state["amount"])
        cap = f"🧾 <b>Wallet top-up receipt</b>\nUser ID: <code>{user_id}</code> ({uname})\nAmount: {amt:,} Toman"
        kb = get_receipt_keyboard(user_id, "charge", str(amt))
    elif action == "waiting_buy_receipt":
        vol_gb = float(state["volume_gb"])
        req_user = state["req_username"]
        price = int(state["price"])
        cap = (
            f"🛍 <b>Account purchase receipt</b>\n"
            f"User ID: <code>{user_id}</code> ({uname})\n"
            f"Name: <code>{req_user}</code>\n"
            f"Volume: {vol_gb:g} GB\n"
            f"Amount: {price:,} Toman"
        )
        kb = get_receipt_keyboard(user_id, "buy", f"{vol_gb}|{req_user}|{price}")
    elif action == "waiting_renew_receipt":
        srv_id = state["srv_id"]
        p_user = state["panel_username"]
        vol_gb = float(state["volume_gb"])
        price = int(state["price"])
        cap = (
            f"🔄 <b>Service renewal receipt</b>\n"
            f"User ID: <code>{user_id}</code> ({uname})\n"
            f"Panel user: <code>{p_user}</code>\n"
            f"Volume: {vol_gb:g} GB\n"
            f"Amount: {price:,} Toman"
        )
        kb = get_receipt_keyboard(user_id, "renew", f"{srv_id}|{p_user}|{vol_gb}")
    else:
        return

    for aid in OWNER_IDS:
        try:
            if photo_id:
                sent = await context.bot.send_photo(aid, photo_id, caption=cap, parse_mode="HTML", reply_markup=kb)
            else:
                sent = await context.bot.send_document(aid, doc_id, caption=cap, parse_mode="HTML", reply_markup=kb)
            receipt_threads[sent.message_id] = user_id
        except Exception:
            pass

    await update.message.reply_text(
        "✅ Your receipt was sent. The result will be applied after admin review.",
        reply_markup=get_main_inline_keyboard(user_id),
    )


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    print(f"[BOT ERROR] {context.error}")


async def pgtest(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/pgtest command (admin only): shows whether the bot can see the panel groups and which one it selects."""
    if not update.effective_user or not is_admin(update.effective_user.id):
        return
    def _run():
        api = PasarGuardAPI()
        if not api._ensure_auth():
            return "❌ Login to the panel failed"
        groups = api._fetch_groups()
        chosen = api._get_group_ids()
        lines = [f"{g.get('id')} → {g.get('name')}" for g in groups] or ["(no groups returned from the API)"]
        # Groups of existing users (to find the vip-users id when the admin cannot list groups)
        ulines = []
        try:
            r = api.session.get(f"{PANEL_BASE_URL}/api/users", headers=api.headers,
                                params={"limit": 30}, timeout=20)
            if r.status_code == 200:
                d = r.json()
                for u in (d.get("users") if isinstance(d, dict) else d) or []:
                    ulines.append(f"{u.get('username')}: ids={u.get('group_ids')} names={u.get('group_names')}")
            else:
                ulines.append(f"/api/users={r.status_code}")
        except Exception as e:
            ulines.append(f"Error: {e}")
        return ("Panel groups:\n" + "\n".join(lines)
                + f"\n\nSelected for new users: {chosen}"
                + "\n\nGroups of existing users:\n" + "\n".join(ulines[:30]))
    msg = await asyncio.to_thread(_run)
    await update.message.reply_text(msg)


def build_app():
    async def _post_init(application):
        try:
            me = await application.bot.get_me()
            print(f"✅ Bot connected to Telegram: @{me.username} | DB={DB_NAME} | Panel={PANEL_BASE_URL}")
        except Exception as e:
            print(f"❌ Telegram connection failed (check the token): {e}")
            raise

    app = Application.builder().token(TOKEN).post_init(_post_init).build()
    app.add_error_handler(error_handler)
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("pgtest", pgtest))
    app.add_handler(CallbackQueryHandler(handle_callbacks))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text_messages))
    app.add_handler(MessageHandler(filters.PHOTO | filters.Document.ALL, handle_receipt_media))
    return app


def main():
    logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    sys.stdout.reconfigure(line_buffering=True)
    # Self-healing loop: if the bot stops for any reason it restarts after a few seconds
    while True:
        try:
            asyncio.set_event_loop(asyncio.new_event_loop())
            app = build_app()
            print("Bot is running...")
            app.run_polling(drop_pending_updates=True, close_loop=False)
            print("[MAIN] polling stopped; restarting in 10 seconds...")
        except (KeyboardInterrupt, SystemExit):
            raise
        except Exception:
            print("[MAIN] error while running the bot; restarting in 10 seconds:")
            traceback.print_exc()
        time.sleep(10)


if __name__ == "__main__":
    main()
