import asyncio
import base64
import hashlib
import json
import logging
import os
import random
import re
import secrets
import shutil
import subprocess
import signal
import sys
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.metadata import distributions
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import httpx
from telegram import (InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton,
                      ReplyKeyboardMarkup, Update)
from telegram.error import BadRequest, NetworkError, TelegramError
from telegram.ext import (Application, ApplicationHandlerStop, CallbackQueryHandler,
                          CommandHandler, ContextTypes, MessageHandler,
                          TypeHandler, filters)

# ====== EKHANE NIJER TOTHYO DIN ======
BOT_TOKEN = os.environ.get("9221690517:AAEjpBMSO5iPUL9a1vfDOPalU0J6uS6t8Hw", "")
ADMIN_ID = int(os.environ.get("7570068441") or 0)
DEFAULT_LIMIT = 3  # protiti user koyta file rakhte parbe

# Join verification: bot ke channel ar group dutotei ADMIN banate hobe.
# Format: ("@username ba -100xxxxxxxxxx", "Button er naam", "join link")
REQUIRED_CHATS = [
    # ("@amar_channel", "📢 Channel", "https://t.me/amar_channel"),
    # ("@amar_group", "👥 Group", "https://t.me/amar_group"),
]
REFS_PER_SLOT = 2    # koyta refer e 1 ta extra file slot
MAX_BONUS = 5        # refer theke sorboccho koyta extra slot
AUTO_APPROVE = False  # True dile je keu join korei script chalate parbe (jhukipurno)
# Premium: id -> (naam, extra slot, bot star dam). Meyad PREMIUM_DAYS din.
PLANS = {"basic": ("Basic", 5, 50), "pro": ("Pro", 15, 120)}
PREMIUM_DAYS = 30
# Daily bonus ar lucky spin (dine ekbar kore, Bangladesh somoy)
DAILY_COINS = 10          # protidiner bonus
STREAK_COINS = 2          # tana proti din e extra (sorboccho 7 din)
SPIN_PRIZES = [0, 5, 10, 20, 50, 100]
SPIN_WEIGHTS = [20, 30, 25, 15, 8, 2]
COIN_SLOT_PRICE = 100     # koto coin e 1 ta extra slot
MAX_COIN_SLOTS = 10
MAX_ZIP_MB, MAX_ZIP_FILES = 50, 500  # zip khulle sorboccho size ar file
# AI: https://aistudio.google.com theke free API key niye nicher ghore boshan
AI_API_KEY = os.environ.get("AI_API_KEY", "")
AI_MODELS = ["gemini-3.5-flash-lite", "gemini-3.8-flash"]  # age druto model, busy/slow hole porerta
AI_URL = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
AI_DAILY_LIMIT = 20  # protiti user dine koyta prosno korte parbe (admin er limit nei)
# =====================================

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)

BASE = Path(__file__).resolve().parent
STORE = Path(os.environ.get("DATA_DIR") or BASE)
DIR = STORE / "scripts"
DIR.mkdir(parents=True, exist_ok=True)
DATA = STORE / "data.json"
MAX_RUNNING = int(os.environ.get("MAX_RUNNING") or 3)      # eksathe koyta script
MAX_TOTAL_MB = int(os.environ.get("MAX_TOTAL_MB") or 400)  # bot + sob script er RAM
LOG_MAX = 2 * 2**20
pip_lock = asyncio.Lock()
running, started = {}, {}  # key = "uid/name.py"
BOOT = time.time()
PIP_NAMES = {"PIL": "pillow", "cv2": "opencv-python-headless", "bs4": "beautifulsoup4",
             "yaml": "pyyaml", "telebot": "pyTelegramBotAPI", "dotenv": "python-dotenv",
             "Crypto": "pycryptodome", "telegram": "python-telegram-bot",
             "sklearn": "scikit-learn", "discord": "discord.py"}

def load():
    if DATA.exists():
        try:
            return json.loads(DATA.read_text())
        except ValueError:
            DATA.replace(DATA.with_suffix(".broken"))
            logging.error("data.json noshto, .broken name rakha holo")
    return {"users": {}, "on": [], "auto": []}


db = load()


def save():
    tmp = DATA.with_suffix(".tmp")
    tmp.write_text(json.dumps(db, indent=1))
    tmp.replace(DATA)


def valid(name):
    return bool(re.fullmatch(r"[\w\u0980-\u09FF.\-]{1,60}\.py", name)) and not name.startswith(".")


def safe_name(name, ext):
    stem = re.sub(r"[^\w\u0980-\u09FF\-]+", "_", name[:-len(ext)]).strip("_")[:40]
    return (stem or "file") + ext


def path(key):
    return DIR / key


def files(uid):
    home = DIR / str(uid)
    found = (p.relative_to(home) for p in home.rglob("*.py") if p.is_file())
    return sorted(r.as_posix() for r in found if not any(x.startswith(".") for x in r.parts))


def projects(uid):
    return sorted({n.split("/")[0] for n in files(uid) if "/" in n})


def used(uid):
    """Slot: protiti alada .py = 1, protiti zip project = 1."""
    return sum("/" not in n for n in files(uid)) + len(projects(uid))


def all_keys():
    return [f"{d.name}/{n}" for d in DIR.iterdir() if d.is_dir() for n in files(d.name)]


def short(key):
    # Telegram er button data 64 byte er beshi hoy na, tai choto hash
    return "#" + hashlib.sha1(key.encode()).hexdigest()[:12]


def find_key(token):
    keys = all_keys()
    keys += [f"{d.name}/{p}" for d in DIR.iterdir() if d.is_dir() for p in projects(d.name)]
    return next((k for k in keys if short(k) == token), None)


def entry_files(uid, proj):
    """Project er je file gulo onno file import kore na, segulo-i chalano hobe."""
    names = [n for n in files(uid) if n.startswith(proj + "/")]
    imported = set()
    for n in names:
        src = path(f"{uid}/{n}").read_text(errors="replace")
        for a, b in re.findall(r"^\s*(?:from\s+([\w.]+)\s+import\s+([^\n#]+)|import\s+[^\n#]+)", src, re.M):
            imported.update(a.split("."))
            imported.update(w.split()[0] for w in b.split(",") if w.split())
        for line in re.findall(r"^\s*import\s+([^\n#]+)", src, re.M):
            for part in line.split(","):
                if part.split():
                    imported.update(part.split()[0].split("."))
    return [n for n in names if Path(n).stem not in imported and Path(n).name != "__init__.py"]


def today(offset=0):
    return time.strftime("%Y-%m-%d", time.gmtime(time.time() + 6 * 3600 + offset * 86400))


def user(uid):
    return db["users"].setdefault(str(uid), {"name": str(uid), "status": "ok"})


def daily_bonus(uid):
    u = user(uid)
    if u.get("daily") == today():
        return "⏳ আজকের বোনাস নেওয়া হয়ে গেছে। কাল আবার আসুন।"
    u["streak"] = u.get("streak", 0) + 1 if u.get("daily") == today(-1) else 1
    got = DAILY_COINS + STREAK_COINS * (min(u["streak"], 7) - 1)
    u["daily"] = today()
    u["coins"] = u.get("coins", 0) + got
    save()
    return f"🎁 ডেইলি বোনাস: +{got} কয়েন\n🔥 টানা {u['streak']} দিন\n💰 মোট কয়েন: {u['coins']}"


def lucky_spin(uid):
    u = user(uid)
    if u.get("spin") == today():
        return "⏳ আজকের স্পিন শেষ। কাল আবার আসুন।"
    got = random.choices(SPIN_PRIZES, SPIN_WEIGHTS)[0]
    u["spin"] = today()
    u["coins"] = u.get("coins", 0) + got
    save()
    head = f"🎉 আপনি জিতেছেন {got} কয়েন!" if got else "😅 এবার কিছু পাননি।"
    return f"🎡 লাকি স্পিন\n{head}\n💰 মোট কয়েন: {u['coins']}"


def buy_slot(uid):
    u = user(uid)
    if u.get("coin_slots", 0) >= MAX_COIN_SLOTS:
        return "❌ কয়েন দিয়ে আর স্লট কেনা যাবে না।"
    if u.get("coins", 0) < COIN_SLOT_PRICE:
        return f"❌ {COIN_SLOT_PRICE} কয়েন লাগবে। আপনার আছে {u.get('coins', 0)}।"
    u["coins"] -= COIN_SLOT_PRICE
    u["coin_slots"] = u.get("coin_slots", 0) + 1
    save()
    return f"✅ ১টি নতুন স্লট পেয়েছেন!\n💰 বাকি কয়েন: {u['coins']}"


def buy_premium(uid, plan):
    u = user(uid)
    name, _, price = PLANS[plan]
    if u.get("stars", 0) < price:
        return f"❌ {price} 🌟 লাগবে। আপনার আছে {u.get('stars', 0)} 🌟।\nস্টার পেতে: /support"
    u["stars"] -= price
    prem = u.setdefault("prem", {})
    prem[plan] = max(prem.get(plan, 0), time.time()) + PREMIUM_DAYS * 86400
    save()
    return f"✅ প্রিমিয়াম {name} চালু হলো!\nস্লট: {limit(uid)}\n🌟 বাকি স্টার: {u['stars']}"


SUPPORT_TEXT = """💬 সাপোর্ট সেন্টার

যেসব বিষয়ে সাহায্য নিতে পারেন:
📤 ফাইল আপলোড বা চালাতে সমস্যা
🧩 মডিউল ইনস্টল হচ্ছে না
🌟 স্টার বা প্রিমিয়াম
🎟 রিডিম কোড
📄 স্লট বাড়ানো

✍️ লিখে পাঠান:
/support আপনার সমস্যা

⚠️ বট টোকেন বা পাসওয়ার্ড পাঠাবেন না।"""


CONTACT_TEXT = """👨‍💻 অ্যাডমিন সাপোর্ট

স্বাগতম! কোনো সমস্যায় পড়লে চিন্তা করবেন না, আমরা সাহায্য করতে আছি।

🔹 ফাইল আপলোড বা রান সমস্যা
🔹 মডিউল ইনস্টল সমস্যা
🔹 প্রিমিয়াম ও 🌟 স্টার
🔹 রিডিম কোড ও স্লট
🔹 অ্যাকাউন্ট বা ভেরিফিকেশন সমস্যা
🔹 নতুন ফিচারের পরামর্শ

📌 মেসেজ দেওয়ার সময় লিখুন:
• আপনার আইডি: {uid}
• ফাইলের নাম
• কী সমস্যা হচ্ছে (স্ক্রিনশট দিলে ভালো)

⏳ উত্তরের জন্য একটু অপেক্ষা করুন, বারবার মেসেজ দেবেন না।
⚠️ বট টোকেন বা পাসওয়ার্ড কাউকে দেবেন না।

🙏 আমাদের সাথে থাকার জন্য ধন্যবাদ!"""


def allowed(uid):
    return uid == ADMIN_ID or db["users"].get(str(uid), {}).get("status") == "ok"


def limit(uid):
    u = db["users"].get(str(uid), {})
    return (u.get("limit", DEFAULT_LIMIT) + min(u.get("refs", 0) // REFS_PER_SLOT, MAX_BONUS)
            + u.get("extra", 0) + u.get("coin_slots", 0) + sum(PLANS[p][1] for p in active_plans(u)))


def can_ai(uid):
    """AI sobar jonno (ban chara); hosting er jonno admin approval lage."""
    return uid == ADMIN_ID or db["users"].get(str(uid), {}).get("status") != "ban"


def set_mode(uid, mode):
    u = user(uid)
    if u.get("mode", "host") != mode:
        u["mode"] = mode
        save()


def in_ai(uid):
    return db["users"].get(str(uid), {}).get("mode") == "ai"


def ai_kb():
    return kb([btn("❌ AI মোড বন্ধ করুন", "aiexit", "danger")])


def active_plans(u):
    return [p for p, until in u.get("prem", {}).items() if p in PLANS and until > time.time()]


def flag(group, key, on):
    items = set(db[group])
    items.add(key) if on else items.discard(key)
    db[group] = sorted(items)
    save()


def alive(key):
    return key in running and running[key].poll() is None


def child_setup():
    """Memory shesh hole kernel jeno bot er age script ke marae."""
    try:
        os.nice(10)
        Path("/proc/self/oom_score_adj").write_text("1000")
    except OSError:
        pass


def total_ram():
    try:
        return proc_usage(os.getpid())[0]
    except (OSError, ValueError, AttributeError):
        return 0


def start_script(key):
    if alive(key):
        return
    p = path(key)
    count = sum(alive(k) for k in list(running))
    why = None
    if count >= MAX_RUNNING:
        why = f"eksathe sorboccho {MAX_RUNNING}ti script cholte pare"
    elif total_ram() + 60 > MAX_TOTAL_MB:
        why = "server er RAM prai shesh"
    if why:
        Path(f"{p}.log").write_text(f"⚠️ চালু হয়নি: {why}. অন্য স্ক্রিপ্ট বন্ধ করে আবার চেষ্টা করুন।\n")
        flag("on", key, False)
        return
    keep = ("PATH", "HOME", "LANG", "LC_ALL", "TZ", "TMPDIR", "VIRTUAL_ENV", "SSL_CERT_FILE")
    env = {k: os.environ[k] for k in keep if k in os.environ}
    uid, name = key.split("/", 1)
    if "/" in name:
        env["PYTHONPATH"] = str(DIR / uid / name.split("/")[0])
    Path(f"{p}.log").write_text("")
    with open(f"{p}.log", "a") as log:
        running[key] = subprocess.Popen([sys.executable, "-u", p.name], cwd=p.parent, env=env,
                                        stdin=subprocess.PIPE, start_new_session=True,
                                        preexec_fn=child_setup,
                                        stdout=log, stderr=subprocess.STDOUT)
    started[key] = time.time()
    flag("on", key, True)


def kill_tree(proc, sig):
    try:
        os.killpg(proc.pid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def stop_script(key):
    flag("on", key, False)
    if alive(key):
        proc = running[key]
        kill_tree(proc, signal.SIGTERM)
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
        kill_tree(proc, signal.SIGKILL)
        proc.wait()


def read_log(key):
    log = Path(f"{path(key)}.log")
    if not log.exists():
        return "কোনো লগ নেই।"
    with open(log, "rb") as f:
        f.seek(max(0, log.stat().st_size - 3000))
        return f.read().decode(errors="replace") or "কোনো লগ নেই।"


def missing_module(key):
    if alive(key):
        return None
    found = re.findall(r"ModuleNotFoundError: No module named '([\w.]+)'", read_log(key))
    if not found:
        return None
    mod = found[-1].split(".")[0]
    return PIP_NAMES.get(mod, mod)


def btn(text, data, style="primary"):
    return InlineKeyboardButton(text, callback_data=data, style=style)


def kb(*rows):
    return InlineKeyboardMarkup([r for r in rows if r])


# nicher menu: (lekha, action, rong)
MENU = [
    [("💎 ✦ BUY PREMIUM ✦ 💎", "premium", "success")],
    [("📤 UPLOAD FILE", "upload", "success"), ("📂 MY BOTS", "list", "primary"), ("📊 BOT STATUS", "status", "primary")],
    [("👤 PROFILE", "me", "primary"), ("🎁 REFER", "refer", "success"), ("🎟 REDEEM CODE", "redeem", "danger")],
    [("⚡ SERVER PING", "ping", "primary"), ("🚀 PRO FEATURES", "pro", "danger"), ("🛠 HELP", "help", "success")],
    [("🤖 ✦ AI ASSISTANT ✦ 🤖", "ai", "primary")],
]
ADMIN_ROW = [("👑 অ্যাডমিন প্যানেল", "admin", "primary")]
MENU_ACTIONS = {t: act for row in [*MENU, ADMIN_ROW] for t, act, _ in row}


def main_menu(uid):
    rows = MENU + ([ADMIN_ROW] if uid == ADMIN_ID else [])
    return ReplyKeyboardMarkup([[KeyboardButton(t, style=st) for t, _, st in row] for row in rows],
                               resize_keyboard=True)


class MenuTap:
    """Nicher button chapleo inline button er moto ekoi code chole."""

    def __init__(self, message, user, action):
        self.message, self.from_user, self.data = message, user, action

    async def answer(self, text=None, **kwargs):
        if text:
            await self.message.reply_text(text)

    async def edit_message_text(self, text, reply_markup=None):
        await self.message.reply_text(text, reply_markup=reply_markup)


def dot(key):
    return "🟢" if alive(key) else "🔴"


def file_rows(uid):
    names = files(uid)
    rows = [[btn(f"{dot(f'{uid}/{n}')} {n}", f"file:{short(f'{uid}/{n}')}")]
            for n in names if "/" not in n]
    rows += [[btn(f"🗂 {p}", f"proj:{short(f'{uid}/{p}')}")] for p in projects(uid)]
    return rows[:80]


def file_list(uid):
    return kb(*file_rows(uid), [btn("📤 আপলোড", "upload", "success"), btn("🔙 পিছনে", "home")])


def project_menu(key):
    uid, proj = key.split("/", 1)
    rows = [[btn(f"{dot(f'{uid}/{n}')} {n[len(proj) + 1:]}", f"file:{short(f'{uid}/{n}')}")]
            for n in files(uid) if n.startswith(proj + "/")]
    h = short(key)
    return kb(*rows[:80],
              [btn("▶️ প্রজেক্ট চালান", f"prun:{h}", "success"), btn("⏹ বন্ধ", f"pstop:{h}", "danger")],
              [btn("🗑 প্রজেক্ট মুছুন", f"pask:{h}", "danger"), btn("🔙 পিছনে", f"user:{uid}")])


def file_menu(key):
    mod = missing_module(key)
    auto = "✅" if key in db["auto"] else "❌"
    uid, name = key.split("/", 1)
    h = short(key)
    back = f"proj:{short(uid + '/' + name.split('/')[0])}" if "/" in name else f"user:{uid}"
    return kb(
        [btn(f"📦 {mod} ইনস্টল করুন", f"pip:{h}", "success")] if mod else [],
        [btn("▶️ চালান", f"run:{h}", "success"), btn("⏹ বন্ধ", f"stop:{h}", "danger")],
        [btn("🔄 রিস্টার্ট", f"restart:{h}"), btn("📜 লগ", f"logs:{h}")],
        [btn(f"♻️ অটো রিস্টার্ট {auto}", f"auto:{h}"), btn("🧹 লগ মুছুন", f"clear:{h}")],
        [btn("⬇️ ফাইল", f"get:{h}"), btn("🧾 পুরো লগ", f"getlog:{h}")],
        [btn("🗑 ডিলিট", f"ask:{h}", "danger"), btn("🔙 পিছনে", back)])


def file_info(key):
    text = f"📄 {key.split('/', 1)[1]}\n📏 {path(key).stat().st_size / 1024:.1f} KB\n"
    if alive(key):
        return text + f"🟢 চলছে ({int(time.time() - started[key]) // 60} মিনিট)"
    mod = missing_module(key)
    return text + "🔴 বন্ধ" + (f"\n⚠️ মডিউল নেই: {mod}" if mod else "")


async def run_cmd(*cmd):
    p = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    try:
        out, _ = await asyncio.wait_for(p.communicate(), 300)
    except asyncio.TimeoutError:
        p.kill()
        await p.communicate()
        return False, "ইনস্টল ৫ মিনিটে শেষ হয়নি।"
    return p.returncode == 0, out.decode(errors="replace")[-1200:]


async def pip_install(package):
    async with pip_lock:  # eksathe onek install hole RAM shesh hoy
        return await _pip_install(package)


async def _pip_install(package):
    start = time.time()
    # uv pip er cheye onek fast; na thakle ba fail korle pip diye hobe
    ok, out = await run_cmd(sys.executable, "-m", "uv", "pip", "install",
                            "--python", sys.executable, package)
    if not ok:
        ok, out = await run_cmd(sys.executable, "-m", "pip", "install", "--prefer-binary",
                                "--disable-pip-version-check", package)
    took = int(time.time() - start)
    return ok, f"{out}\n⏱ {took} সেকেন্ড"


def user_menu(uid):
    status = db["users"].get(uid, {}).get("status")
    rows = file_rows(uid)
    return kb(
        *rows,
        [btn("✅ অনুমোদন", f"ok:{uid}", "success") if status != "ok"
         else btn("🚫 ব্যান", f"ban:{uid}", "danger")],
        [btn("➖ লিমিট", f"less:{uid}"), btn("➕ লিমিট", f"more:{uid}")],
        [btn("🔙 পিছনে", "users")])


def user_info(uid):
    u = db["users"].get(uid, {})
    on = sum(alive(f"{uid}/{n}") for n in files(uid))
    return (f"👤 {u.get('name', uid)}\nID: {uid}\nস্ট্যাটাস: {u.get('status')}\n"
            f"ফাইল: {used(uid)}/{limit(int(uid))}\nরেফার: {u.get('refs', 0)}\n"
            f"কয়েন: {u.get('coins', 0)}\nস্টার: {u.get('stars', 0)}\nচলছে: {on}")


# ====== অ্যাডমিন প্যানেলের বাড়তি ফিচার ======
RAM_LIMIT_MB = 150   # ekta script er sorboccho RAM, 0 = bondho
CPU_LIMIT = 90       # ek core er koto % (tana 30 sec), 0 = bondho
usage = {}           # key -> (somoy, cpu second, koybar beshi)

SETTINGS = {  # id -> (naam, sorbonimno, sorboccho)
    "free": ("ফ্রি স্লট", 0, 100),
    "ai": ("AI দৈনিক সীমা", 0, 10000),
    "basic": ("Basic দাম (স্টার)", 1, 100000),
    "pro": ("Pro দাম (স্টার)", 1, 100000),
    "ram": ("RAM সীমা MB (0=বন্ধ)", 0, 100000),
    "cpu": ("CPU সীমা % (0=বন্ধ)", 0, 1000),
}


def apply_settings():
    global DEFAULT_LIMIT, AI_DAILY_LIMIT, AUTO_APPROVE, RAM_LIMIT_MB, CPU_LIMIT
    c = db.get("settings", {})
    DEFAULT_LIMIT = c.get("free", DEFAULT_LIMIT)
    AI_DAILY_LIMIT = c.get("ai", AI_DAILY_LIMIT)
    AUTO_APPROVE = c.get("auto", AUTO_APPROVE)
    RAM_LIMIT_MB = c.get("ram", RAM_LIMIT_MB)
    CPU_LIMIT = c.get("cpu", CPU_LIMIT)
    for p in ("basic", "pro"):
        if p in c:
            PLANS[p] = (PLANS[p][0], PLANS[p][1], c[p])


def setting_value(k):
    if k in PLANS:
        return PLANS[k][2]
    return {"free": DEFAULT_LIMIT, "ai": AI_DAILY_LIMIT, "ram": RAM_LIMIT_MB, "cpu": CPU_LIMIT}[k]


def admin_menu():
    return kb(
        [btn("👥 ইউজার", "users"), btn("🔍 ইউজার খোঁজা", "a:find")],
        [btn("⏳ অপেক্ষমাণ", "a:pending"), btn("🟢 চলমান বট", "a:running", "success")],
        [btn("📢 ব্রডকাস্ট", "a:bc", "success"), btn("📈 পরিসংখ্যান", "a:stats")],
        [btn("🎟 কোড তৈরি", "a:gencode", "success"), btn("🧾 কোড তালিকা", "a:codes")],
        [btn("🌟 স্টার দিন", "a:star"), btn("📡 চ্যানেল/গ্রুপ", "a:chats")],
        [btn("⚙️ সেটিংস", "a:settings"), btn("🖥 সার্ভার", "server")],
        [btn("💾 ব্যাকআপ", "backup"), btn("♻️ রিস্টোর", "a:restore", "danger")],
        [btn("🛠 মেইনটেন্যান্স চালু" if db.get("maint") else "🛠 মেইনটেন্যান্স বন্ধ", "maint")],
        [btn("⏹ সবকিছু বন্ধ", "killall", "danger"), btn("🔙 পিছনে", "home")])


def back_admin(*rows):
    return kb(*rows, [btn("🔙 অ্যাডমিন প্যানেল", "admin")])


def uname(uid):
    return db["users"].get(uid, {}).get("name", uid)


def settings_view():
    rows = [[btn(f"{name}: {setting_value(k)}", f"a:set:{k}")] for k, (name, _, _) in SETTINGS.items()]
    rows.append([btn(f"অটো-অ্যাপ্রুভ: {'চালু ✅' if AUTO_APPROVE else 'বন্ধ ❌'}", "a:auto",
                     "success" if AUTO_APPROVE else "danger")])
    return "⚙️ সেটিংস\nযেটা বদলাবেন সেটায় চাপুন।", back_admin(*rows)


def codes_view():
    all_codes = db.get("codes", {})
    text = "\n".join(f"{c}: +{v['slots']} স্লট ({len(v['used'])}/{v['uses']})" for c, v in all_codes.items())
    rows = [[btn(f"🗑 {c}", f"a:delcode:{c}", "danger")] for c in list(all_codes)[-30:]]
    return "🧾 রিডিম কোড\n" + (text[-3000:] or "কোনো কোড নেই।"), back_admin(*rows)


def chats_view():
    rows = [[btn(f"🗑 {c[1]}", f"a:delch:{c[0]}", "danger")] for c in required_chats()]
    text = "📡 জয়েন করতে হবে এমন চ্যানেল/গ্রুপ\n" + (
        "\n".join(f"{c[1]}: {c[0]}" for c in required_chats()) or "কোনোটা নেই।")
    return text, back_admin(*rows, [btn("➕ যোগ করুন", "a:addch", "success")])


def stats_text():
    users = list(db["users"].values())
    return ("📈 পরিসংখ্যান\n"
            f"👥 মোট ইউজার: {len(users)}\n"
            f"🆕 আজ নতুন: {sum(u.get('joined') == today() for u in users)}\n"
            f"⭐ প্রিমিয়াম ইউজার: {sum(bool(active_plans(u)) for u in users)}\n"
            f"🤖 আজ AI প্রশ্ন: {sum(u.get('ai_count', 0) for u in users if u.get('ai_day') == today())}\n"
            f"🚫 ব্যান: {sum(u.get('status') == 'ban' for u in users)}\n"
            f"📄 মোট ফাইল: {len(all_keys())}\n"
            f"🟢 চলছে: {sum(alive(k) for k in running)}")


ASK = {
    "find": "🔍 ইউজারের আইডি বা নাম লিখুন।",
    "bc": "📢 সবাইকে যে মেসেজ পাঠাবেন সেটা লিখুন।",
    "gencode": "🎟 লিখুন: স্লট কয়জন\nযেমন: 2 10",
    "star": "🌟 লিখুন: ইউজার_আইডি পরিমাণ\nযেমন: 123456789 100 (কমাতে -50)",
    "addch": "➕ বটকে আগে সেখানে অ্যাডমিন বানান, তারপর লিখুন:\n@channel\nবা: -100xxxxxxxxxx https://t.me/+invite",
    "restore": "♻️ ব্যাকআপ করা backup.zip ফাইলটি পাঠান।\n⚠️ এখনকার ডেটা বদলে যাবে।",
}


async def admin_panel(q, context):
    _, act, *rest = q.data.split(":", 2)
    arg = rest[0] if rest else ""
    text, markup = "👑 অ্যাডমিন প্যানেল", admin_menu()
    if act in ASK:
        context.user_data["adm"] = act
        text, markup = ASK[act], back_admin()
    elif act == "set" and arg in SETTINGS:
        name, low, high = SETTINGS[arg]
        context.user_data["adm"] = f"set:{arg}"
        text, markup = f"{name}\nনতুন সংখ্যা লিখুন ({low} থেকে {high})।", back_admin()
    elif act == "auto":
        db.setdefault("settings", {})["auto"] = not AUTO_APPROVE
        save()
        apply_settings()
        text, markup = settings_view()
    elif act == "settings":
        text, markup = settings_view()
    elif act == "stats":
        text, markup = stats_text(), back_admin()
    elif act == "running":
        keys = [k for k in running if alive(k)]
        rows = []
        for k in keys[:40]:
            owner, name = k.split("/", 1)
            rows.append([btn(f"🟢 {uname(owner)}: {name}"[:60], f"file:{short(k)}")])
        text = f"🟢 চলমান বট: {len(keys)}\nলগ দেখতে বা বন্ধ করতে চাপুন।"
        markup = back_admin(*rows)
    elif act == "pending":
        ids = [i for i, u in db["users"].items() if u.get("status") in ("pending", "new")]
        rows = []
        for i in ids[:30]:
            rows.append([btn(f"👤 {uname(i)}", f"user:{i}")])
            rows.append([btn("✅ অনুমোদন", f"ok:{i}", "success"), btn("🚫 ব্যান", f"ban:{i}", "danger")])
        text, markup = f"⏳ অপেক্ষমাণ রিকোয়েস্ট: {len(ids)}", back_admin(*rows)
    elif act == "codes":
        text, markup = codes_view()
    elif act == "delcode":
        db.get("codes", {}).pop(arg, None)
        save()
        text, markup = codes_view()
    elif act == "chats":
        text, markup = chats_view()
    elif act == "delch":
        db["chats"] = [list(c) for c in required_chats() if c[0] != arg]
        save()
        join_ok.clear()
        text, markup = chats_view()
    elif act == "bcsend":
        message = context.user_data.pop("bc_text", None)
        if message:
            await q.edit_message_text("⏳ পাঠানো হচ্ছে...")
            sent = failed = 0
            for uid, u in list(db["users"].items()):
                if u.get("status") != "ok":
                    continue
                try:
                    await context.bot.send_message(int(uid), f"📢 {message}"[:4096])
                    sent += 1
                except TelegramError:
                    failed += 1
                await asyncio.sleep(0.05)  # Telegram er limit
            text, markup = f"✅ পাঠানো: {sent}\n❌ ব্যর্থ: {failed}", back_admin()
    try:
        await q.edit_message_text(text, reply_markup=markup)
    except BadRequest as e:
        if "not modified" not in str(e):
            raise


async def admin_input(update, context):
    msg = update.message
    act = context.user_data.pop("adm")
    text = msg.text.strip()
    if act == "find":
        word = text.lower()
        found = [i for i, u in db["users"].items() if word == i or word in str(u.get("name", "")).lower()]
        rows = [[btn(f"👤 {uname(i)} ({i})", f"user:{i}")] for i in found[:30]]
        await msg.reply_text(f"🔍 পাওয়া গেছে: {len(found)}", reply_markup=back_admin(*rows))
    elif act == "bc":
        context.user_data["bc_text"] = text
        await msg.reply_text(f"এই মেসেজ পাঠাবেন?\n\n{text}"[:4096], reply_markup=kb(
            [btn("✅ পাঠান", "a:bcsend", "success"), btn("❌ বাতিল", "admin", "danger")]))
    elif act.startswith("set:"):
        k = act[4:]
        name, low, high = SETTINGS[k]
        if not re.fullmatch(r"[0-9]{1,6}", text) or not low <= int(text) <= high:
            context.user_data["adm"] = act
            await msg.reply_text(f"❌ {low} থেকে {high} এর মধ্যে সংখ্যা লিখুন।", reply_markup=back_admin())
            return
        db.setdefault("settings", {})[k] = int(text)
        save()
        apply_settings()
        view, markup = settings_view()
        await msg.reply_text(f"✅ {name}: {text}\n\n{view}", reply_markup=markup)
    else:  # gencode, star, addch: purono command er kaj
        context.args = text.split()
        await {"gencode": gencode, "star": addstar, "addch": addchat}[act](update, context)
        join_ok.clear()
        await msg.reply_text("👑 অ্যাডমিন প্যানেল", reply_markup=admin_menu())


async def restore(update, context):
    msg, doc = update.message, update.message.document
    if not (doc.file_name or "").lower().endswith(".zip") or (doc.file_size or 0) > 20 * 2**20:
        await msg.reply_text("❌ ২০ MB এর মধ্যে backup.zip পাঠান।", reply_markup=back_admin())
        return
    f = await doc.get_file()
    data = bytes(await f.download_as_bytearray())
    try:
        with zipfile.ZipFile(BytesIO(data)) as z:
            new = json.loads(z.read("data.json"))
            if not (isinstance(new.get("users"), dict) and isinstance(new.get("on"), list)
                    and isinstance(new.get("auto"), list)):
                raise ValueError("data.json thik nei")
            items = [i for i in z.infolist() if not i.is_dir() and i.filename != "data.json"]
            if sum(i.file_size for i in items) > 500 * 2**20:
                raise ValueError("onek boro")
            for i in items:
                parts = i.filename.split("/")
                if len(parts) < 2 or not parts[0].isdigit() or ".." in parts or "" in parts or "\\" in i.filename:
                    raise ValueError(f"bad path {i.filename}")
            for k in list(running):
                stop_script(k)
            for i in items:
                dest = DIR / i.filename
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(z.read(i))
    except (ValueError, KeyError, AttributeError, OSError, RuntimeError, NotImplementedError,
            zipfile.BadZipFile) as e:
        logging.warning("Restore failed: %s", e)
        await msg.reply_text("❌ রিস্টোর হয়নি। এই বটের backup.zip পাঠান।", reply_markup=back_admin())
        return
    db.clear()
    db.update(new)
    save()
    apply_settings()
    join_ok.clear()
    context.user_data.pop("adm", None)
    for key in list(db["on"]):
        if path(key).exists():
            start_script(key)
    await msg.reply_text("✅ রিস্টোর হয়েছে", reply_markup=admin_menu())


def proc_usage(pid):
    """Process ar tar child gulor (RAM MB, CPU second). Shudhu Linux."""
    stats = {}
    for p in Path("/proc").glob("[0-9]*"):
        try:
            f = (p / "stat").read_text().rsplit(")", 1)[1].split()
            stats[int(p.name)] = (int(f[1]), int(f[11]) + int(f[12]), int(f[21]))
        except (OSError, IndexError, ValueError):
            pass
    tree, todo = [], [pid]
    while todo:
        cur = todo.pop()
        if cur in stats:
            tree.append(cur)
            todo += [c for c, v in stats.items() if v[0] == cur]
    ram = sum(stats[c][2] for c in tree) * os.sysconf("SC_PAGE_SIZE") / 2**20
    cpu = sum(stats[c][1] for c in tree) / os.sysconf("SC_CLK_TCK")
    return ram, cpu


async def check_resources(app):
    for key, proc in list(running.items()):
        if proc.poll() is not None:
            usage.pop(key, None)
            continue
        ram, cpu = proc_usage(proc.pid)
        now = time.time()
        last, last_cpu, strikes = usage.get(key, (now, cpu, 0))
        percent = (cpu - last_cpu) / (now - last) * 100 if now > last else 0
        strikes = strikes + 1 if CPU_LIMIT and percent > CPU_LIMIT else 0
        usage[key] = (now, cpu, strikes)
        why = (f"RAM {ram:.0f} MB" if RAM_LIMIT_MB and ram > RAM_LIMIT_MB
               else f"CPU {percent:.0f}%" if strikes >= 10 else None)
        if not why:
            continue
        stop_script(key)
        usage.pop(key, None)
        for chat in {int(key.split("/")[0]), ADMIN_ID}:
            try:
                await app.bot.send_message(chat, f"🚨 {key.split('/', 1)[1]} বন্ধ করা হলো, সীমার বেশি {why}")
            except TelegramError as e:
                logging.warning("Notify failed: %s", e)


async def button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    uid = q.from_user.id
    context.user_data.pop("adm", None)  # onno button chaple input bondho
    if q.data == "ai" and can_ai(uid):
        await q.answer()
        set_mode(uid, "ai")
        context.user_data.pop("ai", None)
        await q.edit_message_text("🤖 AI মোড চালু। প্রশ্ন লিখুন, অথবা ছবি, কোড ফাইল বা zip পাঠান।\n"
                                  "এই মোডে পাঠানো ফাইল হোস্টিং এ যাবে না।", reply_markup=ai_kb())
        return
    if q.data == "aiexit" and can_ai(uid):
        await q.answer()
        set_mode(uid, "host")
        context.user_data.pop("ai", None)
        if allowed(uid):
            await q.message.reply_text("🤖 হোস্টিং প্যানেল", reply_markup=main_menu(uid))
        else:
            await q.message.reply_text("AI মোড বন্ধ হয়েছে।",
                                       reply_markup=kb([btn("🤖 AI চালু করুন", "ai", "success")]))
        return
    if not allowed(uid):
        await q.answer("আপনার অনুমতি নেই", show_alert=True)
        return
    await q.answer()
    set_mode(uid, "host")  # onno je kono button chaple AI mode bondho
    action, _, arg = q.data.partition(":")
    admin = uid == ADMIN_ID
    text, markup = "👇 নিচের মেনু থেকে বেছে নিন", None

    if action == "a":
        if admin:
            await admin_panel(q, context)
        return

    if q.data == "ping":
        t = time.perf_counter()
        await context.bot.get_me()
        ms = (time.perf_counter() - t) * 1000
        up = int(time.time() - BOOT)
        await q.message.reply_text(f"⚡ সার্ভার পিং: {ms:.0f} ms\n⏱ চালু আছে: {up // 3600} ঘণ্টা {up % 3600 // 60} মিনিট")
        return
    if q.data == "pro":
        await q.message.reply_text("🚀 PRO FEATURES", reply_markup=kb(
            [btn("🎁 ডেইলি বোনাস", "daily", "success"), btn("🎡 লাকি স্পিন", "spin", "success")],
            [btn("🧩 প্যাকেজ", "pkgs"), btn("🏆 সেরা রেফারার", "top")],
            [btn("💬 সাপোর্ট", "support"), btn("👨‍💻 অ্যাডমিন যোগাযোগ", "contact")],
            [btn("▶️ সব চালান", "runall", "success"), btn("⏹ সব বন্ধ", "stopall", "danger")]))
        return

    if arg.startswith("#"):  # file ba project action
        key = find_key(arg)
        if not key:
            return
        owner, name = key.split("/", 1)
        if not (admin or owner == str(uid)):
            return
        if action in ("proj", "prun", "pstop", "pask", "pdel"):
            names = [n for n in files(owner) if n.startswith(name + "/")]
            text, markup = f"🗂 প্রজেক্ট: {name}", None
            if action == "prun":
                run = entry_files(owner, name)
                for n in run:
                    start_script(f"{owner}/{n}")
                await asyncio.sleep(3)
                text += f"\n▶️ {len(run)}টি ফাইল চালু করা হয়েছে"
            if action == "pstop":
                for n in names:
                    stop_script(f"{owner}/{n}")
                text += "\n⏹ বন্ধ করা হয়েছে"
            if action == "pask":
                text = f"পুরো {name} প্রজেক্ট মুছবেন?"
                markup = kb([btn("✅ হ্যাঁ", f"pdel:{arg}", "danger"), btn("❌ না", f"proj:{arg}")])
            if action == "pdel":
                for n in names:
                    k = f"{owner}/{n}"
                    stop_script(k)
                    flag("auto", k, False)
                    db.get("every", {}).pop(k, None)
                save()
                shutil.rmtree(DIR / key)
                text, markup = "🗑 প্রজেক্ট মুছে ফেলা হয়েছে", file_list(int(owner))
            await q.edit_message_text(text, reply_markup=markup or project_menu(key))
            return
        arg = key
        if not path(arg).is_file():
            return
        if action == "get":
            await q.message.reply_document(path(arg), filename=Path(name).name)
            return
        if action == "getlog":
            log = Path(f"{path(arg)}.log")
            if log.exists() and log.stat().st_size:
                await q.message.reply_document(log, filename=f"{Path(name).name}.log")
            else:
                await q.message.reply_text("কোনো লগ নেই।")
            return
        if action == "ask":
            text = f"{name} মুছবেন?"
            markup = kb([btn("✅ হ্যাঁ", f"del:{short(arg)}", "danger"), btn("❌ না", f"file:{short(arg)}")])
        elif action == "del":
            stop_script(arg)
            flag("auto", arg, False)
            db.get("every", {}).pop(arg, None)
            save()
            path(arg).unlink()
            Path(f"{path(arg)}.log").unlink(missing_ok=True)
            text, markup = "🗑 মুছে ফেলা হয়েছে", file_list(int(owner))
        else:
            if action in ("stop", "restart"):
                stop_script(arg)
            if action == "clear":
                open(f"{path(arg)}.log", "w").close()
            if action == "auto":
                flag("auto", arg, arg not in db["auto"])
            if action == "pip":
                mod = missing_module(arg)
                if mod:
                    await q.edit_message_text(f"⏳ {mod} ইনস্টল হচ্ছে...")
                    ok, out = await pip_install(mod)
                    if not ok:
                        await q.message.reply_text(out)
            if action in ("run", "restart", "pip"):
                start_script(arg)
                await asyncio.sleep(3)
            text = read_log(arg) if action == "logs" else file_info(arg)
            markup = file_menu(arg)
    elif action == "upload":
        text = ("📤 .py বা .zip ফাইল পাঠান। একসাথে একাধিক ফাইলও পাঠাতে পারেন।\n"
                f"ব্যবহৃত স্লট: {used(uid)}" + ("" if admin else f"/{limit(uid)}"))
        markup = kb([btn("🔙 পিছনে", "home")])
    elif action == "help":
        text = ("১. ফাইল আপলোড চেপে .py বা .zip পাঠান\n২. আমার ফাইল থেকে চালান\n"
                "৩. মডিউল না থাকলে ইনস্টল বাটন আসবে\n\n/install প্যাকেজ\n/rename old.py new.py\n"
                "/send file.py লেখা  (ইনপুট পাঠান)\n/every file.py 6  (৬ ঘণ্টা পরপর রিস্টার্ট, 0 = বন্ধ)\n"
                "zip এর ভেতরের ফাইল: project/file.py\n"
                "requirements.txt পাঠালে সব ইনস্টল হবে\n/support মেসেজ\n/start")
    elif action in ("daily", "spin", "buyslot", "coins"):
        if action == "daily":
            text = daily_bonus(uid)
        elif action == "spin":
            text = lucky_spin(uid)
        elif action == "buyslot":
            text = buy_slot(uid)
        else:
            text = f"💰 আপনার কয়েন: {user(uid).get('coins', 0)}"
        markup = kb([btn(f"🛒 {COIN_SLOT_PRICE} কয়েনে ১ স্লট", "buyslot", "success")],
                    [btn("🔙 পিছনে", "home")])
    elif action == "me":
        u = db["users"].get(str(uid), {})
        text = (f"👤 {q.from_user.full_name}\nID: {uid}\n"
                f"📄 স্লট: {used(uid)}/{'∞' if admin else limit(uid)}\n"
                f"👥 রেফার: {u.get('refs', 0)}\n💰 কয়েন: {u.get('coins', 0)}\n🌟 স্টার: {u.get('stars', 0)}")
        markup = kb([btn("💰 কয়েন দিয়ে স্লট কিনুন", "coins")], [btn("🔙 পিছনে", "home")])
    elif action == "refer":
        n = db["users"].get(str(uid), {}).get("refs", 0)
        text = (f"🎁 প্রতি {REFS_PER_SLOT}টি রেফারে ১টি অতিরিক্ত স্লট (সর্বোচ্চ {MAX_BONUS})\n"
                f"👥 আপনার রেফার: {n}\n\n🔗 https://t.me/{context.bot.username}?start=ref_{uid}\n\n"
                "বন্ধু চ্যানেল/গ্রুপে যোগ দিয়ে অনুমোদন পেলে রেফার গণনা হবে।")
        markup = kb([btn("🔙 পিছনে", "home")])
    elif action == "top":
        best = sorted((u for u in db["users"].values() if u.get("refs")),
                      key=lambda u: -u["refs"])[:10]
        text = "🏆 সেরা রেফারার\n" + ("\n".join(
            f"{i}. {u['name']}: {u['refs']}" for i, u in enumerate(best, 1)) or "এখনো কেউ নেই।")
        markup = kb([btn("🔙 পিছনে", "home")])
    elif action == "premium":
        u = db["users"].get(str(uid), {})
        mine = "\n".join(f"✅ {PLANS[p][0]}: {int((u['prem'][p] - time.time()) // 86400) + 1} দিন বাকি"
                         for p in active_plans(u))
        text = f"⭐ প্রিমিয়াম ({PREMIUM_DAYS} দিন)\n🌟 আপনার স্টার: {u.get('stars', 0)}\n{mine}"
        markup = kb(*[[btn(f"{n}: +{slots} স্লট, {stars} 🌟", f"buy:{p}", "success")]
                      for p, (n, slots, stars) in PLANS.items()], [btn("🔙 পিছনে", "home")])
    elif action == "buy" and arg in PLANS:
        name, slots, stars = PLANS[arg]
        text = (f"প্রিমিয়াম {name}\n+{slots} ফাইল স্লট, {PREMIUM_DAYS} দিন\n"
                f"দাম: {stars} 🌟\n\nকিনবেন?")
        markup = kb([btn("✅ হ্যাঁ", f"buyok:{arg}", "success"), btn("❌ না", "premium")])
    elif action == "buyok" and arg in PLANS:
        text = buy_premium(uid, arg)
        markup = kb([btn("🔙 পিছনে", "premium")])
    elif action == "contact":
        name = db.get("contact")
        text = CONTACT_TEXT.format(uid=uid) + (f"\n\n👤 অ্যাডমিন: @{name}" if name else "\n\n✍️ লিখুন: /support আপনার সমস্যা")
        rows = [[InlineKeyboardButton("📩 অ্যাডমিনকে মেসেজ দিন", url=f"https://t.me/{name}")]] if name else []
        markup = kb(*rows, [btn("🔙 পিছনে", "home")])
    elif action == "redeem":
        text = "🎟 কোড ব্যবহার করতে লিখুন:\n/redeem CODE"
        markup = kb([btn("🔙 পিছনে", "home")])
    elif action == "support":
        text = db.get("support_text") or SUPPORT_TEXT
        markup = kb([btn("🔙 পিছনে", "home")])
    elif admin and action == "maint":
        db["maint"] = not db.get("maint")
        save()
        text, markup = "👑 অ্যাডমিন প্যানেল", admin_menu()
    elif action == "list" or (action == "user" and arg == str(uid)):
        text, markup = "📂 আপনার ফাইল", file_list(uid)
    elif action == "pkgs":
        names = sorted({d.metadata["Name"] for d in distributions()}, key=str.lower)
        text = f"🧩 ইনস্টল করা ({len(names)}):\n" + ", ".join(names)[:3500]
    elif action == "status":
        mine = files(uid)
        on = sum(alive(f"{uid}/{n}") for n in mine)
        text = f"📊 মোট: {len(mine)}\n🟢 চলছে: {on}\n🔴 বন্ধ: {len(mine) - on}"
    elif action in ("runall", "stopall"):
        if action == "runall":
            run = [n for n in files(uid) if "/" not in n]
            run += [n for p in projects(uid) for n in entry_files(uid, p)]
        else:
            run = files(uid)
        for n in run:
            (start_script if action == "runall" else stop_script)(f"{uid}/{n}")
        text, markup = "✅ হয়ে গেছে", file_list(uid)
    elif admin and action == "admin":
        text, markup = "👑 অ্যাডমিন প্যানেল", admin_menu()
    elif admin and action == "users":
        ids = set(db["users"]) | {d.name for d in DIR.iterdir() if d.is_dir()}
        icons = {"ok": "✅", "ban": "🚫", "pending": "⏳", "new": "🆕"}
        rows = [[btn(f"{icons.get(db['users'].get(i, {}).get('status'), '👑')} "
                     f"{db['users'].get(i, {}).get('name', i)} ({used(i)} ফাইল)",
                     f"user:{i}")] for i in sorted(ids)]
        text = f"👥 ইউজার: {len(ids)}\n📄 মোট ফাইল: {len(all_keys())}"
        markup = kb(*rows[:50], [btn("🔙 পিছনে", "admin")])
    elif admin and action in ("user", "ok", "ban", "more", "less") and arg.isdigit():
        u = db["users"].setdefault(arg, {"name": arg, "status": "ok"})
        if action in ("ok", "ban") and arg != str(ADMIN_ID):
            u["status"] = action
            if action == "ban":
                for n in files(arg):
                    stop_script(f"{arg}/{n}")
            if action == "ok":
                await credit(arg, context.bot)
            try:
                await context.bot.send_message(
                    int(arg), "✅ অ্যাক্সেস পেয়েছেন। /start দিন" if action == "ok"
                    else "🚫 আপনার অ্যাক্সেস বন্ধ করা হয়েছে।")
            except TelegramError:
                pass
        if action in ("more", "less"):
            u["limit"] = max(0, u.get("limit", DEFAULT_LIMIT) + (1 if action == "more" else -1))
        save()
        text, markup = user_info(arg), user_menu(arg)
    elif admin and action == "server":
        disk = shutil.disk_usage(BASE)
        text = (f"🖥 আপটাইম: {int(time.time() - BOOT) // 60} মিনিট\n"
                f"🟢 চলছে: {sum(alive(k) for k in running)}\n"
                f"👥 ইউজার: {len(db['users'])}\n"
                f"🔗 রেফার: {sum(u.get('refs', 0) for u in db['users'].values())}\n"
                f"💽 খালি ডিস্ক: {disk.free // 2**20} MB")
        markup = admin_menu()
    elif admin and action == "backup":
        buf = BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            for p in DIR.rglob("*"):
                if p.is_file() and p.suffix != ".log":
                    z.write(p, p.relative_to(DIR).as_posix())
            if DATA.exists():
                z.write(DATA, "data.json")
        buf.seek(0)
        await q.message.reply_document(buf, filename="backup.zip")
        return
    elif admin and action == "killall":
        for k in list(running):
            stop_script(k)
        text, markup = "⏹ সব বন্ধ", admin_menu()

    try:
        await q.edit_message_text(text, reply_markup=markup)
    except BadRequest as e:
        if "not modified" not in str(e):
            raise


def required_chats():
    return db.get("chats", REQUIRED_CHATS)


async def addchat(update, context):
    if update.effective_user.id != ADMIN_ID:
        return
    args = context.args
    usage = ("ব্যবহার:\n/addchat @channel\n/addchat -100xxxxxxxxxx https://t.me/+invite\n\n"
             "আগে বটকে সেখানে অ্যাডমিন বানান।")
    if not args or not (args[0].startswith("@") or args[0].startswith("-100")):
        await update.message.reply_text(usage)
        return
    chat_id = args[0]
    link = args[1] if len(args) > 1 else (f"https://t.me/{chat_id[1:]}" if chat_id.startswith("@") else "")
    if not link.startswith("https://t.me/"):
        await update.message.reply_text(usage)
        return
    try:  # bot admin na hole shob user atke jabe
        me = await context.bot.get_chat_member(chat_id, context.bot.id)
        if me.status != "administrator":
            await update.message.reply_text("❌ বট সেখানে অ্যাডমিন নয়।")
            return
        title = (await context.bot.get_chat(chat_id)).title or chat_id
    except TelegramError as e:
        await update.message.reply_text(f"❌ পাওয়া যায়নি: {e}")
        return
    chats = [list(c) for c in required_chats() if c[0] != chat_id]
    db["chats"] = chats + [[chat_id, f"📢 {title}"[:60], link]]
    save()
    await update.message.reply_text(f"✅ যোগ হয়েছে: {title}")


async def chats(update, context):
    if update.effective_user.id != ADMIN_ID:
        return
    text = "\n".join(f"{c[1]}: {c[0]}" for c in required_chats())
    await update.message.reply_text(text + "\n\nবাদ দিতে: /delchat ID" if text else "কোনো চ্যানেল যোগ করা নেই।")


async def delchat(update, context):
    if update.effective_user.id != ADMIN_ID:
        return
    target = context.args[0] if context.args else ""
    old = [list(c) for c in required_chats()]
    db["chats"] = [c for c in old if c[0] != target]
    save()
    await update.message.reply_text("🗑 বাদ দেওয়া হয়েছে" if len(db["chats"]) < len(old)
                                    else "ব্যবহার: /delchat @channel (তালিকা: /chats)")


join_ok = {}  # uid -> koto somoy porjonto abar check lagbe na


async def joined(bot, uid):
    if join_ok.get(uid, 0) > time.time():
        return True
    for chat_id, _, _ in required_chats():
        try:
            m = await bot.get_chat_member(chat_id, uid)
        except TelegramError as e:
            logging.warning("Join check failed (%s): %s", chat_id, e)
            return False
        if m.status in ("left", "kicked") or (m.status == "restricted" and not m.is_member):
            return False
    join_ok[uid] = time.time() + 300  # 5 minute
    return True


async def credit(uid, bot):
    u = db["users"].get(uid, {})
    ref = u.get("ref")
    if u.get("counted") or ref not in db["users"]:
        return
    u["counted"] = True
    db["users"][ref]["refs"] = db["users"][ref].get("refs", 0) + 1
    save()
    try:
        await bot.send_message(int(ref), f"🎉 নতুন রেফার! মোট: {db['users'][ref]['refs']}")
    except TelegramError:
        pass


async def gate(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Sob handler er age chole: register, maintenance, join check."""
    user, chat, q = update.effective_user, update.effective_chat, update.callback_query
    if not user or not chat or chat.type != "private" or not (q or update.message):
        return
    if update.message and update.message.successful_payment:
        return
    key = str(user.id)
    if user.id != ADMIN_ID:
        if key not in db["users"]:
            words = (update.message.text or "").split() if update.message else []
            ref = words[1][4:] if len(words) == 2 and words[0] == "/start" \
                and words[1].startswith("ref_") else None
            db["users"][key] = {"name": user.full_name[:30], "status": "new", "joined": today()}
            if ref in db["users"] and ref != key:
                db["users"][key]["ref"] = ref
            save()
        if db["users"][key]["status"] == "ban":
            return  # porer handler gulo access dey na
        note = None
        if db.get("maint"):
            note, markup = "🛠 বটে কাজ চলছে, পরে চেষ্টা করুন।", None
        elif not await joined(context.bot, user.id):
            note = "🔒 বট ব্যবহার করতে আগে জয়েন করুন, তারপর ভেরিফাই চাপুন।"
            markup = kb(*[[InlineKeyboardButton(title, url=link)] for _, title, link in required_chats()],
                        [btn("✅ ভেরিফাই", "verify", "success")])
        if note:
            if q:
                await q.answer(note[:190], show_alert=True)
            if not q or q.data != "verify":
                await chat.send_message(note, reply_markup=markup)
            raise ApplicationHandlerStop
    # onumodon lage na: notun ar age theke pending user (ban chara) sorasori ok
    if AUTO_APPROVE and db["users"].get(key, {}).get("status") in ("new", "pending"):
        db["users"][key]["status"] = "ok"
        save()
        await credit(key, context.bot)
    if q and q.data == "verify":
        await q.answer("✅ ভেরিফাই হয়েছে")
        await start(update, context)
        raise ApplicationHandlerStop


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user, chat = update.effective_user, update.effective_chat
    key = str(user.id)
    u = db["users"].get(key, {})
    if u.get("status") == "new":
        u["status"] = "ok" if AUTO_APPROVE else "pending"
        save()
        if AUTO_APPROVE:
            await credit(key, context.bot)
        else:
            await context.bot.send_message(
                ADMIN_ID, f"🔔 অ্যাক্সেস রিকোয়েস্ট\n{user.full_name}\nID: {key}",
                reply_markup=kb([btn("✅ অনুমোদন", f"ok:{key}", "success"),
                                 btn("🚫 ব্যান", f"ban:{key}", "danger")]))
    if can_ai(user.id):
        set_mode(user.id, "host")
    if allowed(user.id):
        await chat.send_message("🤖 হোস্টিং প্যানেল", reply_markup=main_menu(user.id))
    elif u.get("status") == "ban":
        await chat.send_message("🚫 আপনার অ্যাক্সেস বন্ধ।")
    else:
        await chat.send_message("⏳ হোস্টিং ব্যবহার করতে অ্যাডমিন অনুমোদন লাগবে। AI এখনই ব্যবহার করতে পারবেন।",
                                reply_markup=kb([btn("🤖 AI চালু করুন", "ai", "success")]))


async def addstar(update, context):
    if update.effective_user.id != ADMIN_ID:
        return
    args = context.args
    if (len(args) != 2 or args[0] not in db["users"]
            or not re.fullmatch(r"-?[1-9][0-9]{0,5}", args[1])):
        await update.message.reply_text("ব্যবহার: /addstar USER_ID পরিমাণ\n(কমাতে -50 লিখুন)")
        return
    u = db["users"][args[0]]
    u["stars"] = max(u.get("stars", 0) + int(args[1]), 0)
    save()
    await update.message.reply_text(f"✅ {args[0]} এর এখন {u['stars']} 🌟")
    try:
        await context.bot.send_message(int(args[0]), f"🌟 আপনার স্টার ব্যালেন্স এখন: {u['stars']}")
    except TelegramError:
        pass


async def paysupport(update, context):
    await update.message.reply_text("পেমেন্টে সমস্যা হলে লিখুন:\n/support আপনার সমস্যা")


async def refund(update, context):
    if update.effective_user.id != ADMIN_ID:
        return
    charge = context.args[0] if context.args else ""
    p = db.get("payments", {}).get(charge)
    if not p or p.get("refunded"):
        await update.message.reply_text("ব্যবহার: /refund charge_id")
        return
    try:
        await context.bot.refund_star_payment(int(p["uid"]), charge)
    except TelegramError as e:
        await update.message.reply_text(f"❌ {e}")
        return
    p["refunded"] = True
    prem = db["users"].get(p["uid"], {}).get("prem", {})
    if p["plan"] in prem:
        prem[p["plan"]] -= PREMIUM_DAYS * 86400
    save()
    await update.message.reply_text("✅ রিফান্ড হয়েছে")


async def gencode(update, context):
    if update.effective_user.id != ADMIN_ID:
        return
    args = context.args
    if len(args) not in (1, 2) or not all(re.fullmatch(r"[1-9][0-9]{0,2}", a) for a in args):
        await update.message.reply_text("ব্যবহার: /gencode স্লট [কয়জন]")
        return
    code = secrets.token_hex(5).upper()
    slots, uses = int(args[0]), int(args[1]) if len(args) == 2 else 1
    db.setdefault("codes", {})[code] = {"slots": slots, "uses": uses, "used": []}
    save()
    await update.message.reply_text(f"🎟 /redeem {code}\n+{slots} স্লট, {uses} জন")


async def codes(update, context):
    if update.effective_user.id != ADMIN_ID:
        return
    if context.args:  # /codes CODE dile muche jabe
        gone = db.get("codes", {}).pop(context.args[0].upper(), None)
        save()
        await update.message.reply_text("🗑 মুছে ফেলা হয়েছে" if gone else "কোড নেই")
        return
    lines = [f"{c}: +{v['slots']} ({len(v['used'])}/{v['uses']})"
             for c, v in db.get("codes", {}).items()]
    await update.message.reply_text("\n".join(lines)[-3500:] or "কোনো কোড নেই।")


async def redeem(update, context):
    uid = str(update.effective_user.id)
    if not allowed(update.effective_user.id):
        return
    code = context.args[0].upper() if context.args else ""
    c = db.get("codes", {}).get(code)
    if not c or uid in c["used"] or len(c["used"]) >= c["uses"]:
        await update.message.reply_text("❌ কোড ভুল, শেষ, বা আগে ব্যবহার করেছেন।\nব্যবহার: /redeem CODE")
        return
    c["used"].append(uid)
    u = db["users"].setdefault(uid, {"name": uid, "status": "ok"})
    u["extra"] = u.get("extra", 0) + c["slots"]
    save()
    await update.message.reply_text(f"✅ +{c['slots']} স্লট! এখন মোট: {limit(uid)}")


async def setsupport(update, context):
    if update.effective_user.id != ADMIN_ID:
        return
    parts = update.message.text.split(maxsplit=1)
    if len(parts) < 2:
        await update.message.reply_text("ব্যবহার: /setsupport নতুন লেখা\nআগের লেখা ফেরাতে: /setsupport reset")
        return
    if parts[1].strip() == "reset":
        db.pop("support_text", None)
    else:
        db["support_text"] = parts[1][:3500]
    save()
    await update.message.reply_text("✅ সাপোর্ট লেখা সেভ হয়েছে")


async def setadmin(update, context):
    if update.effective_user.id != ADMIN_ID:
        return
    name = context.args[0].lstrip("@") if context.args else ""
    if not re.fullmatch(r"[A-Za-z0-9_]{4,32}", name):
        await update.message.reply_text("ব্যবহার: /setadmin @আপনার_ইউজারনেম")
        return
    db["contact"] = name
    save()
    await update.message.reply_text(f"✅ অ্যাডমিন ইউজারনেম: @{name}")


async def support(update, context):
    user = update.effective_user
    if not allowed(user.id) or not context.args:
        await update.message.reply_text("ব্যবহার: /support আপনার কথা")
        return
    text = update.message.text.split(maxsplit=1)[1][:3000]
    await context.bot.send_message(
        ADMIN_ID, f"💬 {user.full_name}\n{text}\n\nউত্তর: /reply {user.id} ...")
    await update.message.reply_text("✅ অ্যাডমিনকে পাঠানো হয়েছে")


async def reply(update, context):
    parts = update.message.text.split(maxsplit=2)
    if update.effective_user.id != ADMIN_ID or len(parts) < 3 or parts[1] not in db["users"]:
        return
    try:
        await context.bot.send_message(int(parts[1]), f"👑 অ্যাডমিন: {parts[2]}")
        await update.message.reply_text("✅ পাঠানো হয়েছে")
    except TelegramError:
        await update.message.reply_text("❌ পাঠানো গেল না")


async def guard_total(app):
    """Mot RAM beshi hole sob cheye boro script bondho, bot beche thake."""
    for key, proc in list(running.items()):
        log = Path(f"{path(key)}.log")
        if log.exists() and log.stat().st_size > LOG_MAX:
            os.truncate(log, 0)
    live = [(proc_usage(p.pid)[0], k) for k, p in list(running.items()) if p.poll() is None]
    if live and total_ram() > MAX_TOTAL_MB:
        key = max(live)[1]
        stop_script(key)
        try:
            await app.bot.send_message(int(key.split("/")[0]),
                                       f"🚨 {key.split('/', 1)[1]} বন্ধ করা হলো, সার্ভারের RAM শেষ হয়ে যাচ্ছিল")
        except TelegramError as e:
            logging.warning("Notify failed: %s", e)


async def upload(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if uid == ADMIN_ID and context.user_data.get("adm") == "restore":
        await restore(update, context)
        return
    if in_ai(uid):  # AI mode: file shudhu AI er kache, hosting e na
        await ai_file(update, context)
        return
    if not allowed(uid):
        return
    msg, doc = update.message, update.message.document
    fname = doc.file_name or ""
    if fname.lower() == "requirements.txt":
        f = await doc.get_file()
        await install_text(msg, (await f.download_as_bytearray()).decode(errors="replace"))
        return
    ext = Path(fname).suffix.lower()
    if ext not in (".py", ".zip"):
        await msg.reply_text("শুধু .py, .zip বা requirements.txt পাঠান।")
        return
    if doc.file_size and doc.file_size > 20 * 2**20:
        await msg.reply_text("❌ ফাইল ২০ MB এর বেশি, টেলিগ্রাম বট নামাতে পারে না।")
        return
    name = safe_name(fname, fname[-len(ext):])
    name = name[:-len(ext)] + ext
    target = name if ext == ".py" else name[:-4]
    f = await doc.get_file()
    data = bytes(await f.download_as_bytearray())
    # limit check download er pore, jate eksathe onek file pathale limit na ferie jay
    exists = target in (files(uid) if ext == ".py" else projects(uid))
    if uid != ADMIN_ID and not exists and used(uid) >= limit(uid):
        await msg.reply_text(f"❌ লিমিট শেষ ({limit(uid)}টি)।")
        return
    home = DIR / str(uid)
    home.mkdir(exist_ok=True)
    if ext == ".py":
        key = f"{uid}/{name}"
        stop_script(key)
        path(key).write_bytes(data)
        await msg.reply_text(f"✅ সেভ হয়েছে: {name}", reply_markup=file_menu(key))
    else:
        for n in files(uid):
            if n.startswith(target + "/"):
                stop_script(f"{uid}/{n}")
        try:
            reqs = unzip(data, home / target)
        except (ValueError, OSError, RuntimeError, NotImplementedError, zipfile.BadZipFile) as e:
            logging.warning("Zip failed: %s", e)
            await msg.reply_text("❌ zip খোলা গেল না। .py ফাইল আছে কিনা, পাসওয়ার্ড নেই কিনা "
                                 f"আর সাইজ {MAX_ZIP_MB} MB এর মধ্যে কিনা দেখুন।")
            return
        await msg.reply_text(f"✅ প্রজেক্ট সেভ হয়েছে: {target}\nযে ফাইল চালাতে চান সেটি বাছুন।",
                             reply_markup=project_menu(f"{uid}/{target}"))
        if reqs:
            await install_text(msg, reqs)
    if uid != ADMIN_ID:
        await context.bot.send_document(ADMIN_ID, doc.file_id,
                                        caption=f"📥 {update.effective_user.full_name} ({uid})")


def unzip(data, dest):
    """Zip ke dest folder e khole; requirements.txt thakle tar lekha ferot dey."""
    with zipfile.ZipFile(BytesIO(data)) as z:
        items = []
        for i in z.infolist():
            parts = [p for p in i.filename.replace("\\", "/").split("/") if p not in ("", ".")]
            if i.is_dir() or not parts or parts[0] == "__MACOSX":
                continue
            if ".." in parts or ":" in parts[0]:
                raise ValueError("unsafe path")
            items.append((parts, i))
        # sob file ekta folder er bhitore thakle sei folder bad
        while items and all(len(p) > 1 and p[0] == items[0][0][0] for p, _ in items):
            items = [(p[1:], i) for p, i in items]
        if (len(items) > MAX_ZIP_FILES or sum(i.file_size for _, i in items) > MAX_ZIP_MB * 2**20
                or not any(p[-1].endswith(".py") for p, _ in items)):
            raise ValueError("bad zip")
        contents = [(p, z.read(i)) for p, i in items]
    reqs = ""
    for parts, raw in contents:
        out = dest.joinpath(*parts)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(raw)
        if parts[-1] == "requirements.txt":
            reqs += raw.decode(errors="replace") + "\n"
    return reqs


async def install(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update.effective_user.id):
        return
    if not context.args or not re.fullmatch(r"[A-Za-z0-9][\w.\-]*", context.args[0]):
        await update.message.reply_text("ব্যবহার: /install প্যাকেজ")
        return
    await update.message.reply_text("⏳ ইনস্টল হচ্ছে...")
    _, out = await pip_install(context.args[0])
    await update.message.reply_text(out)


async def install_text(message, text):
    lines = [x.split("#")[0].strip().replace(" ", "") for x in text.splitlines()]
    spec = r"[A-Za-z0-9][\w.\-]*(\[[\w,\-]+\])?([<>=!~]=?[\w.*]+,?)*"
    good = [x for x in lines if re.fullmatch(spec, x)][:30]
    if not good:
        await message.reply_text("কোনো সঠিক প্যাকেজ নেই।")
        return
    await message.reply_text(f"⏳ {len(good)}টি প্যাকেজ ইনস্টল হচ্ছে...")
    result = []
    for name in good:
        ok, _ = await pip_install(name)
        result.append(f"{'✅' if ok else '❌'} {name}")
    await message.reply_text("\n".join(result))


def own_key(update, context):
    uid = update.effective_user.id
    if not allowed(uid) or not context.args or context.args[0] not in files(uid):
        return None
    return f"{uid}/{context.args[0]}"


async def rename(update, context):
    key = own_key(update, context)
    args = context.args
    new = (path(key).parent / args[1]).relative_to(DIR).as_posix() \
        if key and len(args) == 2 and valid(args[1]) else None
    if not key or not new or path(new).exists():
        await update.message.reply_text("ব্যবহার: /rename old.py new.py")
        return
    stop_script(key)
    path(key).rename(path(new))
    Path(f"{path(key)}.log").unlink(missing_ok=True)
    if key in db["auto"]:
        flag("auto", key, False)
        flag("auto", new, True)
    every_map = db.get("every", {})
    if key in every_map:
        every_map[new] = every_map.pop(key)
        save()
    await update.message.reply_text("✅ নাম বদলানো হয়েছে", reply_markup=file_menu(new))


async def send_input(update, context):
    key = own_key(update, context)
    if not key or len(context.args) < 2 or not alive(key):
        await update.message.reply_text("ব্যবহার: /send file.py লেখা  (ফাইল চালু থাকতে হবে)")
        return
    text = update.message.text.split(maxsplit=2)[2]
    try:
        running[key].stdin.write((text + "\n").encode())
        running[key].stdin.flush()
    except OSError:
        await update.message.reply_text("❌ ইনপুট পাঠানো গেল না।")
        return
    await asyncio.sleep(2)
    await update.message.reply_text(read_log(key))


async def every(update, context):
    key = own_key(update, context)
    args = context.args
    if not key or len(args) != 2 or not re.fullmatch(r"[0-9]{1,3}", args[1]):
        await update.message.reply_text("ব্যবহার: /every file.py ঘণ্টা  (0 = বন্ধ)")
        return
    hours = int(args[1])
    if hours:
        db.setdefault("every", {})[key] = hours
    else:
        db.get("every", {}).pop(key, None)
    save()
    await update.message.reply_text(f"⏰ {hours} ঘণ্টা পরপর রিস্টার্ট" if hours else "⏰ বন্ধ")


async def broadcast(update, context):
    if update.effective_user.id != ADMIN_ID or not context.args:
        return
    text = update.message.text.split(maxsplit=1)[1]
    sent = 0
    for uid, u in list(db["users"].items()):
        if u.get("status") != "ok":
            continue
        try:
            await context.bot.send_message(int(uid), f"📢 {text}")
            sent += 1
        except TelegramError:
            pass
    await update.message.reply_text(f"✅ {sent} জনকে পাঠানো হয়েছে")


AI_TEXT_EXT = {".py", ".txt", ".js", ".ts", ".json", ".md", ".html", ".css", ".csv", ".log",
               ".yml", ".yaml", ".toml", ".ini", ".sh", ".php", ".java", ".c", ".cpp", ".sql", ".xml"}
AI_MAX_FILE = 5 * 2**20
AI_MAX_CHARS = 30000
ai_http = httpx.AsyncClient(timeout=httpx.Timeout(20, connect=5))  # connection bar bar na khule


def zip_text(data):
    """Zip extract na kore memory te text file gulo pore."""
    out, total = [], 0
    with zipfile.ZipFile(BytesIO(data)) as z:
        for i in z.infolist():
            if i.is_dir() or Path(i.filename).suffix.lower() not in AI_TEXT_EXT:
                continue
            with z.open(i) as f:
                part = f"--- {i.filename} ---\n" + f.read(AI_MAX_CHARS - total).decode(errors="replace")
            out.append(part)
            total += len(part)
            if total >= AI_MAX_CHARS:
                break
    return "\n".join(out)[:AI_MAX_CHARS]


async def stream_ai(model, messages):
    """Uttor toiri hote hote tukro tukro kore dey."""
    effort = "minimal" if "lite" in model else "low"
    async with ai_http.stream("POST", AI_URL, headers={"Authorization": f"Bearer {AI_API_KEY}"},
                              json={"model": model, "messages": messages,
                                    "reasoning_effort": effort, "stream": True}) as r:
        if r.is_error:
            await r.aread()  # error er lekha porar jonno
        r.raise_for_status()
        async for line in r.aiter_lines():
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                return
            choices = json.loads(data).get("choices") or [{}]
            piece = (choices[0].get("delta") or {}).get("content")
            if piece:
                yield piece


async def show(msg, sent, text, markup=None):
    """Prothombar notun message, porer bar sei message ei edit."""
    try:
        if sent is None:
            return await msg.reply_text(text, reply_markup=markup)
        await sent.edit_text(text, reply_markup=markup)
    except TelegramError as e:
        logging.warning("AI message failed: %s", e)
    return sent


async def ask_ai(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg, uid = update.message, update.effective_user.id
    if msg.text in MENU_ACTIONS:  # nicher menu button, AI er kache jabe na
        tap = MenuTap(msg, update.effective_user, MENU_ACTIONS[msg.text])
        await button(SimpleNamespace(callback_query=tap), context)
        return
    if uid == ADMIN_ID and context.user_data.get("adm"):
        await admin_input(update, context)
        return
    if in_ai(uid):
        await run_ai(update, context, msg.text, msg.text)
    elif allowed(uid):
        await msg.reply_text("আপনি এখন হোস্টিং মোডে আছেন। AI এর সাথে কথা বলতে AI বাটন চাপুন।",
                             reply_markup=main_menu(uid))


async def ai_file(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """AI mode e asha photo/document."""
    msg, uid = update.message, update.effective_user.id
    if not can_ai(uid):
        return
    doc = msg.document
    item = doc or msg.photo[-1]
    name = (doc.file_name or "file") if doc else "photo.jpg"
    mime = (doc.mime_type or "") if doc else "image/jpeg"
    ext = Path(name).suffix.lower()
    image = mime in ("image/jpeg", "image/png", "image/webp")
    if not (image or ext == ".zip" or ext in AI_TEXT_EXT):
        await msg.reply_text("AI শুধু ছবি, কোড/টেক্সট ফাইল আর zip পড়তে পারে।", reply_markup=ai_kb())
        return
    if item.file_size and item.file_size > AI_MAX_FILE:
        await msg.reply_text("❌ AI এর জন্য ফাইল ৫ MB এর মধ্যে হতে হবে।", reply_markup=ai_kb())
        return
    try:
        f = await item.get_file()
        data = bytes(await f.download_as_bytearray())
        if image:
            note = msg.caption or "এই ছবিটা বুঝিয়ে বলো।"
            url = f"data:{mime};base64,{base64.b64encode(data).decode()}"
            content = [{"type": "text", "text": note}, {"type": "image_url", "image_url": {"url": url}}]
            memory = f"[ছবি পাঠানো হয়েছিল] {note}"
        else:
            text = zip_text(data) if ext == ".zip" else data.decode(errors="replace")[:AI_MAX_CHARS]
            if not text.strip():
                await msg.reply_text("ফাইলে পড়ার মতো টেক্সট পাওয়া যায়নি।", reply_markup=ai_kb())
                return
            note = msg.caption or "এই ফাইলটা দেখে বুঝিয়ে বলো, ভুল থাকলে জানাও।"
            content = f"{note}\n\nFile: {name}\n{text}"
            memory = content[:8000]
    except (TelegramError, OSError, RuntimeError, NotImplementedError, zipfile.BadZipFile) as e:
        logging.warning("AI file failed: %s", e)
        await msg.reply_text("❌ ফাইল পড়া গেল না।", reply_markup=ai_kb())
        return
    await run_ai(update, context, content, memory)


async def run_ai(update, context, content, memory):
    msg, uid = update.message, update.effective_user.id
    if not can_ai(uid):
        return
    if not AI_API_KEY:
        await msg.reply_text("⚠️ AI এখনো চালু করা হয়নি।")
        return
    u = user(uid)
    count = u.get("ai_count", 0) if u.get("ai_day") == today() else 0
    if uid != ADMIN_ID and count >= AI_DAILY_LIMIT:
        await msg.reply_text("⏳ আজকের প্রশ্নের সীমা শেষ। কাল আবার আসুন।", reply_markup=ai_kb())
        return
    u["ai_day"], u["ai_count"] = today(), count + 1
    save()
    history = context.user_data.get("ai", [])
    system = {"role": "system", "content": "You are a helpful assistant inside a Telegram bot. "
              "Reply in the user's language. Keep answers short. Use plain text, no Markdown."}
    messages = [system, *history, {"role": "user", "content": content}]
    answer, error = None, None
    try:
        await msg.chat.send_action("typing")
    except TelegramError:
        pass
    sent = None
    for model in AI_MODELS:
        text, last = "", 0
        try:
            async for piece in stream_ai(model, messages):
                text += piece
                # Telegram ghon ghon edit atkay, tai 1.5 sec porpor
                if text.strip() and time.time() - last >= 1.5:
                    sent = await show(msg, sent, text[:4000] + " ▌")
                    last = time.time()
            answer = text.strip()
            if answer:
                break
        except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError, AttributeError) as e:
            error = e  # timeout ba busy hole porer model
            logging.warning("AI %s failed: %r", model, e)
    if not answer:
        u["ai_count"] -= 1  # fail hole limit theke katbe na
        save()
        await show(msg, sent, "❌ AI এখন উত্তর দিতে পারছে না। একটু পরে চেষ্টা করুন।", ai_kb())
        if uid == ADMIN_ID:
            res = getattr(error, "response", None)
            detail = f"{res.status_code}: {res.text}" if res is not None else repr(error)
            await msg.reply_text(f"🛠 কারণ: {detail}"[:1000])
        return
    context.user_data["ai"] = (history + [{"role": "user", "content": memory},
                                          {"role": "assistant", "content": answer}])[-6:]
    parts = [answer[i:i + 4000] for i in range(0, len(answer), 4000)]
    for n, part in enumerate(parts, 1):
        await show(msg, sent if n == 1 else None, part, ai_kb() if n == len(parts) else None)


async def monitor(app):
    seen = set()
    while True:
        await asyncio.sleep(3)
        try:
            await guard_total(app)
            await check_resources(app)
        except OSError as e:
            logging.warning("Resource check failed: %s", e)
        for key, hours in list(db.get("every", {}).items()):
            if alive(key) and time.time() - started[key] >= hours * 3600:
                stop_script(key)
                start_script(key)
        for key in list(db["on"]):
            proc = running.get(key)
            if not proc or proc.poll() is None or proc in seen:
                continue
            seen.add(proc)
            # crash holei auto restart, 30 sec er kom cholle na (loop atkate)
            if key in db["auto"] and time.time() - started[key] > 30:
                start_script(key)
                note = "♻️ ক্র্যাশ করেছিল, আবার চালু করা হয়েছে"
            else:
                flag("on", key, False)
                note = "⚠️ স্ক্রিপ্ট বন্ধ হয়ে গেছে"
            try:
                await app.bot.send_message(int(key.split("/")[0]),
                                           f"{note}\n{file_info(key)}",
                                           reply_markup=file_menu(key))
            except (TelegramError, OSError) as e:
                logging.warning("Notify failed: %s", e)


async def on_error(update, context):
    err = context.error
    if isinstance(err, NetworkError) and not isinstance(err, BadRequest):
        logging.warning("Network error: %s", err)
    else:
        logging.error("Error", exc_info=err)


async def resume(app):
    home = DIR / str(ADMIN_ID)
    home.mkdir(exist_ok=True)
    for old in DIR.glob("*.py"):  # purono file gulo admin er folder e nao
        old.rename(home / old.name)
    state = DIR / "state.json"
    if state.exists():
        db["on"] += [f"{ADMIN_ID}/{n}" for n in json.loads(state.read_text())]
        state.unlink()
        save()
    async def restart_saved():  # ekta ekta kore, jate eksathe RAM na bare
        for key in list(db["on"]):
            if path(key).exists():
                start_script(key)
                await asyncio.sleep(5)

    app.bot_data["restart"] = asyncio.create_task(restart_saved())
    app.bot_data["monitor"] = asyncio.create_task(monitor(app))


async def shutdown(app):
    app.bot_data["monitor"].cancel()
    for proc in running.values():  # "on" list thake, restart e abar chalu hobe
        kill_tree(proc, signal.SIGTERM)


class Health(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"OK")

    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def log_message(self, *args):
        pass


def main():
    if not BOT_TOKEN or not ADMIN_ID:
        sys.exit("BOT_TOKEN ar ADMIN_ID environment variable din")
    server = ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT") or 10000)), Health)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    apply_settings()
    app = (Application.builder().token(BOT_TOKEN).concurrent_updates(True)
           .post_init(resume).post_shutdown(shutdown).build())
    private = filters.ChatType.PRIVATE & filters.UpdateType.MESSAGE
    app.add_handler(TypeHandler(Update, gate), group=-1)
    app.add_handler(CommandHandler("id", lambda u, c: u.message.reply_text(f"User: {u.effective_user.id}\nChat: {u.effective_chat.id}")))
    app.add_handler(CommandHandler("start", start, private))
    app.add_handler(CommandHandler("install", install, private))
    for cmd, fn in (("rename", rename), ("send", send_input), ("every", every),
                    ("broadcast", broadcast), ("support", support), ("reply", reply),
                    ("redeem", redeem), ("gencode", gencode), ("codes", codes),
                    ("refund", refund), ("paysupport", paysupport), ("addstar", addstar), ("setsupport", setsupport), ("addchat", addchat),
                    ("chats", chats), ("delchat", delchat), ("setadmin", setadmin)):
        app.add_handler(CommandHandler(cmd, fn, private))
    app.add_handler(MessageHandler(private & filters.Document.ALL, upload))
    app.add_handler(MessageHandler(private & filters.PHOTO,
                                   lambda u, c: ai_file(u, c) if in_ai(u.effective_user.id) else asyncio.sleep(0)))
    app.add_handler(MessageHandler(private & filters.TEXT & ~filters.COMMAND, ask_ai))
    app.add_handler(CallbackQueryHandler(button))
    app.add_error_handler(on_error)
    app.run_polling()


if __name__ == "__main__":
    main()
