"""
Shifa AI — WhatsApp-native multi-agent emergency triage & dispatch (prototype)
==============================================================================

Agents
  1. Patient Triage Agent   — understands Urdu / Roman Urdu / English (text or voice
                              note), assigns CRITICAL / HIGH / ROUTINE, gives first aid.
  2. Logistics Agent        — finds the nearest ER + nearest transport (SIMULATED fleet).
  3. ER Pre-Alert Agent     — pushes a live alert to the hospital dashboard.

Agent design (Goal → Context → Tools & permissions → Output → Human approval → Checks)
  * Human approval #1 : patient / bystander must reply HAAN before any dispatch.
  * Human approval #2 : ER staff must ACCEPT (or DIVERT) the alert on the dashboard.
  * Checks            : emergency number first, red-flag keyword floor, low-confidence
                        escalation, no medicine names / doses, disclaimer on every reply.
  * Permissions       : transport dispatch is simulated (no real bookings or payments).

Run locally:  uvicorn app:app --reload   →  http://localhost:8000
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import math
import os
import re
import sqlite3
import threading
import time
import uuid
from contextlib import asynccontextmanager
from html import escape
from xml.sax.saxutils import escape as xml_escape

import requests
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from dotenv import load_dotenv
from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Route

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("shifa")

# ─────────────────────────────── Config ────────────────────────────────
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash").strip()
# If a model is retired or unavailable, the next one is tried automatically.
GEMINI_FALLBACKS = [m for m in dict.fromkeys(
    [GEMINI_MODEL, "gemini-3.5-flash", "gemini-flash-latest", "gemini-3.8-flash", "gemini-2.5-flash"]) if m]
GEMINI_STATE = {"active": GEMINI_MODEL, "last_error": "", "last_ok": 0.0}
DEFAULT_REGION = os.getenv("DEFAULT_REGION", "").strip().upper()  # "AE", "PK" or "" (auto)
DB_PATH = os.getenv("DB_PATH", "shifa.db")
TWILIO_SID = os.getenv("TWILIO_ACCOUNT_SID", "").strip()
TWILIO_TOKEN = os.getenv("TWILIO_AUTH_TOKEN", "").strip()
TWILIO_FROM = os.getenv("TWILIO_WHATSAPP_FROM", "whatsapp:+14155238886").strip()
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "").strip().rstrip("/")
DASHBOARD_PIN = os.getenv("DASHBOARD_PIN", "").strip()
# Meta WhatsApp Cloud API (alternative to Twilio — verification code arrives on WhatsApp, works in Pakistan)
META_TOKEN = os.getenv("META_WA_TOKEN", "").strip()
META_PHONE_ID = os.getenv("META_PHONE_NUMBER_ID", "").strip()
META_VERIFY_TOKEN = os.getenv("META_VERIFY_TOKEN", "shifa-verify").strip()
META_APP_SECRET = os.getenv("META_APP_SECRET", "").strip()
META_GRAPH = "https://graph.facebook.com/" + os.getenv("META_GRAPH_VERSION", "v25.0").strip()

RISK_ORDER = {"ROUTINE": 0, "HIGH": 1, "CRITICAL": 2}
RISK_NAMES = {v: k for k, v in RISK_ORDER.items()}

# ───────────────────────── Encryption (AES-256-GCM) ─────────────────────
def _load_key() -> bytes:
    raw = os.getenv("SHIFA_ENC_KEY", "").strip()
    if not raw:
        log.warning("SHIFA_ENC_KEY not set — using a temporary key (data unreadable after restart).")
        return AESGCM.generate_key(bit_length=256)
    try:
        k = base64.b64decode(raw, validate=True)
        if len(k) == 32:
            return k
    except Exception:
        pass
    return hashlib.sha256(raw.encode()).digest()  # any passphrase → 256-bit key


_KEY = _load_key()
_AES = AESGCM(_KEY)


def enc(obj) -> str:
    nonce = os.urandom(12)
    data = json.dumps(obj, ensure_ascii=False).encode()
    return base64.b64encode(nonce + _AES.encrypt(nonce, data, None)).decode()


def dec(token: str):
    raw = base64.b64decode(token)
    return json.loads(_AES.decrypt(raw[:12], raw[12:], None))


def user_id(channel: str, handle: str) -> str:
    """Pseudonymous ID — phone numbers are never stored in plain text."""
    return hmac.new(_KEY, f"{channel}:{handle}".encode(), hashlib.sha256).hexdigest()[:24]


# ─────────────────────────────── Database ───────────────────────────────
_db_lock = threading.Lock()
_db = sqlite3.connect(DB_PATH, check_same_thread=False)
_db.executescript(
    """
    CREATE TABLE IF NOT EXISTS sessions (uid TEXT PRIMARY KEY, data TEXT, updated REAL);
    CREATE TABLE IF NOT EXISTS alerts   (id TEXT PRIMARY KEY, created REAL, status TEXT, data TEXT);
    CREATE TABLE IF NOT EXISTS outbox   (id INTEGER PRIMARY KEY AUTOINCREMENT, uid TEXT, data TEXT, created REAL);
    CREATE TABLE IF NOT EXISTS audit    (id INTEGER PRIMARY KEY AUTOINCREMENT, uid TEXT, event TEXT, data TEXT, created REAL);
    """
)
_db.commit()


def db_exec(sql, args=()):
    with _db_lock:
        cur = _db.execute(sql, args)
        _db.commit()
        return cur.fetchall()


def get_session(uid: str) -> dict:
    rows = db_exec("SELECT data FROM sessions WHERE uid=?", (uid,))
    if rows:
        try:
            return dec(rows[0][0])
        except Exception:
            pass
    return {"state": "idle", "lang": "roman", "history": []}


def save_session(uid: str, s: dict):
    s["history"] = s.get("history", [])[-6:]
    db_exec("INSERT OR REPLACE INTO sessions VALUES (?,?,?)", (uid, enc(s), time.time()))


def audit(uid: str, event: str, data=None):
    db_exec("INSERT INTO audit (uid,event,data,created) VALUES (?,?,?,?)", (uid, event, enc(data or {}), time.time()))


def get_alert(aid: str):
    rows = db_exec("SELECT data, status FROM alerts WHERE id=?", (aid,))
    if not rows:
        return None
    a = dec(rows[0][0])
    a["status"] = rows[0][1]
    return a


def save_alert(a: dict):
    db_exec("INSERT OR REPLACE INTO alerts VALUES (?,?,?,?)", (a["id"], a["created"], a["status"], enc(a)))


def list_alerts(limit=30):
    rows = db_exec("SELECT data, status FROM alerts ORDER BY created DESC LIMIT ?", (limit,))
    out = []
    for d, st in rows:
        try:
            a = dec(d)
            a["status"] = st
            out.append(public_alert(a))
        except Exception:
            continue
    return out


def public_alert(a: dict) -> dict:
    """What the ER dashboard sees — no phone number."""
    return {k: v for k, v in a.items() if k not in ("patient_uid", "channel", "phone")}


# ───────────────────── Reference data (demo, approximate) ─────────────────
# Emergency numbers (verified: u.ae for UAE; Rescue 1122 / Edhi / Chhipa / SIEHS for Pakistan).
REGIONS = {
    "AE": {"name": "UAE", "flag": "🇦🇪", "primary": "998", "label": "Ambulance 998",
           "others": "Police 999 · Civil Defence 997", "bbox": (22.5, 26.5, 51.0, 56.6)},
    "PK": {"name": "Pakistan", "flag": "🇵🇰", "primary": "1122", "label": "Rescue 1122",
           "others": "Edhi 115 · Chhipa 1020 · Aman/SIEHS 1021 (Karachi)", "bbox": (23.5, 37.2, 60.8, 77.9)},
}
UNKNOWN_NUMBER = "998 (UAE) / 1122 (Pakistan)"

# Hospitals with 24/7 emergency departments. Coordinates are approximate (demo data).
HOSPITALS = [
    # UAE
    {"name": "Rashid Hospital (Trauma Centre)", "city": "Dubai", "region": "AE", "lat": 25.2365, "lon": 55.3164},
    {"name": "Dubai Hospital", "city": "Dubai", "region": "AE", "lat": 25.2836, "lon": 55.3212},
    {"name": "Mediclinic City Hospital", "city": "Dubai", "region": "AE", "lat": 25.2302, "lon": 55.3230},
    {"name": "Aster Hospital Mankhool", "city": "Dubai", "region": "AE", "lat": 25.2470, "lon": 55.2920},
    {"name": "Saudi German Hospital", "city": "Dubai", "region": "AE", "lat": 25.0985, "lon": 55.1830},
    {"name": "Al Zahra Hospital", "city": "Dubai", "region": "AE", "lat": 25.1137, "lon": 55.1960},
    {"name": "Al Qassimi Hospital", "city": "Sharjah", "region": "AE", "lat": 25.3497, "lon": 55.4106},
    {"name": "Sheikh Khalifa Medical City", "city": "Abu Dhabi", "region": "AE", "lat": 24.4740, "lon": 54.3740},
    # Pakistan — Karachi
    {"name": "Jinnah Postgraduate Medical Centre (JPMC)", "city": "Karachi", "region": "PK", "lat": 24.8516, "lon": 67.0440},
    {"name": "Civil Hospital Karachi", "city": "Karachi", "region": "PK", "lat": 24.8597, "lon": 67.0105},
    {"name": "Aga Khan University Hospital", "city": "Karachi", "region": "PK", "lat": 24.8927, "lon": 67.0746},
    {"name": "Liaquat National Hospital", "city": "Karachi", "region": "PK", "lat": 24.8930, "lon": 67.0700},
    {"name": "Indus Hospital Korangi", "city": "Karachi", "region": "PK", "lat": 24.8270, "lon": 67.1310},
    {"name": "Abbasi Shaheed Hospital", "city": "Karachi", "region": "PK", "lat": 24.9235, "lon": 67.0330},
    # Lahore
    {"name": "Mayo Hospital", "city": "Lahore", "region": "PK", "lat": 31.5755, "lon": 74.3125},
    {"name": "Services Hospital", "city": "Lahore", "region": "PK", "lat": 31.5410, "lon": 74.3380},
    {"name": "Jinnah Hospital Lahore", "city": "Lahore", "region": "PK", "lat": 31.4840, "lon": 74.2990},
    {"name": "Lahore General Hospital", "city": "Lahore", "region": "PK", "lat": 31.4630, "lon": 74.3370},
    # Islamabad / Rawalpindi
    {"name": "PIMS Hospital", "city": "Islamabad", "region": "PK", "lat": 33.7030, "lon": 73.0510},
    {"name": "Federal Government Polyclinic", "city": "Islamabad", "region": "PK", "lat": 33.7180, "lon": 73.0870},
    {"name": "Holy Family Hospital", "city": "Rawalpindi", "region": "PK", "lat": 33.6440, "lon": 73.0760},
    {"name": "Benazir Bhutto Hospital", "city": "Rawalpindi", "region": "PK", "lat": 33.6270, "lon": 73.0710},
    # Peshawar, Quetta, Faisalabad, Multan, Hyderabad
    {"name": "Lady Reading Hospital", "city": "Peshawar", "region": "PK", "lat": 34.0080, "lon": 71.5780},
    {"name": "Hayatabad Medical Complex", "city": "Peshawar", "region": "PK", "lat": 33.9920, "lon": 71.4350},
    {"name": "Civil Hospital Quetta", "city": "Quetta", "region": "PK", "lat": 30.1960, "lon": 67.0090},
    {"name": "Allied Hospital", "city": "Faisalabad", "region": "PK", "lat": 31.4420, "lon": 73.0790},
    {"name": "Nishtar Hospital", "city": "Multan", "region": "PK", "lat": 30.2040, "lon": 71.4550},
    {"name": "Liaquat University Hospital", "city": "Hyderabad", "region": "PK", "lat": 25.3870, "lon": 68.3700},
]

AREAS = {
    # UAE
    "al quoz": (25.1400, 55.2300), "quoz": (25.1400, 55.2300), "deira": (25.2700, 55.3100),
    "bur dubai": (25.2550, 55.2950), "karama": (25.2440, 55.3030), "satwa": (25.2240, 55.2750),
    "jebel ali": (25.0100, 55.1150), "sonapur": (25.2650, 55.4300), "muhaisnah": (25.2650, 55.4300),
    "al barsha": (25.1100, 55.2000), "barsha": (25.1100, 55.2000), "marina": (25.0800, 55.1400),
    "jlt": (25.0700, 55.1450), "international city": (25.1650, 55.4100), "qusais": (25.2800, 55.3800),
    "jvc": (25.0600, 55.2100), "downtown": (25.1970, 55.2740), "dubai": (25.2048, 55.2708),
    "sharjah": (25.3463, 55.4209), "ajman": (25.4052, 55.5136), "abu dhabi": (24.4539, 54.3773),
    # Pakistan
    "karachi": (24.8607, 67.0011), "clifton": (24.8138, 67.0300), "gulshan e iqbal": (24.9180, 67.0971),
    "gulshan": (24.9180, 67.0971), "gulistan e johar": (24.9200, 67.1300), "korangi": (24.8300, 67.1300),
    "north nazimabad": (24.9400, 67.0400), "nazimabad": (24.9100, 67.0300), "orangi": (24.9500, 66.9900),
    "malir": (24.8900, 67.2000), "lyari": (24.8600, 66.9900), "lahore": (31.5204, 74.3587),
    "gulberg": (31.5100, 74.3450), "johar town": (31.4690, 74.2720), "model town": (31.4840, 74.3240),
    "islamabad": (33.6844, 73.0479), "rawalpindi": (33.5651, 73.0169), "pindi": (33.5651, 73.0169),
    "peshawar": (34.0151, 71.5249), "hayatabad": (33.9850, 71.4300), "quetta": (30.1798, 66.9750),
    "faisalabad": (31.4504, 73.1350), "multan": (30.1575, 71.5249), "hyderabad": (25.3960, 68.3578),
}
_CITIES = {"dubai", "sharjah", "ajman", "abu dhabi", "karachi", "lahore", "islamabad", "rawalpindi", "pindi",
           "peshawar", "quetta", "faisalabad", "multan", "hyderabad"}
# Specific areas first ("Gulshan Karachi" → Gulshan), longer names first ("north nazimabad" before "nazimabad")
_AREA_ORDER = sorted(AREAS, key=lambda n: (n in _CITIES, -len(n)))
DEMO_LOCATION = {"lat": 25.1400, "lon": 55.2300, "label": "Al Quoz (demo location)"}


def _build_fleet():
    """SIMULATED partner fleet: one ambulance + one ride near every hospital."""
    fleet = []
    for i, h in enumerate(HOSPITALS, 1):
        amb = "Ambulance (DCAS partner)" if h["region"] == "AE" else "Ambulance (Rescue/Edhi partner)"
        ride = "Ride (Careem/Uber partner)" if h["region"] == "AE" else "Ride (InDrive partner)"
        fleet.append({"id": f"AMB-{h['region']}{i:02d}", "type": amb, "kind": "ambulance", "region": h["region"],
                      "lat": h["lat"] + 0.012, "lon": h["lon"] + 0.010})
        fleet.append({"id": f"RIDE-{h['region']}{i:02d}", "type": ride, "kind": "ride", "region": h["region"],
                      "lat": h["lat"] - 0.015, "lon": h["lon"] + 0.012})
    return fleet


FLEET = _build_fleet()


def region_of(lat=None, lon=None, phone: str | None = None) -> str | None:
    if lat is not None and lon is not None:
        for code, r in REGIONS.items():
            a, b, c, d = r["bbox"]
            if a <= lat <= b and c <= lon <= d:
                return code
    p = (phone or "").replace("whatsapp:", "").replace(" ", "")
    if p.startswith("+92"):
        return "PK"
    if p.startswith("+971"):
        return "AE"
    return DEFAULT_REGION if DEFAULT_REGION in REGIONS else None


def number_for(region: str | None) -> str:
    return REGIONS[region]["primary"] if region in REGIONS else UNKNOWN_NUMBER


def km(a_lat, a_lon, b_lat, b_lon) -> float:
    r = 6371.0
    p1, p2 = math.radians(a_lat), math.radians(b_lat)
    dp, dl = math.radians(b_lat - a_lat), math.radians(b_lon - a_lon)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(h))


def eta_minutes(dist_km: float) -> int:
    return max(3, round(dist_km / 35 * 60 + 2))  # ~35 km/h city average + 2 min dispatch


# ─────────────────────────── Language & text ────────────────────────────
ROMAN_HINTS = set(
    "mujhe mera meri mere hai hain ho raha rahi rahe dard saans nahi nahin bhai kya mein sar pait pet "
    "bukhar khoon behosh seene seena jal gaya gayi kar ki ka ke aur bahut bohat ammi abbu beta beti "
    "chot gir gira giri ulti chakkar hosh zor bacha bachi wala wali madad jaldi haan han nahi bhej bhejo "
    "karo karein raha hum hun ammi abba bhai behan ji".split()
)


def detect_lang(text: str) -> str:
    if re.search(r"[؀-ۿ]", text or ""):
        return "ur"
    words = re.findall(r"[a-z']+", (text or "").lower())
    if not words:
        return "roman"
    return "roman" if any(w in ROMAN_HINTS for w in words) else "en"


T = {  # system messages in 3 languages
    "critical": {
        "en": "🚨 *EMERGENCY* — Call *{num}* right now. Shifa AI helps alongside the ambulance service, it does not replace it.",
        "roman": "🚨 *EMERGENCY* — Foran *{num}* call karein. Shifa AI ambulance service ke saath madad karta hai, uski jagah nahi leta.",
        "ur": "🚨 *ایمرجنسی* — فوراً *{num}* پر کال کریں۔ شفا AI ایمبولینس سروس کے ساتھ مدد کرتا ہے، اس کی جگہ نہیں لیتا۔",
    },
    "high": {
        "en": "⚠️ *High risk* — this needs medical attention soon. If it gets worse, call *{num}*.",
        "roman": "⚠️ *High risk* — is par jaldi doctor ki zaroorat hai. Halat bigre to *{num}* call karein.",
        "ur": "⚠️ *زیادہ خطرہ* — جلد ڈاکٹر کی ضرورت ہے۔ حالت بگڑے تو *{num}* پر کال کریں۔",
    },
    "routine": {
        "en": "🟢 *Routine* — no emergency signs detected.",
        "roman": "🟢 *Routine* — emergency ki alamat nazar nahi aayi.",
        "ur": "🟢 *معمول* — ایمرجنسی کی علامت نظر نہیں آئی۔",
    },
    "first_aid": {"en": "*First aid:*", "roman": "*First aid:*", "ur": "*ابتدائی طبی امداد:*"},
    "ask_dispatch": {
        "en": "🚑 Shall I send the nearest transport and alert the hospital ER? Reply *YES* or *NO*.",
        "roman": "🚑 Kya main kareebi gaari bhejoon aur hospital ER ko alert karoon? *HAAN* ya *NAHI* likhein.",
        "ur": "🚑 کیا میں قریبی گاڑی بھیجوں اور ہسپتال کو اطلاع دوں؟ *ہاں* یا *نہیں* لکھیں۔",
    },
    "routine_next": {
        "en": "Please visit a nearby clinic/GP. If it gets worse, message again or call *{num}*. Need a ride to a clinic? Reply *RIDE*.",
        "roman": "Kareebi clinic/GP se rabta karein. Halat bigre to dobara likhein ya *{num}* call karein. Clinic jaane ke liye gaari chahiye to *GAARI* likhein.",
        "ur": "قریبی کلینک سے رابطہ کریں۔ حالت بگڑے تو دوبارہ لکھیں یا *{num}* پر کال کریں۔ گاڑی چاہیے تو *گاڑی* لکھیں۔",
    },
    "ask_location": {
        "en": "📍 Please share your location (📎 → Location), or type your area name (e.g. Gulshan Karachi, Lahore, Al Quoz Dubai).",
        "roman": "📍 Apni location share karein (📎 → Location), ya area ka naam likhein (jaise Gulshan Karachi, Lahore, Al Quoz Dubai).",
        "ur": "📍 اپنی لوکیشن شیئر کریں (📎 ← Location)، یا علاقے کا نام لکھیں (جیسے Gulshan Karachi، Lahore، Al Quoz Dubai)۔",
    },
    "dispatched": {
        "en": "✅ *{vehicle}* ({vtype}) is on the way — ETA ~*{eta} min*.\n🏥 *{hospital}* ER has been alerted; staff will confirm.\nKeep your phone close. If it gets worse, call *{num}*.",
        "roman": "✅ *{vehicle}* ({vtype}) rawana ho gayi — ETA ~*{eta} min*.\n🏥 *{hospital}* ER ko alert bhej diya, staff confirm karega.\nPhone paas rakhein. Halat bigre to *{num}* call karein.",
        "ur": "✅ *{vehicle}* ({vtype}) روانہ ہو گئی — تقریباً *{eta} منٹ*۔\n🏥 *{hospital}* کو اطلاع دے دی گئی، عملہ تصدیق کرے گا۔\nفون پاس رکھیں۔ حالت بگڑے تو *{num}* پر کال کریں۔",
    },
    "declined": {
        "en": "Okay, nothing has been sent. Message me anytime, or call *{num}* in an emergency.",
        "roman": "Theek hai, koi gaari nahi bheji gayi. Jab chahein dobara likhein, emergency mein *{num}* call karein.",
        "ur": "ٹھیک ہے، کوئی گاڑی نہیں بھیجی گئی۔ ایمرجنسی میں *{num}* پر کال کریں۔",
    },
    "er_accepted": {
        "en": "🏥 *{hospital}* ER has confirmed — the team is ready for you.",
        "roman": "🏥 *{hospital}* ER ne confirm kar diya — team aapke intezar mein hai.",
        "ur": "🏥 *{hospital}* نے تصدیق کر دی — ٹیم آپ کے انتظار میں ہے۔",
    },
    "er_diverted": {
        "en": "🔄 {old} ER is full. You are being redirected to *{hospital}* (ETA ~{eta} min). The driver has been informed.",
        "roman": "🔄 {old} ER mein jagah nahi. Ab aapko *{hospital}* le jaya jayega (ETA ~{eta} min). Driver ko bata diya gaya.",
        "ur": "🔄 {old} میں جگہ نہیں۔ اب آپ کو *{hospital}* لے جایا جائے گا (تقریباً {eta} منٹ)۔",
    },
    "update_sent": {
        "en": "📝 Update shared with the ER team. Help is on the way.",
        "roman": "📝 Aapka update ER team ko bhej diya. Madad raste mein hai.",
        "ur": "📝 آپ کی معلومات ہسپتال کو بھیج دی گئیں۔ مدد راستے میں ہے۔",
    },
    "welcome": {
        "en": "👋 *Shifa AI* — emergency help on WhatsApp (UAE 🇦🇪 & Pakistan 🇵🇰).\nDescribe the problem (text or voice note), e.g. \"my father has chest pain\".\nType *HOSPITAL* to see the nearest emergency hospitals.\nIn a life-threatening emergency, call *{num}* first.",
        "roman": "👋 *Shifa AI* — WhatsApp par emergency madad (UAE 🇦🇪 aur Pakistan 🇵🇰).\nMasla likhein ya voice note bhejein, jaise \"abbu ke seene mein dard hai\".\nKareebi hospital dekhne ke liye *HOSPITAL* likhein.\nJaan ka khatra ho to pehle *{num}* call karein.",
        "ur": "👋 *شفا AI* — واٹس ایپ پر ایمرجنسی مدد (UAE 🇦🇪 اور پاکستان 🇵🇰)۔\nمسئلہ لکھیں یا وائس نوٹ بھیجیں۔ قریبی ہسپتال دیکھنے کے لیے *HOSPITAL* لکھیں۔\nجان کا خطرہ ہو تو پہلے *{num}* پر کال کریں۔",
    },
    "others": {
        "en": "📞 Other helplines: {others}",
        "roman": "📞 Doosre numbers: {others}",
        "ur": "📞 دیگر نمبر: {others}",
    },
    "nearby": {
        "en": "🏥 *Nearest emergency hospitals* ({flag} {country}):",
        "roman": "🏥 *Kareebi emergency hospitals* ({flag} {country}):",
        "ur": "🏥 *قریبی ایمرجنسی ہسپتال* ({flag} {country}):",
    },
    "location_ok": {
        "en": "📍 Location received — {flag} *{country}*. Ambulance: *{num}*.",
        "roman": "📍 Location mil gayi — {flag} *{country}*. Ambulance: *{num}*.",
        "ur": "📍 لوکیشن مل گئی — {flag} *{country}*۔ ایمبولینس: *{num}*۔",
    },
    "no_region": {
        "en": "Shifa AI currently covers the UAE and Pakistan. In an emergency, call your local emergency number.",
        "roman": "Shifa AI abhi UAE aur Pakistan mein kaam karta hai. Emergency mein apne mulk ka emergency number call karein.",
        "ur": "شفا AI ابھی UAE اور پاکستان میں کام کرتا ہے۔ ایمرجنسی میں اپنے ملک کا نمبر ملائیں۔",
    },
    "voice_failed": {
        "en": "🎤 Sorry, I couldn't understand the voice note. Please send it again or type it. Emergency: *{num}*.",
        "roman": "🎤 Voice note samajh nahi aaya. Dobara bhejein ya likh dein. Emergency: *{num}*.",
        "ur": "🎤 وائس نوٹ سمجھ نہیں آیا۔ دوبارہ بھیجیں یا لکھ دیں۔ ایمرجنسی: *{num}*۔",
    },
    "voice_heard": {
        "en": "🎤 You said: _\"{text}\"_",
        "roman": "🎤 Aapne kaha: _\"{text}\"_",
        "ur": "🎤 آپ نے کہا: _\"{text}\"_",
    },
    "voice_unavailable": {
        "en": "🎤 Voice notes aren't enabled on this demo. Please type the symptoms. Emergency: *{num}*.",
        "roman": "🎤 Is demo mein voice note abhi on nahi. Alamat likh kar bhejein. Emergency: *{num}*.",
        "ur": "🎤 اس ڈیمو میں وائس نوٹ بند ہے۔ علامات لکھ کر بھیجیں۔ ایمرجنسی: *{num}*۔",
    },
    "disclaimer": {
        "en": "ℹ️ _Shifa AI is not a doctor; this is first-aid guidance only._",
        "roman": "ℹ️ _Shifa AI doctor nahi hai; yeh sirf first-aid rehnumai hai._",
        "ur": "ℹ️ _شفا AI ڈاکٹر نہیں ہے؛ یہ صرف ابتدائی رہنمائی ہے۔_",
    },
}


def t(key: str, lang: str, region: str | None = None, **kw) -> str:
    msg = T[key].get(lang) or T[key]["roman"]
    return msg.format(num=number_for(region), **kw)


# ─────────────────────── Checks: red-flag safety floor ────────────────────
# (category, minimum risk, patterns). Matching forces risk to AT LEAST this level,
# whatever the LLM says.
G = r"(gaya|gayi|gaye|gya|gyi|gye|gai|gaye)"  # Roman Urdu spelling variants
RED_FLAGS = [
    ("chest_pain", "CRITICAL", r"chest|heart attack|\bs[ei]{1,2}n[ae]{1,2}y?\b|\bs[ei]{1,2}ny?\b|\bdil\b|سین|دل"),
    ("breathing", "CRITICAL", r"breath|choking|\bsa+n+s+\b|dam gh?ut|gh?ut raha|سانس|دم گھٹ"),
    ("unconscious", "CRITICAL", r"unconscious|fainted|faint|not responding|unresponsive|\bb[ae]h?y?\s?hosh|hosh (nahi|nhi|nai|mein nahi)|بے ?ہوش"),
    ("stroke", "CRITICAL", r"stroke|face droop|slurred|fa+l[ie]j|la[qk]wa|zuba+n (larkhar|ruk|band)|فالج|لقوہ"),
    ("seizure", "CRITICAL", r"seizure|convulsion|\bfits?\b|daura|jhatk|mirgi|مرگی|دورہ"),
    ("poisoning", "CRITICAL", r"poison|overdose|zeh[ea]r|zah[ea]r|زہر"),
    ("severe_bleeding", "CRITICAL", r"(heavy|bohat|bahut|bht|zyada|ziada|bahot) (bleeding|khoon|khun)|(khoon|khun) (ruk|band) (nahi|nhi|nai)|won'?t stop bleeding"),
    ("bleeding", "HIGH", r"bleeding|\bkh[ou]{1,2}n\b|خون"),
    ("burn", "HIGH", r"\bburn|jal " + G + r"|jhulas|جل گ"),
    ("accident", "HIGH", r"accident|hadsa|hadisa|fell from|gir " + G + r"|fracture|ha+d+i (toot|tut)|حادثہ"),
    ("pregnancy", "HIGH", r"pregnan|labou?r pain|hamila|dard[- ]e[- ]zeh|water broke|حاملہ"),
]


def red_flag_scan(text: str):
    low = (text or "").lower()
    best = None
    for cat, risk, pat in RED_FLAGS:
        if re.search(pat, low):
            if best is None or RISK_ORDER[risk] > RISK_ORDER[best[1]]:
                best = (cat, risk)
    return best


# Fallback first aid (standard lay first aid; no medicines or doses).
FIRST_AID = {
    "chest_pain": {
        "en": ["Sit the person down and keep them calm and still.", "Loosen tight clothing.", "No food or heavy exertion.", "If they stop breathing, start CPR if you know how."],
        "roman": ["Mareez ko bitha dein, pursukoon aur bina hile rakhein.", "Tang kapre dheele kar dein.", "Kuch khilayein nahi, chalne na dein.", "Saans ruk jaye to CPR karein (agar aata ho)."],
    },
    "breathing": {
        "en": ["Help them sit upright, leaning slightly forward.", "Open windows / get fresh air; loosen clothing.", "If they use their own prescribed inhaler, help them use it.", "If choking: 5 back blows, then 5 abdominal thrusts."],
        "roman": ["Seedha bitha dein, thora aage jhuk kar.", "Taza hawa aane dein, kapre dheele karein.", "Agar unka apna doctor ka diya inhaler hai to use karne mein madad karein.", "Gale mein kuch phansa ho: kamar par 5 thapki, phir pet par 5 jhatke."],
    },
    "unconscious": {
        "en": ["Check if they are breathing.", "If breathing: turn them on their side (recovery position).", "If NOT breathing: start CPR — push hard and fast on the centre of the chest.", "Do not give anything by mouth."],
        "roman": ["Dekhein saans chal rahi hai ya nahi.", "Saans chal rahi ho to karwat dila dein (recovery position).", "Saans NA chal rahi ho to CPR shuru karein — seene ke beech zor se aur tez dabayein.", "Munh mein kuch na dalein."],
    },
    "stroke": {
        "en": ["Note the exact time symptoms started.", "Keep them lying with head slightly raised.", "Give nothing to eat or drink.", "Stay with them and watch breathing."],
        "roman": ["Alamat shuru hone ka waqt note karein.", "Lita dein, sar thora ooncha rakhein.", "Kuch khane peene ko na dein.", "Saath rahein aur saans par nazar rakhein."],
    },
    "seizure": {
        "en": ["Move hard objects away; cushion the head.", "Do NOT hold them down or put anything in the mouth.", "After it stops, turn them on their side.", "Note how long it lasted."],
        "roman": ["Aas paas se sakht cheezein hata dein, sar ke neeche kuch naram rakhein.", "Pakar kar na rokein, munh mein kuch na dalein.", "Jhatke rukne ke baad karwat dila dein.", "Kitni der raha, note karein."],
    },
    "poisoning": {
        "en": ["Do NOT make them vomit.", "Keep the bottle/packet to show the doctors.", "If unconscious, place on their side.", "Do not give food or drink."],
        "roman": ["Ulti NA karwayein.", "Dawai/zehar ka packet ya bottle sambhal kar rakhein.", "Behosh ho to karwat dila dein.", "Kuch khane peene ko na dein."],
    },
    "severe_bleeding": {
        "en": ["Press firmly on the wound with a clean cloth.", "Keep pressing — don't lift to check.", "Raise the injured part if possible.", "Keep the person lying down and warm."],
        "roman": ["Saaf kapre se zakhm par zor se dabayein.", "Dabate rahein — baar baar utha kar na dekhein.", "Ho sake to zakhmi hissa ooncha rakhein.", "Mareez ko lita kar garam rakhein."],
    },
    "bleeding": {
        "en": ["Press on the wound with a clean cloth for 10 minutes.", "Raise the injured part if possible.", "Cover with a clean bandage."],
        "roman": ["Saaf kapre se 10 minute zakhm par dabayein.", "Ho sake to zakhmi hissa ooncha rakhein.", "Saaf patti se dhak dein."],
    },
    "burn": {
        "en": ["Cool the burn under cool running water for 20 minutes.", "Remove rings/watches near the burn.", "No ice, toothpaste or oil.", "Cover loosely with cling film or a clean cloth."],
        "roman": ["Jale hisse ko 20 minute thande behte paani mein rakhein.", "Anghoothi/ghari utaar dein.", "Barf, toothpaste ya tel na lagayein.", "Saaf kapre ya plastic wrap se halka dhak dein."],
    },
    "accident": {
        "en": ["Do not move them if a neck/back injury is possible.", "Press on any bleeding with a clean cloth.", "Keep them warm and talking.", "Move to safety only if there is danger (traffic, fire)."],
        "roman": ["Gardan/kamar ki chot ka shak ho to hilayein nahi.", "Khoon beh raha ho to saaf kapre se dabayein.", "Garam rakhein aur baat karte rahein.", "Sirf khatre (traffic, aag) ki surat mein jagah badlein."],
    },
    "pregnancy": {
        "en": ["Help her lie on her left side.", "Note the time between pains.", "Keep her hospital file/ID ready."],
        "roman": ["Baayin karwat lita dein.", "Dard ke darmiyan waqfa note karein.", "Hospital file/ID tayyar rakhein."],
    },
    "general": {
        "en": ["Rest and drink water.", "Note when symptoms started and any changes.", "Seek help if it gets worse."],
        "roman": ["Aaram karein aur paani piyen.", "Alamat kab shuru hui aur kya badla, note karein.", "Halat bigre to madad lein."],
    },
}

DOSE_PATTERN = re.compile(
    r"\b\d+(\.\d+)?\s?(mg|mcg|ml|g|iu|units?|tablets?|tabs?|pills?|goli|golian|capsules?)\b|\bdos(e|age)\b|paracetamol|panadol|aspirin|ibuprofen|brufen|disprin|antibiotic|ڈوز",
    re.I,
)


# ─────────────────────── Agent 1: Patient Triage Agent ───────────────────
TRIAGE_SYSTEM = f"""You are the Triage Agent of Shifa AI, an emergency-support assistant on WhatsApp for the UAE and Pakistan.
GOAL: decide how urgent the situation is and give safe, simple first-aid guidance.
RULES (must follow):
- You are NOT a doctor. Never give a diagnosis as fact. Never name medicines or give doses.
- risk_level: CRITICAL (life-threatening: chest pain, breathing trouble, unconsciousness, stroke signs,
  seizures, severe bleeding, poisoning), HIGH (needs a doctor within hours: burns, fractures, moderate
  bleeding, high fever in infants, pregnancy pain), ROUTINE (minor: cold, mild headache, small cuts).
- If unsure, choose the HIGHER risk level and lower confidence.
- Judge the WHOLE situation using the earlier messages too. A follow-up like "jaldi karo", "kya karun",
  "ab kya" or extra details never lowers the risk of what was already described.
- Do not put phone numbers in first_aid_steps (the app adds the correct emergency number itself).
- first_aid_steps: max 4 short, standard lay first-aid steps (like Red Crescent / Rescue 1122 guidance).
- Write first_aid_steps and follow_up_question in the user's language: "en" English, "roman" Roman Urdu,
  "ur" Urdu script. summary_for_er is always concise clinical English for hospital staff.
- is_medical=false if the message is not about health (greeting, jokes, etc.).
- If audio is attached, put what the person said in transcript.
"""

TRIAGE_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "is_medical": {"type": "BOOLEAN"},
        "risk_level": {"type": "STRING", "enum": ["CRITICAL", "HIGH", "ROUTINE"]},
        "category": {"type": "STRING"},
        "reply_language": {"type": "STRING", "enum": ["en", "roman", "ur"]},
        "summary_for_er": {"type": "STRING"},
        "first_aid_steps": {"type": "ARRAY", "items": {"type": "STRING"}},
        "follow_up_question": {"type": "STRING"},
        "confidence": {"type": "NUMBER"},
        "transcript": {"type": "STRING"},
    },
    "required": ["is_medical", "risk_level", "category", "reply_language", "summary_for_er", "first_aid_steps", "confidence"],
}


TRANSCRIBE_PROMPT = """Transcribe this WhatsApp voice note sent to an emergency helpline (UAE / Pakistan).
Output ONLY the transcript — no notes, no quotes.
- Urdu or Hindi speech: write it in Roman Urdu (Latin letters), e.g. "mere abbu ke seene mein dard hai".
- English speech: write it in English.
- Punjabi, Sindhi, Pashto or Arabic speech: translate it into Roman Urdu.
- Keep place names (e.g. Gulshan Karachi, Al Quoz) as spoken.
- If there is no clear speech, output exactly: [no speech]"""


def gemini_generate(body: dict, timeout: int = 30) -> str:
    """Call Gemini with automatic model fallback. Returns the response text or raises."""
    order = [GEMINI_STATE["active"]] + [m for m in GEMINI_FALLBACKS if m != GEMINI_STATE["active"]]
    last = None
    for model in order:
        try:
            r = requests.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                headers={"x-goog-api-key": GEMINI_API_KEY, "Content-Type": "application/json"},
                json=body, timeout=timeout,
            )
        except Exception as e:
            last = f"{model}: network error {e}"
            continue
        if r.status_code in (401, 403):  # bad / restricted API key: other models won't help
            last = f"{model}: HTTP {r.status_code} {r.text[:200]}"
            break
        if r.status_code >= 400:
            last = f"{model}: HTTP {r.status_code} {r.text[:200]}"
            continue
        try:
            parts = r.json()["candidates"][0]["content"]["parts"]
            txt = "".join(p.get("text", "") for p in parts if not p.get("thought"))
        except Exception as e:
            last = f"{model}: unexpected response {str(r.text)[:200]}"
            continue
        if GEMINI_STATE["active"] != model:
            log.warning("Gemini: switched to model %s", model)
        GEMINI_STATE.update(active=model, last_ok=time.time())
        return txt
    GEMINI_STATE["last_error"] = (last or "unknown")[:300]
    raise RuntimeError(GEMINI_STATE["last_error"])


def gemini_transcribe(audio: tuple) -> str | None:
    """Voice note → text (Gemini audio understanding). Returns None on failure."""
    if not GEMINI_API_KEY or not audio:
        return None
    body = {
        "contents": [{"role": "user", "parts": [
            {"text": TRANSCRIBE_PROMPT},
            {"inline_data": {"mime_type": audio[0], "data": base64.b64encode(audio[1]).decode()}},
        ]}],
        "generationConfig": {"temperature": 0},
    }
    try:
        txt = gemini_generate(body, timeout=40).strip().strip('"')
        if not txt or "[no speech]" in txt.lower():
            GEMINI_STATE["last_error"] = "transcription: no speech detected"
            return None
        return txt[:1000]
    except Exception as e:
        log.warning("Voice transcription failed: %s", e)
        return None


def gemini_triage(text: str, history: list, audio: tuple | None, region: str | None = None):
    if not GEMINI_API_KEY:
        return None
    parts = []
    if region in REGIONS:
        parts.append({"text": f"User is in {REGIONS[region]['name']}."})
    if history:
        parts.append({"text": "Earlier messages from this person:\n" + "\n".join(history[-4:])})
    if text:
        parts.append({"text": f"New message: {text}"})
    if audio:
        parts.append({"text": "Voice note attached (may be Urdu, Roman Urdu or English)."})
        parts.append({"inline_data": {"mime_type": audio[0], "data": base64.b64encode(audio[1]).decode()}})
    body = {
        "systemInstruction": {"parts": [{"text": TRIAGE_SYSTEM}]},
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": {"responseMimeType": "application/json", "responseSchema": TRIAGE_SCHEMA, "temperature": 0.2},
    }
    try:
        return json.loads(gemini_generate(body, timeout=25))
    except Exception as e:  # network, quota, bad JSON → rule-based fallback
        log.warning("Gemini triage failed, using fallback: %s", e)
        return None


def rule_triage(text: str, lang: str) -> dict:
    rf = red_flag_scan(text)
    medical_words = r"dard|pain|fever|bukhar|ulti|vomit|chakkar|dizzy|cough|khansi|zukam|cold|injur|chot|sick|bimar|beemar|takleef|hurt|ache|headache|sar dard|pet|stomach|rash|allerg|bleed|درد|بخار|بیمار"
    is_med = bool(rf) or bool(re.search(medical_words, (text or "").lower()))
    cat, risk = rf if rf else ("general", "ROUTINE")
    fl = "en" if lang == "en" else "roman"
    return {
        "is_medical": is_med,
        "risk_level": risk,
        "category": cat,
        "reply_language": lang,
        "summary_for_er": f"Patient reports: {text[:200]}",
        "first_aid_steps": FIRST_AID.get(cat, FIRST_AID["general"])[fl],
        "confidence": 0.7 if rf else 0.65,
        "engine": "rules",
    }


def run_checks(result: dict, text: str, lang: str) -> dict:
    """Guardrails applied to EVERY triage result (LLM or rules)."""
    flags = []
    out = dict(result)
    risk = out.get("risk_level") if out.get("risk_level") in RISK_ORDER else "HIGH"
    if risk != out.get("risk_level"):
        flags.append("invalid risk → HIGH")
    combined = f"{text} {out.get('transcript', '')}"
    rf = red_flag_scan(combined)
    if rf:
        out["is_medical"] = True
        if RISK_ORDER[rf[1]] > RISK_ORDER[risk]:
            flags.append(f"red flag '{rf[0]}' → {rf[1]}")
            risk = rf[1]
            out["category"] = rf[0]
    try:
        conf = float(out.get("confidence", 0.5))
    except (TypeError, ValueError):
        conf = 0.5
    if out.get("is_medical") and conf < 0.6 and risk != "CRITICAL":
        risk = RISK_NAMES[RISK_ORDER[risk] + 1]
        flags.append("low confidence → escalated")
    out["risk_level"] = risk
    out["confidence"] = round(conf, 2)

    steps = [str(s).strip() for s in (out.get("first_aid_steps") or []) if str(s).strip()]
    fl = "en" if lang == "en" else "roman"
    if not steps or any(DOSE_PATTERN.search(s) for s in steps):
        if steps:
            flags.append("medicine/dose text removed")
        steps = FIRST_AID.get(out.get("category"), FIRST_AID["general"])[fl]
    out["first_aid_steps"] = [s[:220] for s in steps[:4]]
    fq = str(out.get("follow_up_question") or "")
    out["follow_up_question"] = "" if DOSE_PATTERN.search(fq) else fq[:220]
    out["summary_for_er"] = str(out.get("summary_for_er") or text)[:400]
    out["checks"] = flags
    return out


def triage_agent(text: str, lang: str, history: list, audio=None, region=None, floor: dict | None = None) -> dict:
    raw = gemini_triage(text, history, audio, region)
    if raw:
        raw["engine"] = f"gemini:{GEMINI_STATE['active']}"
        if raw.get("reply_language") in ("en", "roman", "ur") and not text:
            lang = raw["reply_language"]  # voice note: trust detected language
    else:
        raw = rule_triage(" ".join(history[-2:] + [text]), lang)
    raw["reply_language"] = lang
    tri = run_checks(raw, " ".join(history[-3:] + [text]), lang)
    # Check: within one episode the risk never goes DOWN because of a follow-up message
    if floor and RISK_ORDER.get(floor.get("risk_level"), 0) > RISK_ORDER[tri["risk_level"]]:
        kept = dict(floor)
        kept["checks"] = list(floor.get("checks", [])) + [f"follow-up rated {tri['risk_level']} → kept {floor['risk_level']}"]
        if text:
            kept["summary_for_er"] = (floor.get("summary_for_er", "") + f" | Update: {text}")[:400]
        return kept
    return tri


def others_line(region, lang) -> str:
    return t("others", lang, region, others=REGIONS[region]["others"]) if region in REGIONS else ""


def triage_reply(tri: dict, lang: str, region: str | None = None) -> str:
    risk = tri["risk_level"]
    head = t({"CRITICAL": "critical", "HIGH": "high", "ROUTINE": "routine"}[risk], lang, region)
    if risk != "ROUTINE" and region in REGIONS:
        head += "\n" + others_line(region, lang)
    steps = "\n".join(f"{i}. {s}" for i, s in enumerate(tri["first_aid_steps"], 1))
    parts = [head, f"{t('first_aid', lang)}\n{steps}"]
    if tri.get("follow_up_question") and risk != "CRITICAL":
        parts.append(f"❓ {tri['follow_up_question']}")
    parts.append(t("ask_dispatch", lang, region) if risk in ("CRITICAL", "HIGH") else t("routine_next", lang, region))
    parts.append(t("disclaimer", lang))
    return "\n\n".join(parts)


# ───────────────────── Agent 2: Logistics & Transport Agent ──────────────
def nearest_hospitals(loc: dict, region: str, n=3, exclude=()):
    pool = [h for h in HOSPITALS if h["region"] == region and h["name"] not in exclude]
    ranked = sorted(pool, key=lambda h: km(loc["lat"], loc["lon"], h["lat"], h["lon"]))
    return [(h, km(loc["lat"], loc["lon"], h["lat"], h["lon"])) for h in ranked[:n]]


def hospitals_text(loc: dict, region: str, lang: str, n=3) -> str:
    r = REGIONS[region]
    lines = [t("nearby", lang, region, flag=r["flag"], country=r["name"])]
    for i, (h, d) in enumerate(nearest_hospitals(loc, region, n), 1):
        lines.append(f"{i}. {h['name']} — {h['city']} (~{d:.1f} km)")
    return "\n".join(lines)


def logistics_agent(risk: str, loc: dict, region: str, exclude_hospitals=()) -> dict:
    ranked = nearest_hospitals(loc, region, n=1, exclude=exclude_hospitals) or nearest_hospitals(loc, region, n=1)
    hosp = ranked[0][0]
    fleet = [v for v in FLEET if v["region"] == region]
    if risk == "CRITICAL":
        pool = [v for v in fleet if v["kind"] == "ambulance"]
    elif risk == "ROUTINE":
        pool = [v for v in fleet if v["kind"] == "ride"]
    else:
        pool = fleet
    veh = min(pool, key=lambda v: km(loc["lat"], loc["lon"], v["lat"], v["lon"]))
    to_patient = km(veh["lat"], veh["lon"], loc["lat"], loc["lon"])
    to_hosp = km(loc["lat"], loc["lon"], hosp["lat"], hosp["lon"])
    return {
        "hospital": hosp["name"],
        "hospital_area": hosp["city"],
        "region": region,
        "vehicle": veh["id"],
        "vehicle_type": veh["type"],
        "eta_pickup_min": eta_minutes(to_patient),
        "eta_hospital_min": eta_minutes(to_patient) + eta_minutes(to_hosp),
        "simulated": True,  # Permissions: no real bookings in the prototype
    }


# ─────────────────────── Agent 3: ER Pre-Alert Agent ─────────────────────
_subscribers: set = set()
_loop: asyncio.AbstractEventLoop | None = None


def broadcast(event: dict):
    if not _loop:
        return
    data = json.dumps(event, ensure_ascii=False)
    for q in list(_subscribers):
        _loop.call_soon_threadsafe(q.put_nowait, data)


def er_prealert_agent(uid: str, channel: str, tri: dict, plan: dict, loc: dict) -> dict:
    a = {
        "id": uuid.uuid4().hex[:8].upper(),
        "created": time.time(),
        "status": "PENDING",
        "risk": tri["risk_level"],
        "category": tri.get("category", "general"),
        "summary": tri["summary_for_er"],
        "checks": tri.get("checks", []),
        "engine": tri.get("engine", ""),
        "location": loc.get("label") or f"{loc['lat']:.4f}, {loc['lon']:.4f}",
        "lat": loc["lat"],
        "lon": loc["lon"],
        "updates": [],
        "patient_uid": uid,
        "channel": channel,
        "lang": tri.get("reply_language", "roman"),
        **plan,
    }
    save_alert(a)
    broadcast({"type": "alert", "alert": public_alert(a)})
    return a


# ───────────────────────────── Notifications ─────────────────────────────
def meta_send(to: str, text: str):
    """Send a WhatsApp text via Meta Cloud API (to = digits only, e.g. 923001234567)."""
    if not (META_TOKEN and META_PHONE_ID):
        return
    for i in range(0, len(text), 4000):  # WhatsApp text limit is 4096 chars
        try:
            r = requests.post(
                f"{META_GRAPH}/{META_PHONE_ID}/messages",
                headers={"Authorization": f"Bearer {META_TOKEN}"},
                json={"messaging_product": "whatsapp", "recipient_type": "individual", "to": to,
                      "type": "text", "text": {"body": text[i:i + 4000], "preview_url": False}},
                timeout=15,
            )
            if r.status_code >= 400:
                log.warning("Meta send failed %s: %s", r.status_code, r.text[:300])
        except Exception as e:
            log.warning("Meta send error: %s", e)


def notify_patient(uid: str, channel: str, text: str):
    db_exec("INSERT INTO outbox (uid,data,created) VALUES (?,?,?)", (uid, enc(text), time.time()))
    if channel == "meta":
        phone = get_session(uid).get("phone", "")
        if phone:
            meta_send(phone.lstrip("+"), text)
        return
    if channel == "whatsapp" and TWILIO_SID and TWILIO_TOKEN:
        phone = get_session(uid).get("phone")
        if phone:
            try:
                requests.post(
                    f"https://api.twilio.com/2010-04-01/Accounts/{TWILIO_SID}/Messages.json",
                    data={"From": TWILIO_FROM, "To": phone, "Body": text},
                    auth=(TWILIO_SID, TWILIO_TOKEN),
                    timeout=15,
                )
            except Exception as e:
                log.warning("Twilio send failed: %s", e)


# ─────────────────────────── Orchestrator (state) ─────────────────────────
YES = {"haan", "han", "ha", "haa", "hn", "hanji", "haanji", "ji", "jee", "g", "yes", "yeah", "y", "ok", "okay", "theek",
       "thik", "zaroor", "bhejo", "bhej", "bhejein", "send", "ہاں", "جی", "ھاں", "بھیجو"}
NO = {"nahi", "nahin", "nai", "nhi", "na", "no", "n", "mat", "nope", "نہیں", "نہ"}
RESET = {"reset", "new", "naya", "start", "hi", "hello", "salam", "assalam o alaikum", "aoa", "سلام"}
RIDE = {"gaari", "gari", "ride", "گاڑی"}
HOSP = {"hospital", "hospitals", "haspatal", "haspataal", "aspatal", "ہسپتال", "اسپتال"}


def _is(norm: str, words: set) -> bool:
    """Short replies like "haan bhej do" / "ji haan jaldi" / "no thanks" count as commands."""
    if norm in words:
        return True
    toks = norm.split()
    if words is YES and any(t in NO for t in toks):  # "ji nahi" is a NO
        return False
    if not toks or len(toks) > 8:
        return False
    lead = toks[1] if toks[0] in {"ji", "jee", "g", "please", "plz"} and len(toks) > 1 else toks[0]
    return lead in words or (words is YES and any(t in {"bhejo", "bhejein", "bhejain", "bhej"} for t in toks))


def _norm(text: str) -> str:
    return re.sub(r"[^\w\s\u0600-\u06FF]", " ", (text or "").strip().lower()).strip()


def resolve_location(text: str, lat=None, lon=None):
    if lat is not None and lon is not None:
        try:
            return {"lat": float(lat), "lon": float(lon), "label": f"Shared GPS {float(lat):.4f}, {float(lon):.4f}"}
        except (TypeError, ValueError):
            pass
    low = re.sub(r"[-_]", " ", (text or "").lower())
    for name in _AREA_ORDER:
        if re.search(rf"\b{re.escape(name)}\b", low):
            a, b = AREAS[name]
            return {"lat": a, "lon": b, "label": name.title() + " (area)"}
    return None


def dispatch(uid: str, channel: str, s: dict, lang: str) -> str:
    tri, loc, region = s["triage"], s["location"], s.get("region")
    if region not in REGIONS:
        s["state"] = "idle"
        return t("no_region", lang)
    plan = logistics_agent(tri["risk_level"], loc, region)
    alert = er_prealert_agent(uid, channel, tri, plan, loc)
    s.update(state="dispatched", alert_id=alert["id"])
    audit(uid, "dispatch", {"alert": alert["id"], "vehicle": plan["vehicle"], "hospital": plan["hospital"]})
    msg = t("dispatched", lang, region, vehicle=plan["vehicle"], vtype=plan["vehicle_type"],
            eta=plan["eta_pickup_min"], hospital=plan["hospital"])
    return msg + "\n_(Prototype: transport is simulated)_\n\n" + hospitals_text(loc, region, lang)


def location_reply(s: dict, lang: str) -> str:
    region, loc = s.get("region"), s["location"]
    if region not in REGIONS:
        return t("no_region", lang)
    r = REGIONS[region]
    return "\n\n".join([
        t("location_ok", lang, region, flag=r["flag"], country=r["name"]) + "\n" + others_line(region, lang),
        hospitals_text(loc, region, lang),
        t("disclaimer", lang),
    ])


def handle_message(channel: str, handle: str, text: str, lat=None, lon=None, audio=None, phone=None) -> list[str]:
    """Entry point. Voice notes are transcribed first, then handled exactly like text."""
    text = (text or "").strip()
    if audio and not text:
        uid = user_id(channel, handle)
        s = get_session(uid)
        lang = s.get("lang", "roman")
        region = region_of(phone=phone or s.get("phone")) if not s.get("location") else s.get("region")
        if not GEMINI_API_KEY:
            return [t("voice_unavailable", lang, region)]
        heard = gemini_transcribe(audio)
        audit(uid, "voice_note", {"bytes": len(audio[1]), "transcribed": bool(heard)})
        if not heard:
            return [t("voice_failed", lang, region)]
        replies = _handle_text(channel, handle, heard, lat, lon, phone)
        lang = get_session(uid).get("lang", lang)
        return [t("voice_heard", lang, text=heard[:300])] + replies
    return _handle_text(channel, handle, text, lat, lon, phone)


def _handle_text(channel: str, handle: str, text: str, lat=None, lon=None, phone=None, audio=None) -> list[str]:
    uid = user_id(channel, handle)
    s = get_session(uid)
    if phone:
        s["phone"] = phone
    text = (text or "").strip()
    norm = _norm(text)
    loc = resolve_location(text, lat, lon)
    is_cmd = any(_is(norm, w) for w in (YES, NO, RIDE, HOSP))
    if text and not is_cmd and not (loc and len(norm.split()) <= 3):
        s["lang"] = detect_lang(text)  # short commands keep the earlier language
    lang = s.get("lang", "roman")
    if loc:
        s["location"] = loc
    # Region: shared location > saved location > phone country code > DEFAULT_REGION
    if s.get("location"):
        s["region"] = region_of(s["location"]["lat"], s["location"]["lon"])
    else:
        s["region"] = region_of(phone=s.get("phone"))
    region = s["region"]
    audit(uid, "in", {"text": text, "has_audio": bool(audio), "has_location": loc is not None, "region": region})

    # Reset / greeting
    if norm in RESET and not loc:
        s = {"state": "idle", "lang": lang, "history": [], "phone": s.get("phone"), "region": region_of(phone=s.get("phone"))}
        save_session(uid, s)
        return [t("welcome", lang, s["region"])]

    state = s.get("state", "idle")

    # Nearest hospitals on request
    if norm in HOSP:
        if s.get("location"):
            save_session(uid, s)
            return [location_reply(s, lang)]
        s["want_hospitals"] = True
        save_session(uid, s)
        return [t("ask_location", lang)]

    # Already dispatched → forward extra info to ER (keeps the loop open)
    if state == "dispatched" and s.get("alert_id") and (text or audio):
        a = get_alert(s["alert_id"])
        if a and a["status"] in ("PENDING", "ACCEPTED"):
            if text:
                a["updates"].append({"at": time.time(), "text": text[:300]})
                rf = red_flag_scan(text)
                if rf and RISK_ORDER[rf[1]] > RISK_ORDER[a["risk"]]:
                    a["risk"] = rf[1]
                    a["checks"].append(f"patient update: red flag '{rf[0]}' → {rf[1]}")
                save_alert(a)
                broadcast({"type": "alert", "alert": public_alert(a)})
            save_session(uid, s)
            return [t("update_sent", lang, region)]
        state = "idle"

    # Human approval #1: waiting for YES / NO
    if state == "awaiting_approval":
        if _is(norm, YES) or _is(norm, RIDE):
            audit(uid, "patient_approved")
            if s.get("location"):
                msg = dispatch(uid, channel, s, lang)
                save_session(uid, s)
                return [msg]
            s["state"] = "awaiting_location"
            save_session(uid, s)
            return [t("ask_location", lang)]
        if _is(norm, NO):
            audit(uid, "patient_declined")
            s["state"] = "idle"
            save_session(uid, s)
            return [t("declined", lang, region)]
        if loc and len(norm.split()) <= 3:  # location only → confirm, still needs YES
            save_session(uid, s)
            return [location_reply(s, lang), t("ask_dispatch", lang, region)]

    # Waiting for location after approval
    if state == "awaiting_location":
        if loc:
            msg = dispatch(uid, channel, s, lang)
            save_session(uid, s)
            return [msg]
        if norm in NO:
            s["state"] = "idle"
            save_session(uid, s)
            return [t("declined", lang, region)]
        if not red_flag_scan(text):
            save_session(uid, s)
            return [t("ask_location", lang)]

    # Routine case: patient asks for a ride
    if norm in RIDE and s.get("triage"):
        if s.get("location"):
            msg = dispatch(uid, channel, s, lang)
            save_session(uid, s)
            return [msg]
        s["state"] = "awaiting_location"
        save_session(uid, s)
        return [t("ask_location", lang)]

    # Location shared (no symptoms) → region numbers + nearest hospitals
    if loc and len(norm.split()) <= 3 and not audio:
        s.pop("want_hospitals", None)
        save_session(uid, s)
        return [location_reply(s, lang)]

    if not text and not audio:
        save_session(uid, s)
        return [t("welcome", lang, region)]

    if audio and not GEMINI_API_KEY and not text:
        save_session(uid, s)
        return [t("voice_unavailable", lang, region)]

    # Episode: forget context older than 6 hours
    if time.time() - s.get("episode_ts", 0) > 6 * 3600:
        s.update(history=[], triage=None)
    s["episode_ts"] = time.time()
    prev = s.get("triage") if state in ("awaiting_approval", "awaiting_location", "routine", "dispatched") else None

    # New / additional symptoms → Triage Agent
    tri = triage_agent(text, lang, s.get("history", []), audio, region, floor=prev)
    lang = tri.get("reply_language", lang)
    s["lang"] = lang
    if text:
        s["history"] = s.get("history", []) + [text]
    elif tri.get("transcript"):
        s["history"] = s.get("history", []) + [tri["transcript"]]
    audit(uid, "triage", {k: tri.get(k) for k in ("risk_level", "category", "confidence", "checks", "engine")})

    if not tri.get("is_medical"):
        save_session(uid, s)
        if state == "awaiting_approval":  # unclear reply while waiting → ask again, don't reset
            return [t("ask_dispatch", lang, region)]
        return [t("welcome", lang, region)]

    kept = bool(tri.get("checks")) and str(tri["checks"][-1]).startswith("follow-up rated")
    s["triage"] = tri
    s["state"] = "awaiting_approval" if tri["risk_level"] in ("CRITICAL", "HIGH") else "routine"
    save_session(uid, s)
    if kept and s["state"] == "awaiting_approval":  # short follow-up: don't repeat the whole first-aid block
        head = t("critical" if tri["risk_level"] == "CRITICAL" else "high", lang, region)
        return [head + "\n\n" + t("ask_dispatch", lang, region)]
    return [triage_reply(tri, lang, region)]


# ─────────────────────── ER staff actions (approval #2) ──────────────────
def er_action(aid: str, action: str):
    a = get_alert(aid)
    if not a:
        return None
    lang, region = a.get("lang", "roman"), a.get("region")
    if action == "accept" and a["status"] == "PENDING":
        a["status"] = "ACCEPTED"
        notify_patient(a["patient_uid"], a["channel"], t("er_accepted", lang, region, hospital=a["hospital"]))
    elif action == "divert" and a["status"] in ("PENDING", "ACCEPTED"):
        old = a["hospital"]
        tried = a.get("diverted_from", []) + [old]
        plan = logistics_agent(a["risk"], {"lat": a["lat"], "lon": a["lon"]}, region, exclude_hospitals=tried)
        if plan["hospital"] == old:
            return public_alert(a)
        a["status"] = "DIVERTED"
        save_alert(a)
        broadcast({"type": "alert", "alert": public_alert(a)})
        new = dict(a, id=uuid.uuid4().hex[:8].upper(), created=time.time(), status="PENDING",
                   hospital=plan["hospital"], hospital_area=plan["hospital_area"],
                   eta_hospital_min=plan["eta_hospital_min"], diverted_from=tried,
                   vehicle=a["vehicle"], vehicle_type=a["vehicle_type"])
        save_alert(new)
        broadcast({"type": "alert", "alert": public_alert(new)})
        s = get_session(new["patient_uid"])
        s["alert_id"] = new["id"]
        save_session(new["patient_uid"], s)
        notify_patient(a["patient_uid"], a["channel"], t("er_diverted", lang, region, old=old, hospital=plan["hospital"], eta=plan["eta_hospital_min"]))
        audit(a["patient_uid"], "er_divert", {"from": old, "to": plan["hospital"]})
        return public_alert(new)
    elif action == "close":
        a["status"] = "CLOSED"
    else:
        return public_alert(a)
    save_alert(a)
    audit(a["patient_uid"], f"er_{action}", {"alert": aid})
    broadcast({"type": "alert", "alert": public_alert(a)})
    return public_alert(a)


# ────────────────────────────── HTTP routes ──────────────────────────────
def _pin_ok(request: Request) -> bool:
    return not DASHBOARD_PIN or request.query_params.get("pin") == DASHBOARD_PIN


def _twilio_valid(request: Request, params: dict) -> bool:
    if not (TWILIO_TOKEN and PUBLIC_BASE_URL):
        return True  # validation enabled once PUBLIC_BASE_URL is set
    url = PUBLIC_BASE_URL + "/whatsapp"
    payload = url + "".join(k + params[k] for k in sorted(params))
    expected = base64.b64encode(hmac.new(TWILIO_TOKEN.encode(), payload.encode(), hashlib.sha1).digest()).decode()
    return hmac.compare_digest(expected, request.headers.get("X-Twilio-Signature", ""))


def _download_media(url: str, ctype: str):
    try:
        r = requests.get(url, auth=(TWILIO_SID, TWILIO_TOKEN) if TWILIO_SID else None, timeout=20)
        r.raise_for_status()
        if len(r.content) > 8_000_000:
            return None
        return (ctype.split(";")[0], r.content)
    except Exception as e:
        log.warning("Media download failed: %s", e)
        return None


async def whatsapp_webhook(request: Request):
    form = await request.form()
    params = {k: str(v) for k, v in form.items()}
    if not _twilio_valid(request, params):
        return Response("invalid signature", status_code=403)
    sender = params.get("From", "unknown")
    audio = None
    if int(params.get("NumMedia", "0") or 0) > 0 and params.get("MediaContentType0", "").startswith("audio"):
        audio = await run_in_threadpool(_download_media, params.get("MediaUrl0", ""), params["MediaContentType0"])
    replies = await run_in_threadpool(
        handle_message, "whatsapp", sender, params.get("Body", ""),
        params.get("Latitude"), params.get("Longitude"), audio, sender,
    )
    twiml = "<?xml version=\"1.0\" encoding=\"UTF-8\"?><Response>" + "".join(
        f"<Message>{xml_escape(r)}</Message>" for r in replies) + "</Response>"
    return Response(twiml, media_type="application/xml")



# ── Meta WhatsApp Cloud API webhook ──────────────────────────────────────
_seen_ids: list = []


def _meta_download_media(media_id: str):
    try:
        h = {"Authorization": f"Bearer {META_TOKEN}", "User-Agent": "Mozilla/5.0 (ShifaAI WhatsApp bot)"}
        info = requests.get(f"{META_GRAPH}/{media_id}", headers=h, timeout=15).json()
        if "url" not in info:
            GEMINI_STATE["last_error"] = f"meta media lookup failed: {str(info)[:200]}"
            return None
        r = requests.get(info["url"], headers=h, timeout=25)
        r.raise_for_status()
        ctype = r.headers.get("Content-Type", "")
        if ctype.startswith("text/") or "html" in ctype or "json" in ctype:
            GEMINI_STATE["last_error"] = f"meta media download returned {ctype}"
            return None
        if len(r.content) > 8_000_000:
            return None
        return ((info.get("mime_type") or "audio/ogg").split(";")[0], r.content)
    except Exception as e:
        log.warning("Meta media download failed: %s", e)
        return None


def _meta_process(msg: dict):
    """Runs after the webhook has already answered 200 (Meta expects a fast reply)."""
    wa_id = msg.get("from", "")
    mtype = msg.get("type")
    text, lat, lon, audio = "", None, None, None
    if mtype == "text":
        text = msg.get("text", {}).get("body", "")
    elif mtype in ("audio", "voice"):
        audio = _meta_download_media(msg.get(mtype, {}).get("id", ""))
        if audio is None:
            meta_send(wa_id, "🎤 Voice note download nahi ho saka. Dobara bhejein ya likh dein.")
            return
    elif mtype == "location":
        loc = msg.get("location", {})
        lat, lon = loc.get("latitude"), loc.get("longitude")
    elif mtype == "interactive":
        it = msg.get("interactive", {})
        text = (it.get("button_reply") or it.get("list_reply") or {}).get("title", "")
    elif mtype == "button":
        text = msg.get("button", {}).get("text", "")
    else:
        meta_send(wa_id, "Shifa AI text, voice note aur location samajhta hai. Apna masla likh kar ya bol kar bhejein.")
        return
    replies = handle_message("meta", wa_id, text, lat, lon, audio, "+" + wa_id)
    for r in replies:
        meta_send(wa_id, r)


async def meta_verify(request: Request):
    q = request.query_params
    if q.get("hub.mode") == "subscribe" and q.get("hub.verify_token") == META_VERIFY_TOKEN:
        return Response(q.get("hub.challenge", ""), media_type="text/plain")
    return Response("verification failed", status_code=403)


async def meta_webhook(request: Request):
    raw = await request.body()
    if META_APP_SECRET:
        sig = request.headers.get("X-Hub-Signature-256", "")
        expected = "sha256=" + hmac.new(META_APP_SECRET.encode(), raw, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return Response("invalid signature", status_code=403)
    try:
        payload = json.loads(raw or b"{}")
    except ValueError:
        return Response("bad json", status_code=400)
    msgs = []
    for entry in payload.get("entry", []):
        for ch in entry.get("changes", []):
            for m in ch.get("value", {}).get("messages", []) or []:
                mid = m.get("id")
                if mid in _seen_ids:  # Meta may deliver the same message twice
                    continue
                _seen_ids.append(mid)
                del _seen_ids[:-500]
                msgs.append(m)

    async def work():
        for m in msgs:
            await run_in_threadpool(_meta_process, m)

    return Response("ok", background=BackgroundTask(work))


async def sim_message(request: Request):
    body = await request.json()
    sid = str(body.get("sid") or "")[:64] or "anon"
    audio = None
    if body.get("audio_b64"):
        try:
            raw = base64.b64decode(str(body["audio_b64"]).split(",")[-1], validate=True)
        except Exception:
            return JSONResponse({"error": "bad audio"}, status_code=400)
        if len(raw) > 8_000_000:
            return JSONResponse({"error": "voice note too long"}, status_code=413)
        mime = str(body.get("audio_mime") or "audio/wav").split(";")[0]
        audio = (mime if mime.startswith("audio/") else "audio/wav", raw)
    replies = await run_in_threadpool(
        handle_message, "web", sid, str(body.get("text") or "")[:1000], body.get("lat"), body.get("lon"), audio)
    return JSONResponse({"replies": replies})


async def sim_poll(request: Request):
    sid = request.query_params.get("sid", "")[:64]
    try:
        after = int(float(request.query_params.get("after", "0") or 0))
    except ValueError:
        after = 0
    uid = user_id("web", sid)
    rows = db_exec("SELECT id, data FROM outbox WHERE uid=? AND id>? ORDER BY id", (uid, after))
    return JSONResponse({"messages": [{"id": i, "text": dec(d)} for i, d in rows]})


async def api_alerts(request: Request):
    if not _pin_ok(request):
        return JSONResponse({"error": "pin required"}, status_code=401)
    return JSONResponse({"alerts": list_alerts()})


async def api_alert_action(request: Request):
    if not _pin_ok(request):
        return JSONResponse({"error": "pin required"}, status_code=401)
    aid = request.path_params["aid"]
    action = (await request.json()).get("action", "")
    res = await run_in_threadpool(er_action, aid, action)
    return JSONResponse(res or {"error": "not found"}, status_code=200 if res else 404)


async def events(request: Request):
    if not _pin_ok(request):
        return Response("pin required", status_code=401)
    q: asyncio.Queue = asyncio.Queue()
    _subscribers.add(q)

    async def gen():
        try:
            yield "retry: 3000\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    data = await asyncio.wait_for(q.get(), timeout=15)
                    yield f"data: {data}\n\n"
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
        finally:
            _subscribers.discard(q)

    return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


async def health(request: Request):
    return JSONResponse({"ok": True, "llm": f"gemini:{GEMINI_STATE['active']}" if GEMINI_API_KEY else "rules-fallback",
                         "gemini_last_ok": int(GEMINI_STATE["last_ok"]), "gemini_last_error": GEMINI_STATE["last_error"],
                         "whatsapp": bool(TWILIO_SID) or bool(META_TOKEN and META_PHONE_ID),
                         "whatsapp_twilio": bool(TWILIO_SID), "whatsapp_meta": bool(META_TOKEN and META_PHONE_ID),
                         "regions": {k: {"ambulance": v["primary"], "others": v["others"]} for k, v in REGIONS.items()}})


# ─────────────────────────────── Web pages ───────────────────────────────
BASE_CSS = """
:root{--bg:#0b1220;--card:#121a2b;--muted:#8a96ad;--text:#e8edf6;--line:#22304a;--crit:#ef4444;--high:#f59e0b;--ok:#10b981;--acc:#22c55e}
*{box-sizing:border-box}body{margin:0;font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;background:var(--bg);color:var(--text)}
a{color:#7dd3fc}.wrap{max-width:1100px;margin:0 auto;padding:20px}
.btn{border:0;border-radius:10px;padding:10px 14px;font-weight:600;cursor:pointer}
"""

INDEX_HTML = """<!doctype html><html><head><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>Shifa AI</title><style>""" + BASE_CSS + """
.hero{padding:48px 0 24px}.hero h1{font-size:40px;margin:0}.hero p{color:var(--muted);font-size:18px;max-width:640px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:14px;margin-top:20px}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:18px}.card h3{margin:0 0 6px}
.card p{color:var(--muted);margin:0}.go{display:inline-block;margin-top:24px;margin-right:10px;background:var(--acc);color:#04130a;text-decoration:none}
.go2{background:#1e293b;color:var(--text)}.note{color:var(--muted);font-size:13px;margin-top:30px}
</style></head><body><div class=wrap>
<div class=hero><h1>🩺 Shifa AI</h1><p>WhatsApp-native multi-agent emergency triage, transport dispatch and hospital ER pre-alert — built to save the Golden Hour.</p>
<a class="btn go" href="/chat">📱 Try patient chat</a><a class="btn go go2" href="/dashboard">🏥 Open ER dashboard</a></div>
<div class=grid>
<div class=card><h3>1 · Triage Agent</h3><p>Understands Urdu, Roman Urdu & English (text or voice) and sets risk: Critical / High / Routine with safe first aid.</p></div>
<div class=card><h3>2 · Logistics Agent</h3><p>Detects the country from location (🇦🇪 UAE · 🇵🇰 Pakistan), shows the right ambulance number (998 / 1122), the nearest ERs and the nearest ambulance or ride partner. <i>Transport simulated in prototype.</i></p></div>
<div class=card><h3>3 · ER Pre-Alert Agent</h3><p>Pushes a live alert to the hospital before the patient arrives. Staff accept or divert.</p></div>
<div class=card><h3>✅ Human approval</h3><p>No dispatch until the patient says YES. No hospital commitment until ER staff accept.</p></div>
<div class=card><h3>🛡️ Checks</h3><p>Emergency number first · red-flag safety floor · low-confidence escalation · no medicines or doses · AES-256 encrypted records.</p></div>
</div>
<p class=note>Prototype for the Create AI Agents Championship. Shifa AI is not a doctor and does not replace emergency services. Covers UAE (Ambulance 998) and Pakistan (Rescue 1122, Edhi 115). Hospital coordinates and fleet are demo data.</p>
</div></body></html>"""

CHAT_HTML = """<!doctype html><html><head><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>Shifa AI · Patient chat</title><style>""" + BASE_CSS + """
body{background:#0b141a}.app{max-width:520px;margin:0 auto;height:100vh;display:flex;flex-direction:column}
.top{background:#1f2c34;padding:12px 16px;display:flex;align-items:center;gap:10px}.av{width:38px;height:38px;border-radius:50%;background:#25d366;display:grid;place-items:center;font-size:20px}
.top small{color:#8696a0;display:block}.msgs{flex:1;overflow:auto;padding:14px;display:flex;flex-direction:column;gap:8px}
.m{max-width:85%;padding:8px 11px;border-radius:9px;white-space:pre-wrap;line-height:1.38;font-size:15px}
.in{background:#202c33;align-self:flex-start}.out{background:#005c4b;align-self:flex-end}
.chips{display:flex;gap:6px;overflow:auto;padding:6px 10px}.chip{background:#202c33;color:#d1d7db;border:1px solid #2a3942;border-radius:16px;padding:6px 10px;font-size:13px;white-space:nowrap;cursor:pointer}
.bar{display:flex;gap:8px;padding:10px;background:#1f2c34}.bar input{flex:1;border:0;border-radius:20px;padding:11px 14px;background:#2a3942;color:#fff;font-size:15px}
.icon{background:#00a884;color:#fff;border:0;border-radius:50%;width:44px;height:44px;font-size:18px;cursor:pointer}.loc{background:#2a3942}
.typing{color:#8696a0;font-size:13px;padding:0 14px 6px;min-height:18px}
.mic{background:#2a3942}.mic.rec{background:#ef4444;animation:pulse 1s infinite}@keyframes pulse{50%{box-shadow:0 0 0 8px rgba(239,68,68,.25)}}
.m audio{display:block;max-width:230px;height:36px;margin-top:4px}
</style></head><body><div class=app>
<div class=top><div class=av>🩺</div><div><b>Shifa AI</b><small>WhatsApp demo · <a href="/dashboard" target=_blank>ER dashboard ↗</a></small></div></div>
<div class=msgs id=msgs></div><div class=typing id=typing></div>
<div class=chips id=chips></div>
<div class=bar><button class="icon loc" title="Share location" onclick=shareLoc()>📍</button><input id=inp placeholder="Message" autocomplete=off><button class="icon mic" id=mic title="Voice note" onclick=toggleMic()>🎤</button><button class=icon onclick=send()>➤</button></div>
</div><script>
const sid=(()=>{try{let s=localStorage.getItem('shifa_sid');if(!s){s=crypto.randomUUID();localStorage.setItem('shifa_sid',s)}return s}catch(e){return 'sess-'+Math.random().toString(36).slice(2)}})();
let lastId=0;const msgs=document.getElementById('msgs'),inp=document.getElementById('inp'),typing=document.getElementById('typing');
const samples=["Abbu ke seene mein dard hai aur paseena aa raha hai","My friend fainted and is not responding","Haath jal gaya chai se","Mujhe halka sar dard hai","HAAN","Gulshan Karachi","Al Quoz Dubai","Lahore","HOSPITAL","NAHI","RESET"];
document.getElementById('chips').innerHTML=samples.map(s=>`<span class=chip>${s}</span>`).join('');
document.querySelectorAll('.chip').forEach(c=>c.onclick=()=>{inp.value=c.textContent;send()});
function fmt(t){const e=t.replace(/[&<>]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]));return e.replace(/\\*([^*\\n]+)\\*/g,'<b>$1</b>').replace(/_([^_\\n]+)_/g,'<i>$1</i>')}
function add(t,cls){const d=document.createElement('div');d.className='m '+cls;d.innerHTML=fmt(t);msgs.appendChild(d);msgs.scrollTop=msgs.scrollHeight}
async function post(payload){typing.textContent='Shifa AI is typing…';try{const r=await fetch('/api/sim/message',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({sid,...payload})});const j=await r.json();(j.replies||[]).forEach(x=>add(x,'in'))}catch(e){add('⚠️ Network error','in')}typing.textContent=''}
function send(){const t=inp.value.trim();if(!t)return;add(t,'out');inp.value='';post({text:t})}
inp.addEventListener('keydown',e=>{if(e.key==='Enter')send()});
function shareLoc(){const fallback=()=>{add('📍 Location: Al Quoz (demo)','out');post({text:'',lat:25.14,lon:55.23})};
 if(!navigator.geolocation)return fallback();navigator.geolocation.getCurrentPosition(p=>{add('📍 Live location shared','out');post({text:'',lat:p.coords.latitude,lon:p.coords.longitude})},fallback,{timeout:6000})}

// ── Voice notes ───────────────────────────────────────────────
// Server has Gemini → record WAV and send audio (Gemini transcribes).
// No Gemini key → browser speech-to-text (Chrome / Android) as fallback.
let serverVoice=false,rec=null,recTimer=null,sr=null;
fetch('/health').then(r=>r.json()).then(j=>{serverVoice=String(j.llm||'').startsWith('gemini')}).catch(()=>{});
const mic=document.getElementById('mic');
function toggleMic(){ if(rec||sr){stopMic();return} startMic() }
async function startMic(){
  if(!serverVoice){
    const SR=window.SpeechRecognition||window.webkitSpeechRecognition;
    if(!SR){add('🎤 Voice ke liye Chrome use karein, ya server par GEMINI_API_KEY lagayein.','in');return}
    sr=new SR();sr.lang='ur-PK';sr.interimResults=false;sr.maxAlternatives=1;
    mic.classList.add('rec');typing.textContent='🎤 Bol rahe hain… (dobara dabayein to bhej dein)';
    sr.onresult=e=>{const txt=e.results[0][0].transcript;add('🎤 '+txt,'out');post({text:txt})};
    sr.onerror=()=>add('🎤 Awaaz samajh nahi aayi, dobara koshish karein.','in');
    sr.onend=()=>{mic.classList.remove('rec');sr=null;if(typing.textContent.startsWith('🎤'))typing.textContent=''};
    sr.start();return;
  }
  try{
    const stream=await navigator.mediaDevices.getUserMedia({audio:true});
    const ctx=new (window.AudioContext||window.webkitAudioContext)();
    const src=ctx.createMediaStreamSource(stream);const proc=ctx.createScriptProcessor(4096,1,1);const chunks=[];
    proc.onaudioprocess=e=>chunks.push(new Float32Array(e.inputBuffer.getChannelData(0)));
    src.connect(proc);proc.connect(ctx.destination);
    rec={stream,ctx,src,proc,chunks,start:Date.now()};mic.classList.add('rec');
    recTimer=setInterval(()=>{const s=Math.floor((Date.now()-rec.start)/1000);typing.textContent=`⏺ Recording 0:${String(s).padStart(2,'0')} — 🎤 dobara dabayein to bhej dein`;if(s>=60)stopMic()},300);
  }catch(e){add('🎤 Mic ki ijazat nahi mili. Browser settings mein microphone allow karein.','in')}
}
function stopMic(){
  if(sr){sr.stop();return}
  if(!rec)return;clearInterval(recTimer);typing.textContent='';mic.classList.remove('rec');
  const {stream,ctx,src,proc,chunks,start}=rec;rec=null;
  src.disconnect();proc.disconnect();stream.getTracks().forEach(t=>t.stop());const rate=ctx.sampleRate;ctx.close();
  const secs=Math.round((Date.now()-start)/1000);if(secs<1){return}
  const wav=encodeWav(chunks,rate,16000);const url=URL.createObjectURL(wav);
  const d=document.createElement('div');d.className='m out';d.innerHTML=`🎤 Voice note (0:${String(secs).padStart(2,'0')})<audio controls src="${url}"></audio>`;msgs.appendChild(d);msgs.scrollTop=msgs.scrollHeight;
  const fr=new FileReader();fr.onload=()=>post({text:'',audio_b64:fr.result,audio_mime:'audio/wav'});fr.readAsDataURL(wav);
}
function encodeWav(chunks,inRate,outRate){
  let len=chunks.reduce((a,c)=>a+c.length,0);const data=new Float32Array(len);let o=0;chunks.forEach(c=>{data.set(c,o);o+=c.length});
  const ratio=inRate/outRate,n=Math.floor(len/ratio),pcm=new Int16Array(n);
  for(let i=0;i<n;i++){const a=Math.floor(i*ratio),b=Math.min(len,Math.floor((i+1)*ratio));let sum=0;for(let j=a;j<b;j++)sum+=data[j];const v=Math.max(-1,Math.min(1,sum/Math.max(1,b-a)));pcm[i]=v<0?v*0x8000:v*0x7fff}
  const buf=new ArrayBuffer(44+pcm.length*2),dv=new DataView(buf);const w=(p,s)=>{for(let i=0;i<s.length;i++)dv.setUint8(p+i,s.charCodeAt(i))};
  w(0,'RIFF');dv.setUint32(4,36+pcm.length*2,true);w(8,'WAVE');w(12,'fmt ');dv.setUint32(16,16,true);dv.setUint16(20,1,true);dv.setUint16(22,1,true);
  dv.setUint32(24,outRate,true);dv.setUint32(28,outRate*2,true);dv.setUint16(32,2,true);dv.setUint16(34,16,true);w(36,'data');dv.setUint32(40,pcm.length*2,true);
  new Int16Array(buf,44).set(pcm);return new Blob([buf],{type:'audio/wav'});
}
async function poll(){try{const r=await fetch(`/api/sim/poll?sid=${sid}&after=${lastId}`);const j=await r.json();j.messages.forEach(m=>{add(m.text,'in');lastId=Math.max(lastId,m.id)})}catch(e){}}
(async()=>{try{const r=await fetch(`/api/sim/poll?sid=${sid}&after=0`);const j=await r.json();j.messages.forEach(m=>lastId=Math.max(lastId,m.id))}catch(e){}
 add('👋 Shifa AI — emergency likhein ya 🎤 dabakar voice note bhejein (Urdu, Roman Urdu ya English). Neeche sample par tap kar ke bhi try kar sakte hain.','in');setInterval(poll,3000)})();
</script></body></html>"""

DASH_HTML = """<!doctype html><html><head><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>Shifa AI · ER Dashboard</title><style>""" + BASE_CSS + """
header{display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap}h1{margin:0;font-size:24px}
.live{display:inline-flex;align-items:center;gap:6px;color:var(--muted);font-size:14px}.dot{width:9px;height:9px;border-radius:50%;background:#64748b}.dot.on{background:var(--ok);box-shadow:0 0 8px var(--ok)}
.stats{display:flex;gap:10px;margin:16px 0;flex-wrap:wrap}.stat{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:10px 14px;min-width:120px}.stat b{font-size:22px;display:block}.stat span{color:var(--muted);font-size:12px}
.list{display:grid;gap:12px}.a{background:var(--card);border:1px solid var(--line);border-left:6px solid var(--muted);border-radius:12px;padding:14px 16px}
.a.CRITICAL{border-left-color:var(--crit)}.a.HIGH{border-left-color:var(--high)}.a.ROUTINE{border-left-color:var(--ok)}
.a.new{animation:flash 1.2s ease 3}@keyframes flash{50%{background:#3b1d1d}}
.row{display:flex;justify-content:space-between;gap:10px;flex-wrap:wrap;align-items:center}.tag{font-size:12px;font-weight:700;padding:3px 8px;border-radius:6px;background:#1e293b}
.tag.CRITICAL{background:var(--crit);color:#fff}.tag.HIGH{background:var(--high);color:#1a1200}.tag.ROUTINE{background:var(--ok);color:#04130a}
.st{font-size:12px;color:var(--muted)}.sum{margin:8px 0;font-size:15px}.meta{color:var(--muted);font-size:13px;line-height:1.6}
.chk{font-size:12px;color:#fbbf24}.upd{font-size:13px;color:#c4b5fd;margin-top:4px}.acts{margin-top:10px;display:flex;gap:8px;flex-wrap:wrap}
.acc{background:var(--acc);color:#04130a}.div{background:#334155;color:#fff}.cls{background:transparent;color:var(--muted);border:1px solid var(--line)}
.empty{color:var(--muted);text-align:center;padding:40px;border:1px dashed var(--line);border-radius:12px}
</style></head><body><div class=wrap>
<header><h1>🏥 ER Pre-Alert Dashboard</h1><span class=live><span class=dot id=dot></span><span id=lv>connecting…</span></span></header>
<div class=stats><div class=stat><b id=sc>0</b><span>Critical active</span></div><div class=stat><b id=sh>0</b><span>High active</span></div><div class=stat><b id=sp>0</b><span>Awaiting ER</span></div></div>
<div class=list id=list></div>
<p class=st>Human approval: staff must <b>Accept</b> or <b>Divert</b> each alert. Transport is simulated in this prototype.</p>
</div><script>
const pin=new URLSearchParams(location.search).get('pin')||'';const q=pin?`?pin=${encodeURIComponent(pin)}`:'';
const $=id=>document.getElementById(id),sc=$('sc'),sh=$('sh'),sp=$('sp'),list=$('list'),dot=$('dot'),lv=$('lv');
let alerts={};const esc=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
function ago(ts){const s=Math.floor(Date.now()/1000-ts);return s<60?s+'s ago':Math.floor(s/60)+' min ago'}
function render(newId){const arr=Object.values(alerts).sort((a,b)=>b.created-a.created);const act=arr.filter(a=>['PENDING','ACCEPTED'].includes(a.status));
 sc.textContent=act.filter(a=>a.risk==='CRITICAL').length;sh.textContent=act.filter(a=>a.risk==='HIGH').length;sp.textContent=arr.filter(a=>a.status==='PENDING').length;
 list.innerHTML=arr.length?arr.map(a=>{const eta=Math.max(0,Math.round(a.eta_hospital_min-(Date.now()/1000-a.created)/60));
 return `<div class="a ${a.risk} ${a.id===newId?'new':''}"><div class=row><div><span class="tag ${a.risk}">${a.risk}</span> <b>#${a.id}</b> · ${esc(a.category).replace('_',' ')}</div><span class=st>${a.status} · ${ago(a.created)}</span></div>
 <div class=sum>${esc(a.summary)}</div>
 <div class=meta>🏥 ${esc(a.hospital)} · 🚑 ${esc(a.vehicle)} (${esc(a.vehicle_type)}) · ⏱ arrives in ~${eta} min<br>${a.region==='PK'?'🇵🇰':a.region==='AE'?'🇦🇪':'📍'} ${esc(a.location)} · ${esc(a.hospital_area||'')} · 🤖 ${esc(a.engine)}</div>
 ${(a.checks||[]).length?`<div class=chk>🛡 Checks: ${a.checks.map(esc).join(' · ')}</div>`:''}
 ${(a.updates||[]).map(u=>`<div class=upd>💬 Patient update: ${esc(u.text)}</div>`).join('')}
 ${['PENDING','ACCEPTED'].includes(a.status)?`<div class=acts>${a.status==='PENDING'?`<button class="btn acc" onclick="act('${a.id}','accept')">✓ Accept</button>`:''}<button class="btn div" onclick="act('${a.id}','divert')">↪ Divert (ER full)</button><button class="btn cls" onclick="act('${a.id}','close')">Close</button></div>`:''}</div>`}).join(''):'<div class=empty>No alerts yet. Send an emergency from the <a href="/chat" target=_blank>patient chat</a>.</div>'}
async function load(){const r=await fetch('/api/alerts'+q);if(r.status===401){list.innerHTML='<div class=empty>Add ?pin=YOUR_PIN to the URL.</div>';return}const j=await r.json();alerts={};j.alerts.forEach(a=>alerts[a.id]=a);render()}
async function act(id,action){await fetch(`/api/alerts/${id}/action${q}`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({action})})}
function beep(){try{const c=new AudioContext(),o=c.createOscillator();o.frequency.value=880;o.connect(c.destination);o.start();setTimeout(()=>o.stop(),250)}catch(e){}}
function live(){const es=new EventSource('/events'+q);es.onopen=()=>{dot.classList.add('on');lv.textContent='live'};es.onerror=()=>{dot.classList.remove('on');lv.textContent='reconnecting…'};
 es.onmessage=e=>{const m=JSON.parse(e.data);if(m.type==='alert'){const isNew=!alerts[m.alert.id];alerts[m.alert.id]=m.alert;render(isNew?m.alert.id:null);if(isNew&&m.alert.risk!=='ROUTINE')beep()}}}
load().then(live);setInterval(()=>render(),30000);
</script></body></html>"""


async def page_index(request):
    return HTMLResponse(INDEX_HTML)


async def page_chat(request):
    return HTMLResponse(CHAT_HTML)


async def page_dashboard(request):
    return HTMLResponse(DASH_HTML)


@asynccontextmanager
async def lifespan(app):
    global _loop
    _loop = asyncio.get_running_loop()
    log.info("Shifa AI ready — LLM: %s, regions: UAE (998) + Pakistan (1122)", GEMINI_MODEL if GEMINI_API_KEY else "rules fallback")
    yield


app = Starlette(
    routes=[
        Route("/", page_index),
        Route("/chat", page_chat),
        Route("/dashboard", page_dashboard),
        Route("/health", health),
        Route("/whatsapp", whatsapp_webhook, methods=["POST"]),
        Route("/meta-webhook", meta_verify, methods=["GET"]),
        Route("/meta-webhook", meta_webhook, methods=["POST"]),
        Route("/api/sim/message", sim_message, methods=["POST"]),
        Route("/api/sim/poll", sim_poll),
        Route("/api/alerts", api_alerts),
        Route("/api/alerts/{aid}/action", api_alert_action, methods=["POST"]),
        Route("/events", events),
    ],
    lifespan=lifespan,
)
