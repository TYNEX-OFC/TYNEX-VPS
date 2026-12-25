#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
TYNEX VPS — টেলিগ্রাম পাইথন হোস্টিং বট (Railway-এর জন্য তৈরি)।
চালাতে:  python main.py
"""
import ast
import asyncio
import html
import importlib.metadata
import importlib.util
import json
import os
import platform
import random
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import zipfile
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PurePosixPath

import psutil
from packaging.requirements import Requirement
from telegram import ReplyKeyboardMarkup, ReplyKeyboardRemove, Update
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

# =============================== কনফিগ ===============================
# Railway → Variables থেকে BOT_TOKEN ও OWNER_CHAT_ID দিন
BOT_TOKEN = "9087168651:AAGmrDAQnF3MhHTATGGiLL6Efi9qP9ZtKLQ"
OWNER_CHAT_ID = 5874173111
MAX_UPLOAD_MB = 20          # টেলিগ্রাম বট এর বেশি সাইজের ফাইল নামাতে পারে না
MAX_SEND_MB = 50            # বট থেকে ফাইল পাঠানোর সীমা
MAX_LOG_MB = 5
PAGE_SIZE = 10

_local_root = Path(__file__).resolve().parent / "tynex_data"
ROOT = Path(os.getenv("RAILWAY_VOLUME_MOUNT_PATH") or os.getenv("HOST_ROOT") or _local_root).resolve()
PROJECTS_DIR = ROOT / "projects"
LOGS_DIR = ROOT / "logs"
DB_FILE = ROOT / "projects.json"
LIBS_DIR = ROOT / "libs"             # প্রতিটি প্রজেক্টের আলাদা লাইব্রেরি
LIVE_INTERVAL, LIVE_SECONDS = 3, 900
LIVE = {}
ANIM_SECONDS = 12
INSTALL_LIMIT = 300           # পুরো ইনস্টলের সর্বোচ্চ সময় (সেকেন্ড)
DEADLINES = {}
PROJECTS_DIR.mkdir(parents=True, exist_ok=True)
LOGS_DIR.mkdir(parents=True, exist_ok=True)

LOCK = threading.RLock()
PROJECTS = {}
RUNTIMES = {}
INSTALLING = set()
SHELL = {"cwd": str(ROOT), "busy": False}
SHELL_TIMEOUT = 60
MAX_CRASH = 5              # ১০ মিনিটে এর বেশি ক্র্যাশ হলে আর রিস্টার্ট হবে না
CRASHES = {}
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


# =============================== ডাটা ===============================
def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def save_db():
    with LOCK:
        tmp = DB_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(PROJECTS, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(DB_FILE)


def load_db():
    PROJECTS.clear()
    if DB_FILE.exists():
        try:
            PROJECTS.update(json.loads(DB_FILE.read_text(encoding="utf-8")))
        except Exception as e:
            backup = DB_FILE.with_name(f"projects.broken-{int(time.time())}.json")
            DB_FILE.replace(backup)
            print(f"⚠️ projects.json নষ্ট ছিল, ব্যাকআপ রাখা হলো: {backup} ({e})")
    for pid, p in PROJECTS.items():
        p["path"] = str(PROJECTS_DIR / pid)      # ফোল্ডার সরালেও কাজ করবে
        Path(p["path"]).mkdir(parents=True, exist_ok=True)
        p.setdefault("name", f"project-{pid}")
        p.setdefault("main_file", "main.py")
        p.setdefault("restart_count", 0)
        p["status"] = "STOPPED"
    save_db()


def project_dir(pid):
    if pid not in PROJECTS:
        raise KeyError("প্রজেক্ট পাওয়া যায়নি")
    return (PROJECTS_DIR / pid).resolve()


def safe_path(pid, rel):
    """প্রজেক্ট ফোল্ডারের ভেতরের নিরাপদ path ফেরত দেয়।"""
    rel = str(rel).strip().replace("\\", "/")
    p = PurePosixPath(rel)
    if not p.parts or p.is_absolute() or ".." in p.parts:
        raise ValueError("ভুল বা অনিরাপদ path")
    folder = project_dir(pid)
    full = (folder / Path(*p.parts)).resolve()
    if folder not in full.parents:
        raise ValueError("ভুল বা অনিরাপদ path")
    return full


def log_path(pid):
    return LOGS_DIR / f"{pid}.log"


def write_log(pid, text):
    path = log_path(pid)
    with LOCK:
        if path.exists() and path.stat().st_size > MAX_LOG_MB * 1024 * 1024:
            path.write_bytes(path.read_bytes()[-1024 * 1024:])
        with open(path, "a", encoding="utf-8", errors="replace") as f:
            f.write(text)


def tail_log(pid, chars=3000):
    path = log_path(pid)
    if not path.exists():
        return "এখনো কোনো লগ নেই।"
    with open(path, "rb") as f:
        f.seek(max(0, path.stat().st_size - 20000))
        data = f.read().decode("utf-8", errors="replace")
    data = ANSI.sub("", data).replace("\r\n", "\n")
    return "".join(data.splitlines(True)[-60:])[-chars:].strip() or "এখনো কোনো লগ নেই।"


# =============================== প্রজেক্ট ===============================
def extract_zip_safely(zip_path, destination):
    destination = Path(destination).resolve()
    with zipfile.ZipFile(zip_path) as zf:
        infos = zf.infolist()
        if len(infos) > 5000:
            raise ValueError("ZIP-এ অনেক বেশি ফাইল (সর্বোচ্চ 5000)")
        if sum(i.file_size for i in infos) > 500 * 1024 * 1024:
            raise ValueError("ZIP খুললে 500 MB ছাড়িয়ে যাবে")
        for info in infos:
            name = PurePosixPath(info.filename.replace("\\", "/"))
            if name.is_absolute() or ".." in name.parts:
                raise ValueError("ZIP-এ অনিরাপদ path আছে")
            if (info.external_attr >> 16) & 0o170000 == 0o120000:
                raise ValueError("ZIP-এ symlink চলবে না")
        zf.extractall(destination)


def detect_main(folder):
    skip = {"venv", ".venv", "__pycache__", "__MACOSX", "site-packages"}
    files = [p for p in folder.rglob("*.py") if not skip & set(p.relative_to(folder).parts)]
    files.sort(key=lambda p: (len(p.relative_to(folder).parts), p.name.lower()))
    for name in ("main.py", "bot.py", "app.py", "run.py", "index.py"):
        for p in files:
            if p.name.lower() == name:
                return p.relative_to(folder).as_posix()
    return files[0].relative_to(folder).as_posix() if files else "main.py"


def new_project(filename, data):
    lower = filename.lower()
    if not lower.endswith((".zip", ".py")):
        raise ValueError("নতুন প্রজেক্টের জন্য শুধু .zip বা .py ফাইল দিন")
    pid = str(random.randint(1000, 9999))
    while pid in PROJECTS or (PROJECTS_DIR / pid).exists():
        pid = str(int(pid) + 1)
    folder = PROJECTS_DIR / pid
    folder.mkdir(parents=True)
    tmp = ROOT / f"upload_{uuid.uuid4().hex}"
    try:
        tmp.write_bytes(data)
        if lower.endswith(".zip"):
            extract_zip_safely(tmp, folder)
            shutil.rmtree(folder / "__MACOSX", ignore_errors=True)
            children = list(folder.iterdir())
            if len(children) == 1 and children[0].is_dir():
                wrapper = children[0].rename(folder / f"_wrap_{uuid.uuid4().hex}")
                for item in list(wrapper.iterdir()):
                    shutil.move(str(item), str(folder / item.name))
                wrapper.rmdir()
        else:
            shutil.copy2(tmp, folder / filename)
    except Exception:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    finally:
        tmp.unlink(missing_ok=True)
    PROJECTS[pid] = {
        "id": pid, "name": Path(filename).stem[:30], "path": str(folder),
        "main_file": detect_main(folder), "status": "STOPPED",
        "created_at": now(), "restart_count": 0, "last_exit": None,
    }
    log_path(pid).write_text(f"[{now()}] প্রজেক্ট তৈরি: {filename}\n", encoding="utf-8")
    save_db()
    return pid


def is_running(pid):
    rt = RUNTIMES.get(pid)
    return bool(rt and rt["process"].poll() is None)


def _reader_loop(pid, fd, proc):
    import select
    while True:
        try:
            ready, _, _ = select.select([fd], [], [], 1.0)
            if ready:
                chunk = os.read(fd, 4096)
                if not chunk:
                    break
                write_log(pid, chunk.decode("utf-8", errors="replace"))
            elif proc.poll() is not None:
                break
        except (OSError, ValueError):
            break
    try:
        code = proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        code = None
    with LOCK:
        try:
            os.close(fd)
        except OSError:
            pass
        rt = RUNTIMES.get(pid)
        # রিস্টার্টের পর পুরোনো থ্রেড যেন নতুন প্রসেস মুছে না ফেলে
        if rt and rt["process"] is proc:
            RUNTIMES.pop(pid)
            if pid in PROJECTS:
                PROJECTS[pid].update(status="STOPPED", last_exit=code)
                save_db()
        if pid in PROJECTS:
            write_log(pid, f"\n[{now()}] প্রসেস শেষ (exit={code})\n")
    p = PROJECTS.get(pid)
    if p and p.get("autorestart") and code != 0 and not (rt or {}).get("stopping") and rt and rt["process"] is proc:
        recent = [t for t in CRASHES.get(pid, []) if time.time() - t < 600]
        CRASHES[pid] = recent + [time.time()]
        if len(recent) >= MAX_CRASH:
            write_log(pid, "⚠️ বারবার ক্র্যাশ, অটো রিস্টার্ট থামানো হলো\n")
            return
        time.sleep(3)
        with LOCK:
            p = PROJECTS.get(pid)
            if p and p.get("desired") and p.get("autorestart") and not is_running(pid):
                p["restart_count"] += 1
                try:
                    start_project(pid)
                except Exception as e:
                    write_log(pid, f"অটো রিস্টার্ট ব্যর্থ: {e}\n")


def start_project(pid):
    import pty
    with LOCK:
        if is_running(pid):
            return False, "আগে থেকেই চলছে"
        main = safe_path(pid, PROJECTS[pid]["main_file"])
        if not main.is_file():
            return False, f"মেইন ফাইল পাওয়া যায়নি। {B_MAIN} থেকে ঠিক করুন"
        master, slave = pty.openpty()
        env = os.environ.copy()
        env.pop("BOT_TOKEN", None)
        env.update(PYTHONUNBUFFERED="1", TYNEX_PROJECT_ID=pid,
                   PYTHONPATH=os.pathsep.join(filter(None, [str(LIBS_DIR / pid), env.get("PYTHONPATH")])))
        write_log(pid, f"\n[{now()}] চালু হচ্ছে: {PROJECTS[pid]['main_file']}\n")
        try:
            proc = subprocess.Popen(
                [sys.executable, "-u", str(main)], cwd=str(main.parent), env=env,
                stdin=slave, stdout=slave, stderr=slave,
                start_new_session=True, close_fds=True)
        except Exception:
            os.close(master)
            raise
        finally:
            os.close(slave)
        RUNTIMES[pid] = {"process": proc, "fd": master, "started": time.time()}
        PROJECTS[pid].update(status="RUNNING", desired=True)
        save_db()
        threading.Thread(target=_reader_loop, args=(pid, master, proc), daemon=True).start()
        return True, f"চালু হয়েছে (PID {proc.pid})"


def signal_project(pid, sig):
    rt = RUNTIMES.get(pid)
    if not rt or rt["process"].poll() is not None:
        return False
    try:
        rt["stopping"] = True
        os.killpg(rt["process"].pid, sig)
    except ProcessLookupError:
        return False
    return True


def stop_project(pid, force=False, keep=False):
    if pid in PROJECTS and not keep:
        PROJECTS[pid]["desired"] = False
        save_db()
    rt = RUNTIMES.get(pid)
    if not signal_project(pid, signal.SIGKILL if force else signal.SIGTERM):
        return False, "প্রজেক্টটি চলছে না"
    proc = rt["process"]
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=5)
        except (ProcessLookupError, subprocess.TimeoutExpired):
            pass
    with LOCK:
        if RUNTIMES.get(pid) is rt:
            RUNTIMES.pop(pid)
        if pid in PROJECTS:
            PROJECTS[pid]["status"] = "STOPPED"
            save_db()
    return True, "বন্ধ করা হয়েছে"


def restart_project(pid):
    stop_project(pid)
    PROJECTS[pid]["restart_count"] += 1
    save_db()
    return start_project(pid)


def send_input(pid, text):
    with LOCK:
        if not is_running(pid):
            return False
        try:
            os.write(RUNTIMES[pid]["fd"], (text + "\n").encode("utf-8", errors="replace"))
            return True
        except OSError:
            return False


def delete_project(pid):
    stop_project(pid, force=True)
    folder = project_dir(pid)
    with LOCK:
        PROJECTS.pop(pid, None)
        save_db()
        log_path(pid).unlink(missing_ok=True)
    shutil.rmtree(folder, ignore_errors=True)
    shutil.rmtree(LIBS_DIR / pid, ignore_errors=True)


def metrics(pid):
    cpu = ram = 0.0
    uptime = 0
    rt = RUNTIMES.get(pid)
    if rt and rt["process"].poll() is None:
        uptime = int(time.time() - rt["started"])
        try:
            proc = psutil.Process(rt["process"].pid)
            cpu = proc.cpu_percent(interval=0.15)
            ram = proc.memory_info().rss / 1024**2
        except (psutil.Error, OSError):
            pass
    disk = 0
    for f in project_dir(pid).rglob("*"):
        try:
            if f.is_file():
                disk += f.stat().st_size
        except OSError:
            pass
    return cpu, ram, disk / 1024**2, uptime


def make_zip(pid, out):
    folder = project_dir(pid)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for f in folder.rglob("*"):
            if f.is_file() and not f.is_symlink():
                z.write(f, f.relative_to(folder))


# =============================== বাটন ===============================
B_NEW, B_LIST = "➕ Nᴇᴡ Pʀᴏᴊᴇᴄᴛ", "📁 Aʟʟ Pʀᴏᴊᴇᴄᴛs"
B_SERVER, B_STORAGE = "🖥 Sᴇʀᴠᴇʀ Sᴛᴀᴛᴜs", "💾 Sᴛᴏʀᴀɢᴇ"
B_SETTINGS, B_HELP = "⚙️ Sᴇᴛᴛɪɴɢs", "ℹ️ Hᴇʟᴘ"
B_HOME, B_PMENU, B_BACKFILES = "🏠 Mᴀɪɴ Mᴇɴᴜ", "⬅️ Pʀᴏᴊᴇᴄᴛ Mᴇɴᴜ", "⬅️ Bᴀᴄᴋ Tᴏ Fɪʟᴇs"
B_CANCEL, B_CANCELDEL, B_CANCELFILE = "❌ Cᴀɴᴄᴇʟ", "❌ Cᴀɴᴄᴇʟ Dᴇʟᴇᴛᴇ", "❌ Cᴀɴᴄᴇʟ Fɪʟᴇ Dᴇʟᴇᴛᴇ"
B_PREVP, B_NEXTP = "⬅️ Pʀᴇᴠɪᴏᴜs Pʀᴏᴊᴇᴄᴛs", "➡️ Nᴇxᴛ Pʀᴏᴊᴇᴄᴛs"
B_PREV, B_NEXT = "⬅️ Pʀᴇᴠɪᴏᴜs Fɪʟᴇs", "➡️ Nᴇxᴛ Fɪʟᴇs"
B_SHELL = "💻 Lɪɴᴜx Sʜᴇʟʟ"
SHORTCUTS = {"📃 ls -la": "ls -la", "📍 pwd": "pwd", "💽 df -h": "df -h", "🧾 ps aux": "ps aux", "🧩 pip list": "pip list"}
B_START, B_STOP, B_RESTART = "▶️ Sᴛᴀʀᴛ", "⏹ Sᴛᴏᴘ", "🔄 Rᴇsᴛᴀʀᴛ"
B_FORCE, B_TERM, B_LOGS = "🛑 Fᴏʀᴄᴇ Sᴛᴏᴘ", "⌨️ Tᴇʀᴍɪɴᴀʟ", "📜 Lᴏɢs"
B_FILES, B_RES, B_REQ = "📂 Fɪʟᴇs", "📊 Rᴇsᴏᴜʀᴄᴇs", "📦 Rᴇǫᴜɪʀᴇᴍᴇɴᴛs"
B_MAIN, B_ZIP, B_DELETE = "⚙️ Mᴀɪɴ Fɪʟᴇ", "🗜 Exᴘᴏʀᴛ Zɪᴘ", "🗑 Dᴇʟᴇᴛᴇ"
B_YES, B_YESFILE = "✅ Cᴏɴꜰɪʀᴍ Dᴇʟᴇᴛᴇ", "✅ Cᴏɴꜰɪʀᴍ Fɪʟᴇ Dᴇʟᴇᴛᴇ"
B_LOGFILE = "📥 Dᴏᴡɴʟᴏᴀᴅ Lᴏɢs"
B_ENTER, B_CTRLC = "↩️ Sᴇɴᴅ Eɴᴛᴇʀ", "⛔ Cᴛʀʟ+C"
B_NEWFILE, B_NEWDIR = "📄 Cʀᴇᴀᴛᴇ Tᴇxᴛ Fɪʟᴇ", "📁 Cʀᴇᴀᴛᴇ Fᴏʟᴅᴇʀ"
B_UPLOAD, B_FILEZIP, B_FREFRESH = "📤 Uᴘʟᴏᴀᴅ Fɪʟᴇ", "🗜 Dᴏᴡɴʟᴏᴀᴅ Pʀᴏᴊᴇᴄᴛ Zɪᴘ", "🔄 Rᴇꜰʀᴇsʜ Fɪʟᴇs"
B_UP = "⬆️ Pᴀʀᴇɴᴛ Fᴏʟᴅᴇʀ"
B_GET, B_EDIT = "⬇️ Dᴏᴡɴʟᴏᴀᴅ Sᴇʟᴇᴄᴛᴇᴅ Fɪʟᴇ", "✏️ Eᴅɪᴛ Sᴇʟᴇᴄᴛᴇᴅ Fɪʟᴇ"
B_RENAME, B_RMFILE = "✏️ Rᴇɴᴀᴍᴇ Sᴇʟᴇᴄᴛᴇᴅ", "🗑 Dᴇʟᴇᴛᴇ Sᴇʟᴇᴄᴛᴇᴅ Fɪʟᴇ"


def kb(*rows):
    return ReplyKeyboardMarkup([r for r in rows if r], resize_keyboard=True, is_persistent=True)


NAV = [B_PMENU, B_HOME]
HOME_KB = kb([B_NEW, B_LIST], [B_SERVER, B_STORAGE], [B_SETTINGS, B_HELP], [B_SHELL])
SHELL_KB = kb(list(SHORTCUTS)[:3], list(SHORTCUTS)[3:], [B_HOME])
CANCEL_KB = kb([B_CANCEL], [B_HOME])
TERM_KB = kb([B_ENTER, B_CTRLC], NAV)
FILE_KB = kb([B_GET, B_EDIT], [B_RENAME, B_RMFILE], [B_BACKFILES], NAV)


def project_kb(pid):
    state = "ON" if PROJECTS[pid].get("autorestart") else "OFF"
    return kb([B_START, B_STOP, B_RESTART], [B_FORCE, B_TERM, B_LOGS], [B_FILES, B_RES, B_REQ],
              [B_MAIN, B_ZIP, B_DELETE], [B_LOGFILE, f"♻️ Aᴜᴛᴏ: {state}"], [B_LIST, B_HOME])


def esc(value):
    return html.escape(str(value), quote=False)


async def say(update, text, markup=None):
    await update.effective_message.reply_text(text, parse_mode="HTML", reply_markup=markup)


# =============================== স্ক্রিন ===============================
def panel(title, rows):
    body = "\n".join(f"┃ {esc(r)}" for r in rows)
    return f"┏━━⟦ <b>{title}</b> ⟧\n{body}\n┗━━━━━━━━━━━━━━▣"


def bar(percent):
    filled = max(0, min(10, round(percent / 10)))
    return "▰" * filled + "▱" * (10 - filled)


def duration(seconds):
    d, r = divmod(int(seconds), 86400)
    h, r = divmod(r, 3600)
    return f"{d}d {h}h {r // 60}m" if d else f"{h}h {r // 60}m {r % 60}s"


def safe_stat(func):
    """কিছু ডিভাইসে (Android/Termux) /proc পড়া নিষেধ, তখন None ফেরত দেয়।"""
    try:
        return func()
    except (OSError, psutil.Error, RuntimeError):
        return None


def usage():
    cpu = safe_stat(lambda: psutil.cpu_percent(interval=0.2))
    vm = safe_stat(psutil.virtual_memory)
    du = safe_stat(lambda: shutil.disk_usage(ROOT))
    values = (("CPU ", cpu), ("RAM ", vm and vm.percent), ("DISK", du and du.used / du.total * 100))
    return "\n".join(f"{n} {bar(v)} {v:5.1f}%" if v is not None else f"{n} N/A" for n, v in values)


async def show_home(update, context):
    context.user_data.clear()
    running = sum(is_running(p) for p in PROJECTS)
    stats = await asyncio.to_thread(usage)
    await say(update,
              panel("𝚃𝚈𝙽𝙴𝚇 ⚡ 𝚅𝙿𝚂", stats.split("\n") + [
                  "", f"🟢 Oɴʟɪɴᴇ   : {running}", f"📦 Pʀᴏᴊᴇᴄᴛs : {len(PROJECTS)}",
                  "🔐 Aᴄᴄᴇss   : Oᴡɴᴇʀ Oɴʟʏ"]), HOME_KB)


async def show_help(update, context):
    context.user_data.clear()
    await say(update,
              "┏━━⟦ <b>ℹ️ 𝙷𝙴𝙻𝙿</b> ⟧\n\n"
              "1️⃣ .zip বা .py ফাইল পাঠান\n"
              f"2️⃣ {B_REQ} চাপুন\n"
              f"3️⃣ {B_START} চাপুন\n"
              f"4️⃣ সমস্যা হলে {B_LOGS} দেখুন\n\n"
              f"💻 <b>শেল:</b> যেকোনো লিনাক্স কমান্ড চালান ({SHELL_TIMEOUT} সেকেন্ড সীমা)\n"
              f"♻️ <b>অটো রিস্টার্ট:</b> প্রজেক্ট মেনু থেকে চালু করুন\n"
              f"📤 ফাইল সীমা {MAX_UPLOAD_MB} MB  •  /menu দিলে হোম", HOME_KB)


async def show_server(update, context):
    context.user_data.clear()
    stats = await asyncio.to_thread(usage)
    vm, du = safe_stat(psutil.virtual_memory), shutil.disk_usage(ROOT)
    boot = safe_stat(psutil.boot_time)
    try:
        os_name = platform.freedesktop_os_release().get("PRETTY_NAME", platform.system())
    except OSError:
        os_name = platform.system()
    info = (f"OS      {os_name}\n"
            f"Kernel  {platform.release()}\n"
            f"Python  {platform.python_version()}\n"
            f"Cores   {psutil.cpu_count()}\n"
            f"Uptime  {duration(time.time() - boot) if boot else 'N/A'}\n"
            f"Memory  " + (f"{vm.used / 1024**3:.2f} / {vm.total / 1024**3:.2f} GB" if vm else "N/A") + "\n"
            f"Storage {du.used / 1024**3:.2f} / {du.total / 1024**3:.2f} GB")
    await say(update, panel("🖥 𝚂𝙴𝚁𝚅𝙴𝚁", info.split("\n") + [""] + stats.split("\n")), HOME_KB)


def prompt():
    return f"root@tynex:{SHELL['cwd']}$" if os.geteuid() == 0 else f"user@tynex:{SHELL['cwd']}$"


async def show_shell(update, context):
    context.user_data.clear()
    context.user_data["screen"] = "shell"
    await say(update, f"┏━━⟦ <b>💻 𝚃𝙴𝚁𝙼𝙸𝙽𝙰𝙻</b> ⟧\nকমান্ড লিখুন, যেমন <code>ls</code> বা <code>cd projects</code>\n"
                      f"<pre>{esc(prompt())}</pre>", SHELL_KB)


def run_shell(command):
    env = os.environ.copy()
    env.pop("BOT_TOKEN", None)
    marker = f"__CWD_{uuid.uuid4().hex}__"
    script = f"trap 'printf \"\\n{marker}%s\" \"$PWD\"' EXIT\n{command}"
    cwd = SHELL["cwd"] if Path(SHELL["cwd"]).is_dir() else str(ROOT)
    with tempfile.TemporaryFile() as out:
        proc = subprocess.Popen(["bash", "-c", script], cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            code = proc.wait(timeout=SHELL_TIMEOUT)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
            code = "timeout"
        out.seek(max(0, out.seek(0, 2) - 12000))
        text = out.read().decode("utf-8", errors="replace")
    if marker in text:
        text, _, new_cwd = text.rpartition(marker)
        SHELL["cwd"] = new_cwd
    return ANSI.sub("", text).strip(), code


async def shell_job(update, command):
    try:
        before = prompt()
        output, code = await asyncio.to_thread(run_shell, command)
        status = "" if code == 0 else f"\n⚠️ exit: {code}"
        await say(update, f"<pre>{esc(before)} {esc(command[:300])}\n{esc(output[-3000:]) or '✓'}</pre>{status}", SHELL_KB)
    except Exception as e:
        await say(update, f"❌ {esc(str(e)[:500])}", SHELL_KB)
    finally:
        SHELL["busy"] = False


async def show_storage(update, context):
    context.user_data.clear()
    du = shutil.disk_usage(ROOT)
    pct = du.used / du.total * 100
    await say(update, panel("💾 𝚂𝚃𝙾𝚁𝙰𝙶𝙴", [
        f"{bar(pct)} {pct:.1f}%", f"▸ Usᴇᴅ  : {du.used / 1024**3:.2f} GB",
        f"▸ Fʀᴇᴇ  : {du.free / 1024**3:.2f} GB", f"▸ Tᴏᴛᴀʟ : {du.total / 1024**3:.2f} GB"]), HOME_KB)


async def show_settings(update, context):
    context.user_data.clear()
    await say(update, f"┏━━⟦ <b>⚙️ 𝚂𝙴𝚃𝚃𝙸𝙽𝙶𝚂</b> ⟧\n📤 আপলোড সীমা: {MAX_UPLOAD_MB} MB\n"
                      f"⏱ শেল টাইমআউট: {SHELL_TIMEOUT} সেকেন্ড\n"
                      f"📁 ডাটা: <code>{esc(PROJECTS_DIR)}</code>", kb([B_SERVER], [B_HOME]))


async def show_resources(update, context, pid):
    cpu, ram, disk, up = await asyncio.to_thread(metrics, pid)
    markup = TERM_KB if context.user_data.get("screen") == "terminal" else project_kb(pid)
    await say(update, panel(f"📊 𝚁𝙴𝚂𝙾𝚄𝚁𝙲𝙴𝚂 #{pid}", [
        f"▸ CPU    : {cpu:.1f}%", f"▸ RAM    : {ram:.1f} MB",
        f"▸ Dɪsᴋ   : {disk:.2f} MB", f"▸ Uᴘᴛɪᴍᴇ : {duration(up)}"]), markup)


async def show_projects(update, context, page=None):
    page = context.user_data.get("page", 0) if page is None else page
    context.user_data.clear()
    ids = sorted(PROJECTS, key=int)
    if not ids:
        return await say(update, "📁 এখনো কোনো প্রজেক্ট নেই।\nএকটি .zip বা .py ফাইল পাঠান।", HOME_KB)
    pages = (len(ids) - 1) // PAGE_SIZE + 1
    page = max(0, min(page, pages - 1))
    context.user_data.update(page=page, screen="list")
    rows = [[f"{'🟢' if is_running(p) else '⚪'} {p} · {PROJECTS[p]['name']}"]
            for p in ids[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]]
    nav = ([B_PREVP] if page else []) + ([B_NEXTP] if page < pages - 1 else [])
    await say(update, f"┏━━⟦ <b>📁 𝙿𝚁𝙾𝙹𝙴𝙲𝚃𝚂</b> ⟧\n ({len(ids)}টি)  •  পাতা {page + 1}/{pages}", kb(*rows, nav, [B_HOME]))


async def show_project(update, context, pid):
    page = context.user_data.get("page", 0)
    context.user_data.clear()
    context.user_data.update(pid=pid, page=page, screen="project")
    p = PROJECTS[pid]
    cpu, ram, disk, up = await asyncio.to_thread(metrics, pid)
    active = is_running(pid)
    rows = [f"▸ Sᴛᴀᴛᴜs   : {'🟢 ' + 'Oɴʟɪɴᴇ' if active else '🔴 ' + 'Oꜰꜰʟɪɴᴇ'}",
            f"▸ Mᴀɪɴ     : {p['main_file']}"]
    if active:
        rows += [f"▸ PID      : {RUNTIMES[pid]['process'].pid if pid in RUNTIMES else '-'}",
                 f"▸ Uᴘᴛɪᴍᴇ   : {duration(up)}", f"▸ CPU      : {cpu:.1f}%", f"▸ Mᴇᴍᴏʀʏ   : {ram:.1f} MB"]
    rows += [f"▸ Dɪsᴋ     : {disk:.2f} MB", f"▸ Rᴇsᴛᴀʀᴛs : {p['restart_count']}",
             f"▸ Aᴜᴛᴏ     : {'ON' if p.get('autorestart') else 'OFF'}"]
    await say(update, panel(f"{esc(p['name'])} #{pid}", rows), project_kb(pid))


def log_view(pid, live=True):
    name = esc(PROJECTS[pid]["name"])
    state = "🟢 চলছে" if is_running(pid) else "⚪ বন্ধ"
    mark = "🔴 𝙻𝙸𝚅𝙴" if live else f"⏸ থেমে আছে (আবার {B_LOGS} চাপুন)"
    return f"{mark}  •  <b>{name}</b> <code>#{pid}</code>  •  {state}\n<pre>{esc(tail_log(pid))}</pre>"


async def stop_live(delete=False):
    task, msg, pid = LIVE.pop("task", None), LIVE.pop("msg", None), LIVE.pop("pid", None)
    if task:
        task.cancel()
    if not msg:
        return
    try:
        if delete:
            await msg.delete()
        elif task and not task.done() and pid in PROJECTS:
            await msg.edit_text(log_view(pid, live=False), parse_mode="HTML")
    except Exception:
        pass


async def live_loop(msg, pid, last):
    end = time.time() + LIVE_SECONDS
    while pid in PROJECTS:
        await asyncio.sleep(LIVE_INTERVAL)
        if pid not in PROJECTS:
            return
        expired = time.time() >= end
        view = log_view(pid, live=not expired)
        if view != last:
            try:
                await msg.edit_text(view, parse_mode="HTML")
                last = view
            except Exception as e:
                wait = getattr(e, "retry_after", None)
                if wait:
                    await asyncio.sleep(getattr(wait, "total_seconds", lambda: wait)())
                elif "not found" in str(e).lower():
                    return
        if expired:
            return


async def show_logs(update, context, pid):
    await stop_live(delete=True)          # সবসময় একটাই লগ বক্স থাকবে
    view = log_view(pid)
    # reply_markup ছাড়া পাঠানো হয়, নাহলে টেলিগ্রাম মেসেজ এডিট করতে দেয় না
    msg = await update.effective_message.reply_text(view, parse_mode="HTML")
    LIVE.update(msg=msg, pid=pid, task=asyncio.create_task(live_loop(msg, pid, view)))


async def show_files(update, context, pid, rel="", page=0):
    folder = project_dir(pid)
    base = safe_path(pid, rel) if rel else folder
    if not base.is_dir():
        rel, base = "", folder
    items = sorted(base.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower()))
    pages = max(0, len(items) - 1) // PAGE_SIZE + 1
    page = max(0, min(page, pages - 1))
    mapping, rows = {}, []
    for item in items[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]:
        label = f"{'📁' if item.is_dir() else '📄'} {item.name[:48]}"
        n = 2
        while label in mapping:
            label = f"{'📁' if item.is_dir() else '📄'} {item.name[:44]} ({n})"
            n += 1
        mapping[label] = item.relative_to(folder).as_posix()
        rows.append([label])
    context.user_data.update(screen="files", cwd=rel, fpage=page, files=mapping)
    context.user_data.pop("file", None)
    nav = ([B_PREV] if page else []) + ([B_NEXT] if page < pages - 1 else [])
    await say(update,
              f"┏━━⟦ <b>📂 𝙵𝙸𝙻𝙴𝚂</b> ⟧\n┃ <code>/{esc(rel)}</code>\n{len(items)}টি আইটেম  •  পাতা {page + 1}/{pages}",
              kb(*rows, nav, [B_UP] if rel else [], [B_NEWFILE, B_NEWDIR], [B_UPLOAD, B_FILEZIP], [B_FREFRESH], NAV))


async def show_file(update, context, pid, rel):
    path = safe_path(pid, rel)
    size = path.stat().st_size
    context.user_data.update(screen="file", file=rel)
    preview = "বড় বা বাইনারি ফাইল, দেখতে ডাউনলোড করুন।"
    if size <= 128 * 1024:
        data = path.read_bytes()
        if b"\0" not in data:
            preview = data.decode("utf-8", errors="replace")[:2500] or "(খালি ফাইল)"
    await say(update, f"📄 <b>{esc(rel)}</b>\n{size:,} bytes\n<pre>{esc(preview)}</pre>", FILE_KB)


async def ask(update, context, action, prompt):
    context.user_data["wait"] = action
    await say(update, prompt, CANCEL_KB)


async def send_path(update, path, filename):
    if path.stat().st_size == 0:
        return await say(update, "ফাইলটি খালি, তাই পাঠানো যাচ্ছে না।")
    if path.stat().st_size > MAX_SEND_MB * 1024**2:
        return await say(update, f"❌ ফাইলটি {MAX_SEND_MB} MB-এর বড়, টেলিগ্রামে পাঠানো যাবে না।")
    with path.open("rb") as f:
        await update.effective_message.reply_document(f, filename=filename)


async def send_zip(update, pid):
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / f"project_{pid}.zip"
        await asyncio.to_thread(make_zip, pid, out)
        await send_path(update, out, out.name)


# =============================== কাজ ===============================
async def run_and_report(update, context, pid, action):
    ok, msg = await asyncio.to_thread(action, pid)
    if ok:
        await asyncio.sleep(2)          # সাথে সাথে ক্র্যাশ করলে ধরা পড়বে
        if not is_running(pid):
            code = PROJECTS[pid].get("last_exit")
            title = "✅ প্রোগ্রাম চলে শেষ হয়েছে" if code == 0 else "❌ চালু হয়েই বন্ধ হয়ে গেছে"
            await say(update, f"{title}\n<pre>{esc(tail_log(pid, 1500))}</pre>")
            return await show_project(update, context, pid)
    await say(update, ("✅ " if ok else "ℹ️ ") + esc(msg))
    await show_project(update, context, pid)


def find_requirements(pid):
    folder = project_dir(pid)
    main_dir = safe_path(pid, PROJECTS[pid]["main_file"]).parent
    for base in (main_dir, folder):
        if (base / "requirements.txt").is_file():
            return base / "requirements.txt"
    return None


# import নাম → pip প্যাকেজ নাম
PIP_NAMES = {
    "telegram": "python-telegram-bot", "telebot": "pyTelegramBotAPI", "cv2": "opencv-python-headless",
    "PIL": "Pillow", "bs4": "beautifulsoup4", "yaml": "PyYAML", "dotenv": "python-dotenv",
    "sklearn": "scikit-learn", "Crypto": "pycryptodome", "discord": "discord.py", "fitz": "PyMuPDF",
    "dateutil": "python-dateutil", "jwt": "PyJWT", "serial": "pyserial", "docx": "python-docx",
    "pptx": "python-pptx", "googleapiclient": "google-api-python-client", "nacl": "PyNaCl",
    "OpenSSL": "pyOpenSSL", "speech_recognition": "SpeechRecognition", "attr": "attrs",
    "google": "protobuf", "MySQLdb": "mysqlclient", "psycopg2": "psycopg2-binary", "github": "PyGithub",
}


def scan_packages(pid):
    """কোডের import দেখে কোন প্যাকেজ নেই তা বের করে।"""
    folder = project_dir(pid)
    skip = {"venv", ".venv", "__pycache__", "site-packages"}
    local, found = set(), set()
    for path in folder.rglob("*"):
        parts = path.relative_to(folder).parts
        if skip & set(parts):
            continue
        local.add(path.stem)
        if path.suffix != ".py" or not path.is_file():
            continue
        try:
            tree = ast.parse(path.read_bytes())
        except (SyntaxError, ValueError):
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                found.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                found.add(node.module.split(".")[0])
    missing = found - local - set(sys.stdlib_module_names)
    return sorted({PIP_NAMES.get(m, m) for m in missing if importlib.util.find_spec(m) is None})


def pip_run(pid, args):
    """pip-এর আউটপুট সরাসরি লগে যায়, তাই 📜 Logs-এ লাইভ দেখা যায়।"""
    left = DEADLINES.get(pid, time.time() + INSTALL_LIMIT) - time.time()
    if left <= 0:
        return False, "timeout"
    cmd = [sys.executable, "-m", "pip", "install", "--no-input", "--prefer-binary",
           "--disable-pip-version-check", "--progress-bar", "off", "--timeout", "30", "--retries", "2",
           "--upgrade", "--target", str(LIBS_DIR / pid), *args]
    write_log(pid, f"\n[{now()}] pip install {' '.join(args)}\n")
    with open(log_path(pid), "ab") as out:
        proc = subprocess.Popen(cmd, cwd=str(project_dir(pid)), stdin=subprocess.DEVNULL,
                                stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            code = proc.wait(timeout=left)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
            out.write("\n⏱ সময় শেষ, ইনস্টল বন্ধ করা হলো\n".encode())
            return False, "timeout"
    return code == 0, ""


def missing_requirements(req):
    """যেগুলো আগে থেকে নেই শুধু সেগুলো ফেরত দেয়। জটিল ফাইল হলে পুরোটা ইনস্টল।"""
    missing = []
    for line in req.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        line = line.split(" #")[0].strip()
        if not line or line.startswith("#"):
            continue
        try:
            r = Requirement(line)
        except Exception:
            return ["-r", str(req)]
        if r.marker and not r.marker.evaluate():
            continue
        try:
            ok = not r.url and not r.extras and r.specifier.contains(
                importlib.metadata.version(r.name), prereleases=True)
        except importlib.metadata.PackageNotFoundError:
            ok = False
        if not ok:
            missing.append(line)
    return missing


async def install_modules(pid):
    req = find_requirements(pid)
    if req:
        items = await asyncio.to_thread(missing_requirements, req)
    else:
        items = await asyncio.to_thread(scan_packages, pid)
    if not items:
        return True, []
    ok, _ = await asyncio.to_thread(pip_run, pid, items)
    if ok:
        return True, []
    if items[0] == "-r":
        return False, ["requirements.txt"]
    failed = []                      # একটা ভুল হলে বাকিগুলো যেন আটকে না যায়
    for name in items:
        ok, _ = await asyncio.to_thread(pip_run, pid, [name])
        if not ok:
            failed.append(name)
    return not failed, failed


STAGES = ["Scanning Files", "Checking Modules", "Linking Libraries", "Securing Container", "Booting Engine"]


def frame(pid, percent, tick):
    done = percent // 10
    spin = "◐◓◑◒"[tick % 4]
    stage = STAGES[min(len(STAGES) - 1, percent * len(STAGES) // 100)]
    return (f"┏━━⟦ <b>⚡ 𝙳𝙴𝙿𝙻𝙾𝚈𝙸𝙽𝙶</b> ⟧  <code>#{pid}</code>\n"
            f"┃ {spin} {stage}...\n"
            f"┃ {'█' * done}{'░' * (10 - done)}  {percent}%\n"
            "┗━━━━━━━━━━━━━━▣")


async def safe_edit(msg, text):
    try:
        await msg.edit_text(text, parse_mode="HTML")
    except Exception:
        pass                         # রেট লিমিট হলে এই ফ্রেম বাদ যাবে


async def animate(msg, pid, job):
    """১২ সেকেন্ডের অ্যানিমেশন। কাজ আগে শেষ হলেও পুরোটা দেখায়।"""
    for tick in range(10):
        await safe_edit(msg, frame(pid, min(95, (tick + 1) * 10), tick))
        await asyncio.sleep(ANIM_SECONDS / 10)


def waiting_view(pid, seconds):
    last = (tail_log(pid, 600).splitlines() or [""])[-1][:90]
    return (f"┏━━⟦ <b>📦 𝙸𝙽𝚂𝚃𝙰𝙻𝙻𝙸𝙽𝙶</b> ⟧  <code>#{pid}</code>\n"
            f"┃ নতুন মডিউল নামছে... {seconds} সেকেন্ড\n"
            f"┃ <code>{esc(last)}</code>\n"
            f"┗━━ বিস্তারিত: {B_LOGS}")


async def install_job(msg, pid):
    started = time.time()
    DEADLINES[pid] = started + INSTALL_LIMIT
    try:
        job = asyncio.create_task(install_modules(pid))
        await animate(msg, pid, job)
        while not job.done():        # 99%-এ আটকে না থেকে আসল অবস্থা দেখায়
            await safe_edit(msg, waiting_view(pid, int(time.time() - started)))
            await asyncio.wait({job}, timeout=4)
        ok, failed = await job
        if ok:
            text = (f"┏━━⟦ <b>✅ 𝚂𝚈𝚂𝚃𝙴𝙼 𝚁𝙴𝙰𝙳𝚈</b> ⟧  <code>#{pid}</code>\n"
                    f"┃ ██████████  100%\n┃ এখন {B_START} চাপুন\n┗━━━━━━━━━━━━━━▣")
        else:
            text = (f"⚠️ <code>#{pid}</code> এই মডিউল ইনস্টল হয়নি: {esc(', '.join(failed)[:800])}\n"
                    f"তবুও {B_START} চাপতে পারেন। কারণ দেখতে {B_LOGS} চাপুন।")
        await safe_edit(msg, text)
    except Exception as e:
        await safe_edit(msg, f"❌ ইনস্টল ব্যর্থ: {esc(str(e)[:500])}")
    finally:
        INSTALLING.discard(pid)
        DEADLINES.pop(pid, None)


async def start_install(update, context, pid):
    if pid in INSTALLING:
        return await say(update, "⏳ ইনস্টল চলছে, একটু অপেক্ষা করুন।")
    INSTALLING.add(pid)
    msg = await update.effective_message.reply_text(frame(pid, 0, 0), parse_mode="HTML")
    context.application.create_task(install_job(msg, pid))


async def handle_input(update, context, pid, action, raw):
    """ব্যবহারকারীর কাছ থেকে চাওয়া নাম বা লেখা প্রসেস করে।"""
    ud = context.user_data
    text = raw.strip()
    cwd = ud.get("cwd", "")
    in_cwd = lambda name: f"{cwd}/{name}" if cwd else name

    if action in ("content", "edit"):
        if len(raw) >= 4000:
            return await say(update, "⚠️ লেখাটি অনেক বড়, টেলিগ্রাম ভেঙে ফেলতে পারে। ফাইল হিসেবে পাঠান।", CANCEL_KB)
        rel = ud["file"]
        dest = safe_path(pid, rel)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(raw, encoding="utf-8")
        ud.pop("wait")
        await say(update, f"✅ সেভ হয়েছে: {esc(rel)}")
    elif action == "newfile":
        dest = safe_path(pid, in_cwd(text))
        if dest.exists():
            raise ValueError("এই নামে আগে থেকেই আছে, অন্য নাম দিন")
        ud["file"] = in_cwd(text)
        return await ask(update, context, "content", "✍️ এবার ফাইলের লেখা পাঠান (অথবা ফাইল পাঠান)।")
    elif action == "newdir":
        safe_path(pid, in_cwd(text)).mkdir(parents=True)
        ud.pop("wait")
        await say(update, f"✅ ফোল্ডার তৈরি: {esc(text)}")
    elif action == "rename":
        old = safe_path(pid, ud["file"])
        parent = PurePosixPath(ud["file"]).parent
        new_rel = (parent / text).as_posix()
        new = safe_path(pid, new_rel)
        if new.exists():
            raise ValueError("এই নামে আগে থেকেই আছে, অন্য নাম দিন")
        new.parent.mkdir(parents=True, exist_ok=True)
        old.rename(new)
        if PROJECTS[pid]["main_file"] == ud["file"]:
            PROJECTS[pid]["main_file"] = new.relative_to(project_dir(pid)).as_posix()
            save_db()
        ud.pop("wait")
        await say(update, f"✅ নতুন নাম: {esc(text)}")
    elif action == "main":
        path = safe_path(pid, text)
        if path.suffix.lower() != ".py" or not path.is_file():
            raise ValueError("এই নামে কোনো .py ফাইল নেই")
        PROJECTS[pid]["main_file"] = path.relative_to(project_dir(pid)).as_posix()
        save_db()
        await say(update, "✅ মেইন ফাইল সেট হয়েছে")
        return await show_project(update, context, pid)
    await show_files(update, context, pid, cwd)


async def route(update, context, raw):
    if context.user_data.get("screen") != "terminal":
        if raw.strip() != B_LOGS:          # Logs চাপলে show_logs পুরোনো বক্স মুছে দেয়
            await stop_live()
    elif raw.strip() in (B_HOME, B_PMENU):
        await stop_live()
    ud = context.user_data
    text = raw.strip()
    pid = ud.get("pid")
    if pid not in PROJECTS:
        pid = None
    screen, wait = ud.get("screen"), ud.get("wait")

    # ---- যেকোনো জায়গা থেকে ----
    pages = {B_STORAGE: show_storage, B_SETTINGS: show_settings, B_SHELL: show_shell, B_HOME: show_home, B_HELP: show_help, B_SERVER: show_server, B_LIST: show_projects}
    if text in pages:
        return await pages[text](update, context)
    if text == B_NEW:
        ud.clear()
        return await say(update, f"➕ .zip বা .py ফাইল পাঠান (সর্বোচ্চ {MAX_UPLOAD_MB} MB)।", kb([B_LIST, B_HOME]))
    if text == B_CANCEL:
        ud.pop("wait", None)
        if pid and screen in ("files", "file"):
            return await show_files(update, context, pid, ud.get("cwd", ""))
        return await show_project(update, context, pid) if pid else await show_home(update, context)

    if wait and pid:
        return await handle_input(update, context, pid, wait, raw)

    # ---- শেল ----
    if screen == "shell":
        if SHELL["busy"]:
            return await say(update, "⏳ আগের কমান্ড এখনো চলছে।", SHELL_KB)
        SHELL["busy"] = True
        context.application.create_task(shell_job(update, SHORTCUTS.get(text, text)))
        return

    # ---- টার্মিনাল ----
    if screen == "terminal" and pid:
        if text == B_PMENU:
            return await show_project(update, context, pid)
        if text == B_CTRLC:
            ok = signal_project(pid, signal.SIGINT)
        else:
            ok = send_input(pid, "" if text == B_ENTER else raw)
        if not ok:
            await say(update, "ℹ️ প্রজেক্ট বন্ধ হয়ে গেছে।")
            return await show_project(update, context, pid)
        await asyncio.sleep(0.5)
        return await show_logs(update, context, pid)

    match = re.match(r"^(?:🟢|⚪) (\d+) ·", text)
    if match and match.group(1) in PROJECTS:
        return await show_project(update, context, match.group(1))
    if screen == "list" and text in (B_PREVP, B_NEXTP):
        return await show_projects(update, context, ud.get("page", 0) + (1 if text == B_NEXTP else -1))
    if pid and text == B_PMENU:
        return await show_project(update, context, pid)
    if pid and text in (B_BACKFILES, B_CANCELFILE):
        return await show_files(update, context, pid, ud.get("cwd", ""), ud.get("fpage", 0))
    if pid and text == B_CANCELDEL:
        return await show_project(update, context, pid)
    if not pid:
        return await say(update, "🤔 বুঝতে পারিনি। নিচের বাটন ব্যবহার করুন।", HOME_KB)

    # ---- ফাইল ----
    if screen == "files":
        cwd, page = ud.get("cwd", ""), ud.get("fpage", 0)
        if text in ud.get("files", {}):
            rel = ud["files"][text]
            if safe_path(pid, rel).is_dir():
                return await show_files(update, context, pid, rel)
            return await show_file(update, context, pid, rel)
        if text in (B_PREV, B_NEXT):
            return await show_files(update, context, pid, cwd, page + (1 if text == B_NEXT else -1))
        if text == B_UP:
            parent = PurePosixPath(cwd).parent.as_posix()
            return await show_files(update, context, pid, "" if parent == "." else parent)
        if text == B_NEWFILE:
            return await ask(update, context, "newfile", "📄 ফাইলের নাম দিন (যেমন: config.json)")
        if text == B_NEWDIR:
            return await ask(update, context, "newdir", "📁 ফোল্ডারের নাম দিন")
        if text == B_FREFRESH:
            return await show_files(update, context, pid, cwd, page)
        if text == B_FILEZIP:
            return await send_zip(update, pid)
        if text == B_UPLOAD:
            return await ask(update, context, "upload", "📤 ফাইল পাঠান, এই ফোল্ডারে রাখা হবে।")

    if screen == "file" and ud.get("file"):
        rel = ud["file"]
        if text == B_GET:
            path = safe_path(pid, rel)
            return await send_path(update, path, path.name)
        if text == B_EDIT:
            return await ask(update, context, "edit", "✏️ পুরো নতুন লেখা পাঠান, অথবা নতুন ফাইল পাঠান।")
        if text == B_RENAME:
            return await ask(update, context, "rename", "🔤 নতুন নাম দিন")
        if text == B_RMFILE:
            ud["screen"] = "confirm_file"
            return await say(update, f"⚠️ <b>{esc(rel)}</b> মুছে ফেলবেন?", kb([B_YESFILE, B_CANCELFILE], [B_BACKFILES]))

    if screen == "confirm_file" and text == B_YESFILE:
        safe_path(pid, ud["file"]).unlink(missing_ok=True)
        await say(update, "✅ ফাইল মুছে ফেলা হয়েছে")
        return await show_files(update, context, pid, ud.get("cwd", ""))

    if screen == "confirm_project" and text == B_YES:
        await asyncio.to_thread(delete_project, pid)
        await say(update, f"✅ প্রজেক্ট #{pid} মুছে ফেলা হয়েছে")
        return await show_projects(update, context)

    # ---- প্রজেক্ট ----
    if text == B_START:
        return await run_and_report(update, context, pid, start_project)
    if text == B_RESTART:
        return await run_and_report(update, context, pid, restart_project)
    if text in (B_STOP, B_FORCE):
        ok, msg = await asyncio.to_thread(stop_project, pid, text == B_FORCE)
        await say(update, ("✅ " if ok else "ℹ️ ") + msg)
        return await show_project(update, context, pid)
    if text == B_LOGS:
        return await show_logs(update, context, pid)
    if text == B_LOGFILE:
        if not log_path(pid).exists():
            return await say(update, "এখনো কোনো লগ নেই।")
        return await send_path(update, log_path(pid), f"project_{pid}.log")
    if text == B_TERM:
        if not is_running(pid):
            return await say(update, "ℹ️ আগে প্রজেক্ট চালু করুন।", project_kb(pid))
        ud["screen"] = "terminal"
        await say(update, "┏━━⟦ <b>⌨️ 𝙻𝙸𝚅𝙴 𝚃𝙴𝚁𝙼𝙸𝙽𝙰𝙻</b> ⟧\nযা লিখবেন তা সরাসরি প্রোগ্রামে যাবে।", TERM_KB)
        return await show_logs(update, context, pid)
    if text == B_FILES:
        return await show_files(update, context, pid)
    if text == B_REQ:
        return await start_install(update, context, pid)
    if text.startswith("♻️"):
        p = PROJECTS[pid]
        p["autorestart"] = not p.get("autorestart")
        p["desired"] = is_running(pid)
        CRASHES.pop(pid, None)
        save_db()
        return await say(update, f"♻️ অটো রিস্টার্ট {'চালু' if p['autorestart'] else 'বন্ধ'} হয়েছে", project_kb(pid))
    if text == B_MAIN:
        return await ask(update, context, "main",
                         f"বর্তমান: <code>{esc(PROJECTS[pid]['main_file'])}</code>\nনতুন .py ফাইলের path দিন।")
    if text == B_ZIP:
        return await send_zip(update, pid)
    if text == B_RES:
        return await show_resources(update, context, pid)
    if text == B_DELETE:
        ud["screen"] = "confirm_project"
        return await say(update, f"⚠️ <b>{esc(PROJECTS[pid]['name'])}</b> পুরোপুরি মুছে ফেলবেন?", kb([B_YES, B_CANCELDEL], [B_HOME]))

    await say(update, "🤔 বুঝতে পারিনি। নিচের বাটন ব্যবহার করুন।", project_kb(pid))


# =============================== হ্যান্ডলার ===============================
def owner_only(func):
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        chat = update.effective_chat
        if not update.effective_message:
            return
        if not chat or chat.id != OWNER_CHAT_ID:
            return await update.effective_message.reply_text(
                "⛔ এই বট শুধু মালিকের জন্য।", reply_markup=ReplyKeyboardRemove())
        try:
            await func(update, context)
        except Exception as e:
            print(f"❌ {type(e).__name__}: {e}", flush=True)
            await say(update, f"❌ সমস্যা হয়েছে: {esc(str(e)[:500])}\n/menu দিয়ে হোমে ফিরতে পারেন।")
    return wrapper


@owner_only
async def handle_text(update, context):
    await route(update, context, update.effective_message.text or "")


@owner_only
async def handle_document(update, context):
    await stop_live()
    doc = update.effective_message.document
    if doc.file_size and doc.file_size > MAX_UPLOAD_MB * 1024**2:
        return await say(update, f"❌ ফাইল অনেক বড়। সর্বোচ্চ {MAX_UPLOAD_MB} MB।")
    filename = Path(doc.file_name or "upload.bin").name
    await say(update, "⏳ ফাইল নিচ্ছি...")
    tg_file = await context.bot.get_file(doc.file_id)
    data = bytes(await tg_file.download_as_bytearray())

    ud = context.user_data
    pid, wait = ud.get("pid"), ud.get("wait")
    if pid in PROJECTS and wait in ("upload", "edit", "content"):
        cwd = ud.get("cwd", "")
        rel = (f"{cwd}/{filename}" if cwd else filename) if wait == "upload" else ud["file"]
        dest = safe_path(pid, rel)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        ud.pop("wait")
        write_log(pid, f"\n[{now()}] ফাইল আপলোড: {rel}\n")
        await say(update, f"✅ সেভ হয়েছে: {esc(rel)}")
        await show_files(update, context, pid, cwd)
        if dest.suffix == ".py" or dest.name == "requirements.txt":
            await start_install(update, context, pid)
        return

    pid = await asyncio.to_thread(new_project, filename, data)
    await say(update, f"✅ <b>𝙿𝚁𝙾𝙹𝙴𝙲𝚃 𝙳𝙴𝙿𝙻𝙾𝚈𝙴𝙳</b>\nমেইন ফাইল: <code>{esc(PROJECTS[pid]['main_file'])}</code>")
    await show_project(update, context, pid)
    await start_install(update, context, pid)


@owner_only
async def start_cmd(update, context):
    await show_home(update, context)


@owner_only
async def help_cmd(update, context):
    await show_help(update, context)


@owner_only
async def projects_cmd(update, context):
    await show_projects(update, context, 0)


@owner_only
async def shell_cmd(update, context):
    await show_shell(update, context)


@owner_only
async def status_cmd(update, context):
    await show_server(update, context)


async def post_init(app):
    await app.bot.set_my_commands([
        ("menu", "হোম মেনু"), ("projects", "আমার প্রজেক্ট"),
        ("status", "সার্ভার"), ("shell", "লিনাক্স শেল"), ("help", "সাহায্য")])
    me = await app.bot.get_me()
    for pid, p in list(PROJECTS.items()):
        if p.get("desired"):               # রিডিপ্লয়ের আগে যা চলছিল
            try:
                start_project(pid)
            except Exception as e:
                print(f"⚠️ #{pid} অটো স্টার্ট ব্যর্থ: {e}", flush=True)
    try:
        await app.bot.set_my_name("TYNEX VPS")
    except Exception as e:
        print(f"⚠️ নাম সেট হয়নি: {e}", flush=True)
    print(f"✅ TYNEX VPS চালু: @{me.username} — টেলিগ্রামে /start দিন", flush=True)


async def post_shutdown(app):
    await stop_live()
    for pid in list(RUNTIMES):
        stop_project(pid, keep=True)


def build_app():
    app = (Application.builder().token(BOT_TOKEN)
           .post_init(post_init).post_shutdown(post_shutdown).build())
    for name, func in (("start", start_cmd), ("menu", start_cmd), ("cancel", start_cmd),
                       ("help", help_cmd), ("projects", projects_cmd), ("status", status_cmd), ("shell", shell_cmd)):
        app.add_handler(CommandHandler(name, func))
    app.add_handler(MessageHandler(filters.Document.ALL, handle_document))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    return app


# =============================== Health ===============================
class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        ok = self.path in ("/", "/health", "/healthz")
        payload = b'{"status":"ok","service":"TYNEX VPS"}' if ok else b"Not Found"
        self.send_response(200 if ok else 404)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, fmt, *args):
        pass


def start_health_server():
    port = int(os.getenv("PORT", "8080"))
    server = ThreadingHTTPServer(("0.0.0.0", port), HealthHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"✅ Health endpoint: port {port}", flush=True)


load_db()

if __name__ == "__main__":
    if not BOT_TOKEN or OWNER_CHAT_ID <= 0:
        sys.exit("❌ BOT_TOKEN ও OWNER_CHAT_ID variable সেট করুন")
    try:
        start_health_server()
    except OSError as e:
        print(f"⚠️ Health server চালু হয়নি: {e}", flush=True)
    build_app().run_polling(drop_pending_updates=True, allowed_updates=Update.ALL_TYPES)
