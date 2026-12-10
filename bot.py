import asyncio
import datetime
import html
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path
from typing import Dict, List, Optional

from flask import Flask, jsonify
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# =========================================================
# SANSKARI HOSTER — OWNER-ONLY 24/7 BOT CONTROL CENTER
# =========================================================
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
OWNER_ID = int(os.getenv("OWNER_ID", "8283878643"))
PORT = int(os.getenv("PORT", "10000"))

# Baad mein naya private storage/backup channel banakar ID daal sakte hain (e.g. -1001234567890)
STORAGE_CHANNEL_ID = os.getenv("STORAGE_CHANNEL_ID", "").strip()
STORAGE_CHAT_ID: Optional[int] = int(STORAGE_CHANNEL_ID) if STORAGE_CHANNEL_ID else None

BASE_DIR = Path(__file__).resolve().parent
WORKSPACES_DIR = BASE_DIR / "hosted_bots"
STATE_FILE = BASE_DIR / "hoster_state.json"
HOST_LOG_FILE = BASE_DIR / "sanskari_hoster.log"

WORKSPACES_DIR.mkdir(parents=True, exist_ok=True)
HOST_LOG_FILE.touch(exist_ok=True)

IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
START_TIME = time.time()

RUNTIME: Dict[str, dict] = {}
STATE_LOCK = threading.Lock()
APP_REF: Optional[Application] = None
MAIN_LOOP: Optional[asyncio.AbstractEventLoop] = None


def now_ist() -> str:
    return datetime.datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")


def append_host_log(line: str) -> None:
    entry = f"[{now_ist()}] {line}\n"
    try:
        with open(HOST_LOG_FILE, "a", encoding="utf-8", errors="replace") as f:
            f.write(entry)
    except Exception:
        pass


def tail_file(path: Path, max_lines: int = 25, max_chars: int = 2600) -> str:
    if not path.exists():
        return "No log data available yet."
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()[-max_lines:]
        text = "".join(lines).strip()
        if not text:
            return "Log file is currently empty."
        if len(text) > max_chars:
            text = "...(truncated)\n" + text[-max_chars:]
        return text
    except Exception as e:
        return f"Log read error: {e}"


def load_state() -> dict:
    with STATE_LOCK:
        if not STATE_FILE.exists():
            return {"bots": {}, "backup_msg_id": None}
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if "bots" not in data or not isinstance(data["bots"], dict):
                data["bots"] = {}
            return data
        except Exception:
            return {"bots": {}, "backup_msg_id": None}


def save_state(data: dict) -> None:
    with STATE_LOCK:
        tmp = STATE_FILE.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        os.replace(tmp, STATE_FILE)


def slugify_id(name: str) -> str:
    clean = re.sub(r"[^a-zA-Z0-9_-]+", "_", name.strip().lower()).strip("_")
    base = clean[:24] if clean else "bot"
    state = load_state()
    if base not in state["bots"]:
        return base
    idx = 2
    while f"{base}_{idx}" in state["bots"]:
        idx += 1
    return f"{base}_{idx}"


def bot_dir(bot_id: str) -> Path:
    d = WORKSPACES_DIR / bot_id
    d.mkdir(parents=True, exist_ok=True)
    return d


def bot_live_log_path(bot_id: str) -> Path:
    return bot_dir(bot_id) / "live.log"


def bot_err_log_path(bot_id: str) -> Path:
    return bot_dir(bot_id) / "error.log"


def append_bot_log(bot_id: str, text: str, is_error: bool = False) -> None:
    stamped = f"[{now_ist()}] {text}\n"
    try:
        with open(bot_live_log_path(bot_id), "a", encoding="utf-8", errors="replace") as f:
            f.write(stamped)
        if is_error:
            with open(bot_err_log_path(bot_id), "a", encoding="utf-8", errors="replace") as ef:
                ef.write(stamped)
    except Exception:
        pass


def detect_entry_file(folder: Path) -> Optional[str]:
    priority = ["bot.py", "main.py", "app.py", "run.py", "start.py"]
    for fname in priority:
        if (folder / fname).is_file():
            return fname
    py_files = sorted(
        [p.name for p in folder.glob("*.py") if p.is_file() and not p.name.startswith("host_")]
    )
    return py_files[0] if py_files else None


def human_size(num_bytes: int) -> str:
    units = ["B", "KB", "MB", "GB"]
    size = float(num_bytes)
    for u in units:
        if size < 1024 or u == units[-1]:
            return f"{size:.1f} {u}" if u != "B" else f"{int(size)} B"
        size /= 1024.0
    return f"{num_bytes} B"


def list_bot_files(folder: Path) -> dict:
    skip_dirs = {"__pycache__", ".git", "venv", ".venv", "node_modules"}
    skip_internal = {"live.log", "error.log"}
    files_info = []
    total_size = 0

    for root, dirs, files in os.walk(folder):
        dirs[:] = sorted([d for d in dirs if d not in skip_dirs])
        for fname in sorted(files):
            if fname in skip_internal:
                continue
            full = Path(root) / fname
            try:
                sz = full.stat().st_size
            except OSError:
                sz = 0
            rel = full.relative_to(folder).as_posix()
            files_info.append({"path": rel, "size": sz})
            total_size += sz

    return {"files": files_info, "total_size": total_size}


def build_bot_env(bot_cfg: dict) -> dict:
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    env_vars = bot_cfg.get("env_vars", {})
    if isinstance(env_vars, dict):
        for k, v in env_vars.items():
            env[str(k)] = str(v)
    return env


def write_env_file(folder: Path, env_vars: dict) -> None:
    lines = [f"{k}={v}" for k, v in env_vars.items()]
    (folder / ".env").write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")


async def send_owner_alert(
    bot_id: str,
    bot_name: str,
    event_title: str,
    detail_line: str,
    log_snippet: str,
) -> None:
    if APP_REF is None or MAIN_LOOP is None:
        return
    msg = (
        f"🚨 <b>SANSKARI HOSTER ALERT</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🤖 <b>Bot:</b> <code>{html.escape(bot_name)}</code> (<code>{html.escape(bot_id)}</code>)\n"
        f"📌 <b>Event:</b> {html.escape(event_title)}\n"
        f"🕒 <b>Time:</b> <code>{html.escape(now_ist())}</code>\n"
        f"ℹ️ <b>Info:</b> <code>{html.escape(detail_line)}</code>\n\n"
        f"📜 <b>Live / Error Log:</b>\n"
        f"<pre><code>{html.escape(log_snippet)}</code></pre>"
    )
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🔁 Restart Bot", callback_data=f"restart:{bot_id}"),
                InlineKeyboardButton("📜 Full Live Log", callback_data=f"livelog_bot:{bot_id}"),
            ],
            [
                InlineKeyboardButton("🚨 Error Log", callback_data=f"errlog_bot:{bot_id}"),
                InlineKeyboardButton("📂 Bot Panel", callback_data=f"openbot:{bot_id}:0"),
            ],
        ]
    )
    try:
        await APP_REF.bot.send_message(
            chat_id=OWNER_ID,
            text=msg,
            parse_mode=ParseMode.HTML,
            reply_markup=keyboard,
        )
    except Exception as e:
        append_host_log(f"Failed to send DM alert for {bot_id}: {e}")


def _schedule_state_error_update(bot_id: str, line: str) -> None:
    if MAIN_LOOP is None or MAIN_LOOP.is_closed():
        return

    def _update():
        st = load_state()
        bcfg = st["bots"].get(bot_id)
        if bcfg is not None:
            bcfg["last_error_time"] = now_ist()
            bcfg["last_error"] = line[-300:]
            save_state(st)

    try:
        MAIN_LOOP.call_soon_threadsafe(_update)
    except Exception:
        pass


async def _stream_process_output(bot_id: str, proc: subprocess.Popen) -> None:
    state = load_state()
    bot_name = state["bots"].get(bot_id, {}).get("name", bot_id)
    loop = asyncio.get_running_loop()

    def _read_stream(stream, is_err: bool):
        if stream is None:
            return
        try:
            for raw_line in iter(stream.readline, b""):
                line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                if not line:
                    continue
                lower = line.lower()
                err_flag = is_err or any(
                    tok in lower
                    for tok in ("traceback (most recent call last)", "error:", "exception:", "critical:")
                )
                append_bot_log(bot_id, line, is_error=err_flag)
                if err_flag:
                    _schedule_state_error_update(bot_id, line)
        except Exception:
            pass
        finally:
            try:
                stream.close()
            except Exception:
                pass

    t_out = threading.Thread(target=_read_stream, args=(proc.stdout, False), daemon=True)
    t_err = threading.Thread(target=_read_stream, args=(proc.stderr, True), daemon=True)
    t_out.start()
    t_err.start()

    exit_code = await loop.run_in_executor(None, proc.wait)
    t_out.join(timeout=2)
    t_err.join(timeout=2)

    rt = RUNTIME.get(bot_id, {})
    intentional_stop = rt.get("intentional_stop", False)
    RUNTIME.pop(bot_id, None)

    st = load_state()
    bcfg = st["bots"].get(bot_id)
    if not bcfg:
        return

    bcfg["pid"] = None
    if intentional_stop:
        bcfg["status"] = "OFF"
        append_bot_log(bot_id, f"Bot stopped manually (exit code {exit_code}).")
        save_state(st)
        return

    bcfg["status"] = "ERROR"
    bcfg["last_error_time"] = now_ist()
    bcfg["crash_count"] = int(bcfg.get("crash_count", 0)) + 1
    err_msg = f"Process exited unexpectedly with code {exit_code}."
    bcfg["last_error"] = err_msg
    append_bot_log(bot_id, err_msg, is_error=True)
    append_host_log(f"Child bot '{bot_name}' ({bot_id}) crashed with exit code {exit_code}.")
    save_state(st)

    snippet = tail_file(bot_err_log_path(bot_id), max_lines=15, max_chars=1800)
    if "No log data available yet." in snippet or "Log file is currently empty." in snippet:
        snippet = tail_file(bot_live_log_path(bot_id), max_lines=15, max_chars=1800)

    await send_owner_alert(
        bot_id=bot_id,
        bot_name=bot_name,
        event_title="BOT STOPPED / CRASHED",
        detail_line=f"Exit Code: {exit_code} | Crashes: {bcfg['crash_count']}",
        log_snippet=snippet,
    )


async def start_child_bot(bot_id: str) -> tuple[bool, str]:
    state = load_state()
    bcfg = state["bots"].get(bot_id)
    if not bcfg:
        return False, "Bot not found."

    await stop_child_bot(bot_id, mark_off=False)

    folder = bot_dir(bot_id)
    entry = bcfg.get("entry_file") or detect_entry_file(folder)
    if not entry or not (folder / entry).is_file():
        bcfg["status"] = "ERROR"
        bcfg["last_error_time"] = now_ist()
        bcfg["last_error"] = "Entry file (.py) not found in bot folder."
        save_state(state)
        append_bot_log(bot_id, bcfg["last_error"], is_error=True)
        return False, "No runnable `.py` file found."

    bcfg["entry_file"] = entry
    write_env_file(folder, bcfg.get("env_vars", {}))

    req_file = folder / "requirements.txt"
    if req_file.is_file():
        append_bot_log(bot_id, "Installing dependencies from requirements.txt...")
        try:
            pip_proc = await asyncio.get_running_loop().run_in_executor(
                None,
                lambda: subprocess.run(
                    [sys.executable, "-m", "pip", "install", "--no-cache-dir", "-r", "requirements.txt"],
                    cwd=str(folder),
                    capture_output=True,
                    text=True,
                    timeout=240,
                ),
            )
        except Exception as e:
            pip_proc = None
            err_out = str(e)
        if pip_proc is None or pip_proc.returncode != 0:
            if pip_proc is not None:
                err_out = (pip_proc.stderr or pip_proc.stdout or "pip install failed").strip()[-800:]
            bcfg["status"] = "ERROR"
            bcfg["last_error_time"] = now_ist()
            bcfg["last_error"] = err_out
            save_state(state)
            append_bot_log(bot_id, f"Dependency error:\n{err_out}", is_error=True)
            await send_owner_alert(
                bot_id=bot_id,
                bot_name=bcfg["name"],
                event_title="DEPENDENCY INSTALL ERROR",
                detail_line=f"Entry: {entry}",
                log_snippet=err_out,
            )
            return False, f"Dependency install failed:\n{err_out[-400:]}"

    proc = subprocess.Popen(
        [sys.executable, "-u", entry],
        cwd=str(folder),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=build_bot_env(bcfg),
    )

    task = asyncio.create_task(_stream_process_output(bot_id, proc))
    RUNTIME[bot_id] = {"proc": proc, "task": task, "intentional_stop": False}

    bcfg["status"] = "ON"
    bcfg["pid"] = proc.pid
    bcfg["last_started"] = now_ist()
    bcfg["last_error"] = ""
    save_state(state)
    append_bot_log(bot_id, f"Started '{bcfg['name']}' using {entry} (PID {proc.pid}).")
    append_host_log(f"Started bot '{bcfg['name']}' ({bot_id}) PID={proc.pid}.")
    return True, f"Live ({entry}, PID {proc.pid})"


async def stop_child_bot(bot_id: str, mark_off: bool = True) -> tuple[bool, str]:
    rt = RUNTIME.get(bot_id)
    if rt:
        rt["intentional_stop"] = True
        proc: Optional[subprocess.Popen] = rt.get("proc")
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                await asyncio.get_running_loop().run_in_executor(None, lambda: proc.wait(timeout=5))
            except subprocess.TimeoutExpired:
                proc.kill()
        task: Optional[asyncio.Task] = rt.get("task")
        if task and not task.done():
            try:
                await asyncio.wait_for(task, timeout=3)
            except Exception:
                pass
        RUNTIME.pop(bot_id, None)

    state = load_state()
    bcfg = state["bots"].get(bot_id)
    if bcfg:
        bcfg["pid"] = None
        if mark_off:
            bcfg["status"] = "OFF"
            append_bot_log(bot_id, "Turned OFF by owner.")
            append_host_log(f"Stopped bot '{bcfg['name']}' ({bot_id}).")
        save_state(state)
    return True, "Stopped."


async def ingest_github_repo(bot_id: str, repo_url: str) -> tuple[bool, str]:
    url = repo_url.strip()
    if not (url.startswith("https://") or url.startswith("http://")):
        return False, "Please send a valid public GitHub repository URL starting with https://."

    folder = bot_dir(bot_id)
    temp_clone = WORKSPACES_DIR / f"_clone_{bot_id}_{int(time.time())}"
    try:
        res = await asyncio.get_running_loop().run_in_executor(
            None,
            lambda: subprocess.run(
                ["git", "clone", "--depth", "1", url, str(temp_clone)],
                capture_output=True,
                text=True,
                timeout=180,
            ),
        )
        if res.returncode != 0:
            err = (res.stderr or res.stdout or "git clone failed").strip()[-500:]
            return False, f"Git clone failed:\n{err}"

        old_live = bot_live_log_path(bot_id).read_text(encoding="utf-8", errors="replace") if bot_live_log_path(bot_id).exists() else ""
        old_err = bot_err_log_path(bot_id).read_text(encoding="utf-8", errors="replace") if bot_err_log_path(bot_id).exists() else ""

        for item in folder.iterdir():
            if item.is_dir():
                shutil.rmtree(item, ignore_errors=True)
            else:
                item.unlink(missing_ok=True)

        for item in temp_clone.iterdir():
            if item.name == ".git":
                continue
            dest = folder / item.name
            if item.is_dir():
                shutil.copytree(item, dest)
            else:
                shutil.copy2(item, dest)

        if old_live:
            bot_live_log_path(bot_id).write_text(old_live, encoding="utf-8")
        if old_err:
            bot_err_log_path(bot_id).write_text(old_err, encoding="utf-8")

        entry = detect_entry_file(folder)
        state = load_state()
        if bot_id in state["bots"]:
            state["bots"][bot_id]["source_type"] = "GitHub"
            state["bots"][bot_id]["source_ref"] = url
            state["bots"][bot_id]["entry_file"] = entry
            save_state(state)

        append_bot_log(bot_id, f"Fetched code from GitHub: {url} (entry: {entry})")
        return True, f"Cloned successfully. Entry file: `{entry or 'Not found'}`"
    finally:
        if temp_clone.exists():
            shutil.rmtree(temp_clone, ignore_errors=True)


def _safe_extract_zip(zip_path: Path, target_dir: Path) -> None:
    target_resolved = target_dir.resolve()
    with zipfile.ZipFile(zip_path, "r") as zf:
        for member in zf.infolist():
            member_path = (target_dir / member.filename).resolve()
            if not str(member_path).startswith(str(target_resolved)):
                raise ValueError(f"Unsafe zip path detected: {member.filename}")
        zf.extractall(target_dir)

    entries = [p for p in target_dir.iterdir() if p.name not in {"__MACOSX", "live.log", "error.log"}]
    if len(entries) == 1 and entries[0].is_dir():
        wrapper = entries[0]
        for child in list(wrapper.iterdir()):
            dest = target_dir / child.name
            if dest.exists():
                if dest.is_dir():
                    shutil.rmtree(dest, ignore_errors=True)
                else:
                    dest.unlink(missing_ok=True)
            shutil.move(str(child), str(dest))
        shutil.rmtree(wrapper, ignore_errors=True)


async def ingest_uploaded_file(bot_id: str, file_name: str, local_file: Path) -> tuple[bool, str]:
    folder = bot_dir(bot_id)
    old_live = bot_live_log_path(bot_id).read_text(encoding="utf-8", errors="replace") if bot_live_log_path(bot_id).exists() else ""
    old_err = bot_err_log_path(bot_id).read_text(encoding="utf-8", errors="replace") if bot_err_log_path(bot_id).exists() else ""

    try:
        if file_name.lower().endswith(".zip"):
            for item in folder.iterdir():
                if item.is_dir():
                    shutil.rmtree(item, ignore_errors=True)
                else:
                    item.unlink(missing_ok=True)
            _safe_extract_zip(local_file, folder)
            src_type = "ZIP"
        elif file_name.lower().endswith(".py"):
            target_py = folder / file_name
            shutil.copy2(local_file, target_py)
            src_type = "PY File"
        else:
            return False, "Only `.py` or `.zip` bot files are supported."

        if old_live:
            bot_live_log_path(bot_id).write_text(old_live, encoding="utf-8")
        if old_err:
            bot_err_log_path(bot_id).write_text(old_err, encoding="utf-8")

        entry = detect_entry_file(folder)
        state = load_state()
        if bot_id in state["bots"]:
            state["bots"][bot_id]["source_type"] = src_type
            state["bots"][bot_id]["source_ref"] = file_name
            state["bots"][bot_id]["entry_file"] = entry
            save_state(state)

        append_bot_log(bot_id, f"Uploaded {file_name} ({src_type}). Entry: {entry}")
        return True, f"Uploaded `{file_name}`. Entry file: `{entry or 'Not found'}`"
    finally:
        local_file.unlink(missing_ok=True)


def create_bot_zip(bot_id: str) -> Optional[Path]:
    folder = bot_dir(bot_id)
    info = list_bot_files(folder)
    if not info["files"]:
        return None
    out_zip = WORKSPACES_DIR / f"{bot_id}_export.zip"
    with zipfile.ZipFile(out_zip, "w", zipfile.ZIP_DEFLATED) as zf:
        for fitem in info["files"]:
            rel = fitem["path"]
            zf.write(folder / rel, arcname=rel)
    return out_zip


def clean_temp_files() -> str:
    removed = 0
    freed = 0
    for root, dirs, files in os.walk(WORKSPACES_DIR):
        for d in list(dirs):
            if d == "__pycache__" or d.startswith("_clone_"):
                dp = Path(root) / d
                for sub_f in dp.rglob("*"):
                    if sub_f.is_file():
                        try:
                            freed += sub_f.stat().st_size
                        except OSError:
                            pass
                shutil.rmtree(dp, ignore_errors=True)
                removed += 1
        for fn in files:
            if fn.endswith(".pyc") or fn.endswith("_export.zip"):
                fp = Path(root) / fn
                try:
                    freed += fp.stat().st_size
                    fp.unlink(missing_ok=True)
                    removed += 1
                except OSError:
                    pass
    return f"Cleaned {removed} temp items (~{human_size(freed)})."


def is_owner(update: Update) -> bool:
    user = update.effective_user
    return bool(user and user.id == OWNER_ID)


async def silent_non_owner(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_owner(update):
        return


def main_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("➕ New Bot", callback_data="menu:newbot"),
                InlineKeyboardButton("📋 All Bots", callback_data="bots:0"),
            ],
            [
                InlineKeyboardButton("✏️ Edit Bots", callback_data="menu:editbots"),
                InlineKeyboardButton("🚨 Error Logs", callback_data="menu:errors"),
            ],
            [
                InlineKeyboardButton("📜 Host Log", callback_data="menu:hostlog"),
                InlineKeyboardButton("🧹 Clean / Stats", callback_data="menu:stats"),
            ],
            [
                InlineKeyboardButton("▶️ Start All", callback_data="bulk:startall"),
                InlineKeyboardButton("⏹ Kill All", callback_data="bulk:killall"),
            ],
        ]
    )


def source_choice_keyboard(bot_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🔗 GitHub Link", callback_data=f"src:gh:{bot_id}"),
                InlineKeyboardButton("📁 Bot File", callback_data=f"src:file:{bot_id}"),
            ],
            [
                InlineKeyboardButton("🔙 Cancel", callback_data="home"),
            ],
        ]
    )


def bots_list_keyboard(page: int = 0, mode: str = "open") -> tuple[str, InlineKeyboardMarkup]:
    state = load_state()
    bots_dict = state.get("bots", {})
    items = list(bots_dict.items())
    per_page = 10
    total = len(items)
    total_pages = max(1, (total + per_page - 1) // per_page)
    page = max(0, min(page, total_pages - 1))

    start_idx = page * per_page
    chunk = items[start_idx : start_idx + per_page]

    on_count = sum(1 for _, b in items if b.get("status") == "ON")
    off_count = total - on_count

    title_prefix = "✏️ <b>EDIT BOTS</b>" if mode == "edit" else "📋 <b>ALL HOSTED BOTS</b>"
    text = (
        f"{title_prefix}\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"Total: <b>{total}</b> | 🟢 ON: <b>{on_count}</b> | 🔴 OFF/ERR: <b>{off_count}</b>\n"
        f"Page: <b>{page + 1}/{total_pages}</b> (2x2 Grid, max 10/page)"
    )

    rows: List[List[InlineKeyboardButton]] = []
    for i in range(0, len(chunk), 2):
        row: List[InlineKeyboardButton] = []
        for bid, bcfg in chunk[i : i + 2]:
            st = bcfg.get("status", "OFF")
            icon = "🟢" if st == "ON" else ("🚨" if st == "ERROR" else "🔴")
            short_name = bcfg.get("name", bid)[:14]
            cb = f"editpick:{bid}" if mode == "edit" else f"openbot:{bid}:{page}"
            row.append(InlineKeyboardButton(f"{icon} {short_name}", callback_data=cb))
        rows.append(row)

    nav_row: List[InlineKeyboardButton] = []
    if page > 0:
        nav_row.append(InlineKeyboardButton("⬅️ Prev", callback_data=f"bots:{page - 1}:{mode}"))
    nav_row.append(InlineKeyboardButton(f"📄 {page + 1}/{total_pages}", callback_data="noop"))
    if page + 1 < total_pages:
        nav_row.append(InlineKeyboardButton("Next ➡️", callback_data=f"bots:{page + 1}:{mode}"))
    rows.append(nav_row)

    rows.append([InlineKeyboardButton("🏠 Main Menu", callback_data="home")])
    return text, InlineKeyboardMarkup(rows)


def single_bot_keyboard(bot_id: str, page: int = 0) -> tuple[str, InlineKeyboardMarkup]:
    state = load_state()
    bcfg = state["bots"].get(bot_id)
    if not bcfg:
        return "Bot not found.", InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data="bots:0")]])

    status = bcfg.get("status", "OFF")
    is_running = bot_id in RUNTIME and RUNTIME[bot_id].get("proc") and RUNTIME[bot_id]["proc"].poll() is None
    if is_running and status != "ON":
        status = "ON"
    elif not is_running and status == "ON":
        status = "OFF"

    badge = "🟢 RUNNING" if status == "ON" else ("🚨 ERROR" if status == "ERROR" else "🔴 STOPPED")
    files_count = len(list_bot_files(bot_dir(bot_id))["files"])
    env_count = len(bcfg.get("env_vars", {}))

    text = (
        f"🤖 <b>{html.escape(bcfg.get('name', bot_id))}</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🆔 <b>ID:</b> <code>{html.escape(bot_id)}</code>\n"
        f"⚡ <b>Status:</b> {badge}\n"
        f"🔢 <b>PID:</b> <code>{bcfg.get('pid') or 'None'}</code>\n"
        f"📦 <b>Source:</b> <code>{html.escape(str(bcfg.get('source_type', 'N/A')))}</code>\n"
        f"📄 <b>Entry:</b> <code>{html.escape(str(bcfg.get('entry_file') or 'None'))}</code>\n"
        f"📁 <b>Files:</b> <b>{files_count}</b> | 🔑 <b>Env Vars:</b> <b>{env_count}</b>\n"
        f"🕒 <b>Last Start:</b> <code>{html.escape(str(bcfg.get('last_started') or 'Never'))}</code>\n"
        f"⚠️ <b>Last Error:</b> <code>{html.escape(str(bcfg.get('last_error_time') or 'None'))}</code>"
    )

    toggle_btn = (
        InlineKeyboardButton("⏹ Turn OFF", callback_data=f"toggleoff:{bot_id}:{page}")
        if status == "ON"
        else InlineKeyboardButton("▶️ Turn ON", callback_data=f"toggleon:{bot_id}:{page}")
    )

    keyboard = InlineKeyboardMarkup(
        [
            [
                toggle_btn,
                InlineKeyboardButton("🔁 Restart Bot", callback_data=f"restart:{bot_id}:{page}"),
            ],
            [
                InlineKeyboardButton("📜 Live Log", callback_data=f"livelog_bot:{bot_id}:{page}"),
                InlineKeyboardButton("🚨 Error Log", callback_data=f"errlog_bot:{bot_id}:{page}"),
            ],
            [
                InlineKeyboardButton("📄 View Bot File", callback_data=f"viewfiles:{bot_id}:{page}"),
                InlineKeyboardButton("📂 Update Code", callback_data=f"updatecode:{bot_id}:{page}"),
            ],
            [
                InlineKeyboardButton("🔑 Env Vars", callback_data=f"envmenu:{bot_id}:{page}"),
                InlineKeyboardButton("📦 Export ZIP", callback_data=f"exportzip:{bot_id}:{page}"),
            ],
            [
                InlineKeyboardButton("🗑 Delete Bot", callback_data=f"delbot:{bot_id}:{page}"),
                InlineKeyboardButton("🔙 All Bots", callback_data=f"bots:{page}"),
            ],
        ]
    )
    return text, keyboard


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_owner(update) or not update.message:
        return
    context.user_data.clear()
    state = load_state()
    bots = state.get("bots", {})
    active = sum(1 for _, b in bots.items() if b.get("status") == "ON")
    uptime_sec = int(time.time() - START_TIME)
    hrs, rem = divmod(uptime_sec, 3600)
    mins, _ = divmod(rem, 60)
    backup_state = f"Channel {STORAGE_CHAT_ID}" if STORAGE_CHAT_ID else "Not Linked (Add Later)"

    text = (
        f"⚡ <b>SANSKARI HOSTER</b> — 24/7 Control Center\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"👤 <b>Owner:</b> <code>{OWNER_ID}</code> (Locked)\n"
        f"🤖 <b>Bots:</b> <b>{active}</b> ON / <b>{len(bots)}</b> Total\n"
        f"⏱ <b>Host Uptime:</b> <code>{hrs}h {mins}m</code>\n"
        f"💾 <b>Storage Channel:</b> <code>{html.escape(backup_state)}</code>"
    )
    await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=main_menu_keyboard())


async def cmd_bots(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_owner(update) or not update.message:
        return
    text, kb = bots_list_keyboard(page=0, mode="open")
    await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)


async def cmd_addbot(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_owner(update) or not update.message:
        return
    context.user_data["awaiting"] = "new_bot_name"
    await update.message.reply_text(
        "➕ <b>New Bot Setup</b>\n\nApne naye bot ka <b>naam</b> likh kar bhejein:",
        parse_mode=ParseMode.HTML,
    )


async def cmd_livelog(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_owner(update) or not update.message:
        return
    args = context.args
    if args:
        target_id = args[0].strip()
        state = load_state()
        if target_id in state["bots"]:
            bname = state["bots"][target_id].get("name", target_id)
            logs = tail_file(bot_live_log_path(target_id), max_lines=35, max_chars=3200)
            await update.message.reply_text(
                f"📜 <b>Live Log — {html.escape(bname)}</b>\n<pre><code>{html.escape(logs)}</code></pre>",
                parse_mode=ParseMode.HTML,
            )
            return

    host_logs = tail_file(HOST_LOG_FILE, max_lines=35, max_chars=3200)
    await update.message.reply_text(
        f"📜 <b>Sanskari Hoster Live Log</b>\n<pre><code>{html.escape(host_logs)}</code></pre>",
        parse_mode=ParseMode.HTML,
    )


async def cmd_error(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_owner(update) or not update.message:
        return
    state = load_state()
    error_blocks: List[str] = []

    for bid, bcfg in state.get("bots", {}).items():
        err_path = bot_err_log_path(bid)
        has_err = bcfg.get("status") == "ERROR" or bool(bcfg.get("last_error")) or (
            err_path.exists() and err_path.stat().st_size > 0
        )
        if has_err:
            bname = bcfg.get("name", bid)
            etime = bcfg.get("last_error_time") or "Unknown time"
            elog = tail_file(err_path, max_lines=12, max_chars=900)
            if "No log data available yet." in elog or "Log file is currently empty." in elog:
                elog = str(bcfg.get("last_error") or "Error recorded.")
            error_blocks.append(
                f"🤖 <b>{html.escape(bname)}</b> (<code>{html.escape(bid)}</code>)\n"
                f"🕒 <b>Time:</b> <code>{html.escape(str(etime))}</code>\n"
                f"<code>{html.escape(elog)}</code>"
            )

    if not error_blocks:
        await update.message.reply_text("✅ Kisi bhi hosted bot mein abhi koi error nahi hai.")
        return

    body = "\n\n".join(error_blocks[:6])
    if len(body) > 3800:
        body = body[-3800:]
    await update.message.reply_text(
        f"🚨 <b>Active / Recent Bot Errors</b>\n━━━━━━━━━━━━━━━━━━━━\n\n{body}",
        parse_mode=ParseMode.HTML,
    )


async def cmd_restart(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_owner(update) or not update.message:
        return
    if not context.args:
        await update.message.reply_text("Usage: <code>/restart &lt;bot_id&gt;</code>", parse_mode=ParseMode.HTML)
        return
    bid = context.args[0].strip()
    state = load_state()
    if bid not in state["bots"]:
        await update.message.reply_text("❌ Bot ID nahi mila. `/bots` se ID check karein.")
        return
    ok, info = await start_child_bot(bid)
    await update.message.reply_text(f"{'✅' if ok else '🚨'} {info}")


async def cmd_killall(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_owner(update) or not update.message:
        return
    state = load_state()
    count = 0
    for bid in list(state.get("bots", {}).keys()):
        await stop_child_bot(bid, mark_off=True)
        count += 1
    await update.message.reply_text(f"⏹ Sabhi {count} bots stop kar diye gaye.")


async def cmd_startall(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_owner(update) or not update.message:
        return
    state = load_state()
    started = 0
    for bid in list(state.get("bots", {}).keys()):
        ok, _ = await start_child_bot(bid)
        if ok:
            started += 1
    await update.message.reply_text(f"▶️ {started} bots start kiye gaye.")


async def cmd_clean(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_owner(update) or not update.message:
        return
    res = clean_temp_files()
    await update.message.reply_text(f"🧹 {res}")


async def cmd_ping(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_owner(update) or not update.message:
        return
    t0 = time.perf_counter()
    m = await update.message.reply_text("💓 Checking latency...")
    ms = (time.perf_counter() - t0) * 1000
    await m.edit_text(f"⚡ <b>Sanskari Hoster Pong!</b>\nLatency: <code>{ms:.1f} ms</code>", parse_mode=ParseMode.HTML)


async def cmd_env(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_owner(update) or not update.message:
        return
    if not context.args:
        await update.message.reply_text(
            "Usage:\n<code>/env &lt;bot_id&gt;</code> (view)\n<code>/env &lt;bot_id&gt; KEY=VALUE</code> (set)",
            parse_mode=ParseMode.HTML,
        )
        return
    bid = context.args[0].strip()
    state = load_state()
    if bid not in state["bots"]:
        await update.message.reply_text("❌ Bot ID nahi mila.")
        return

    bcfg = state["bots"][bid]
    env_vars = bcfg.setdefault("env_vars", {})

    if len(context.args) == 1:
        if not env_vars:
            await update.message.reply_text(f"🔑 <code>{bid}</code> ke liye koi env var set nahi hai.", parse_mode=ParseMode.HTML)
            return
        lines = "\n".join(f"<code>{html.escape(str(k))}</code> = <code>{html.escape(str(v))}</code>" for k, v in env_vars.items())
        await update.message.reply_text(f"🔑 <b>Env Vars — {bid}</b>\n{lines}", parse_mode=ParseMode.HTML)
        return

    kv_raw = " ".join(context.args[1:])
    if "=" not in kv_raw:
        await update.message.reply_text("❌ Format galat hai. Use: <code>/env bot_id KEY=VALUE</code>", parse_mode=ParseMode.HTML)
        return
    k, v = kv_raw.split("=", 1)
    k = k.strip()
    v = v.strip()
    env_vars[k] = v
    write_env_file(bot_dir(bid), env_vars)
    save_state(state)
    await update.message.reply_text(f"✅ Set <code>{html.escape(k)}</code> for <code>{html.escape(bid)}</code>.", parse_mode=ParseMode.HTML)


async def cmd_find(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_owner(update) or not update.message:
        return
    if not context.args:
        await update.message.reply_text("Usage: <code>/find &lt;keyword&gt;</code>", parse_mode=ParseMode.HTML)
        return
    q = " ".join(context.args).lower()
    state = load_state()
    matches = []
    for bid, bcfg in state.get("bots", {}).items():
        if q in bid.lower() or q in str(bcfg.get("name", "")).lower():
            matches.append((bid, bcfg))
    if not matches:
        await update.message.reply_text("❌ Koi matching bot nahi mila.")
        return
    buttons = [
        [InlineKeyboardButton(f"{bcfg.get('name', bid)} ({bcfg.get('status', 'OFF')})", callback_data=f"openbot:{bid}:0")]
        for bid, bcfg in matches[:10]
    ]
    await update.message.reply_text(
        f"🔍 Found <b>{len(matches)}</b> bot(s):",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(buttons),
    )


async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_owner(update) or not update.message:
        return
    state = load_state()
    bots = state.get("bots", {})
    total_size = sum(list_bot_files(bot_dir(bid))["total_size"] for bid in bots)
    active = sum(1 for _, b in bots.items() if b.get("status") == "ON")
    await update.message.reply_text(
        f"📊 <b>Sanskari Hoster Stats</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"Total Bots: <b>{len(bots)}</b>\n"
        f"Running Bots: <b>{active}</b>\n"
        f"Workspace Size: <code>{human_size(total_size)}</code>\n"
        f"Host Log Size: <code>{human_size(HOST_LOG_FILE.stat().st_size if HOST_LOG_FILE.exists() else 0)}</code>",
        parse_mode=ParseMode.HTML,
    )


async def cmd_backup(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_owner(update) or not update.message:
        return
    if not STORAGE_CHAT_ID:
        await update.message.reply_text(
            "ℹ️ Storage channel abhi set nahi hai. Naya private channel banakar `STORAGE_CHANNEL_ID` env var add karein."
        )
        return
    state = load_state()
    snap_path = WORKSPACES_DIR / "sanskari_hoster_backup.zip"
    with zipfile.ZipFile(snap_path, "w", zipfile.ZIP_DEFLATED) as zf:
        if STATE_FILE.exists():
            zf.write(STATE_FILE, arcname="hoster_state.json")
        for bid in state.get("bots", {}):
            finfo = list_bot_files(bot_dir(bid))
            for fitem in finfo["files"]:
                zf.write(bot_dir(bid) / fitem["path"], arcname=f"bots/{bid}/{fitem['path']}")
    try:
        with open(snap_path, "rb") as doc:
            sent = await context.bot.send_document(
                chat_id=STORAGE_CHAT_ID,
                document=doc,
                filename="sanskari_hoster_backup.zip",
                caption=f"💾 Sanskari Hoster Backup • {now_ist()}",
            )
        state["backup_msg_id"] = sent.message_id
        save_state(state)
        await update.message.reply_text("✅ Backup storage channel par bhej diya gaya.")
    finally:
        snap_path.unlink(missing_ok=True)


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_owner(update):
        return
    query = update.callback_query
    if not query or not query.message:
        return
    await query.answer()

    data = query.data or ""
    if data == "noop":
        return

    if data == "home":
        context.user_data.clear()
        state = load_state()
        bots = state.get("bots", {})
        active = sum(1 for _, b in bots.items() if b.get("status") == "ON")
        uptime_sec = int(time.time() - START_TIME)
        hrs, rem = divmod(uptime_sec, 3600)
        mins, _ = divmod(rem, 60)
        backup_state = f"Channel {STORAGE_CHAT_ID}" if STORAGE_CHAT_ID else "Not Linked (Add Later)"
        text = (
            f"⚡ <b>SANSKARI HOSTER</b> — 24/7 Control Center\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"👤 <b>Owner:</b> <code>{OWNER_ID}</code> (Locked)\n"
            f"🤖 <b>Bots:</b> <b>{active}</b> ON / <b>{len(bots)}</b> Total\n"
            f"⏱ <b>Host Uptime:</b> <code>{hrs}h {mins}m</code>\n"
            f"💾 <b>Storage Channel:</b> <code>{html.escape(backup_state)}</code>"
        )
        await query.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=main_menu_keyboard())
        return

    if data == "menu:newbot":
        context.user_data["awaiting"] = "new_bot_name"
        await query.message.reply_text(
            "➕ <b>New Bot Setup</b>\n\nApne naye bot ka <b>naam</b> bhejein:",
            parse_mode=ParseMode.HTML,
        )
        return

    if data == "menu:editbots":
        text, kb = bots_list_keyboard(page=0, mode="edit")
        await query.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
        return

    if data == "menu:errors":
        state = load_state()
        errs = []
        for bid, bcfg in state.get("bots", {}).items():
            ep = bot_err_log_path(bid)
            if bcfg.get("status") == "ERROR" or bcfg.get("last_error") or (ep.exists() and ep.stat().st_size > 0):
                elog = tail_file(ep, max_lines=10, max_chars=700)
                if "No log data available yet." in elog or "Log file is currently empty." in elog:
                    elog = str(bcfg.get("last_error") or "Error.")
                errs.append(
                    f"🤖 <b>{html.escape(bcfg.get('name', bid))}</b> (<code>{bid}</code>) — <code>{html.escape(str(bcfg.get('last_error_time') or ''))}</code>\n"
                    f"<code>{html.escape(elog)}</code>"
                )
        msg = "\n\n".join(errs[:5]) if errs else "✅ Koi error nahi mila."
        await query.message.reply_text(
            f"🚨 <b>Bot Error Logs</b>\n\n{msg[:3800]}",
            parse_mode=ParseMode.HTML,
        )
        return

    if data == "menu:hostlog":
        logs = tail_file(HOST_LOG_FILE, max_lines=30, max_chars=3000)
        await query.message.reply_text(
            f"📜 <b>Sanskari Hoster Log</b>\n<pre><code>{html.escape(logs)}</code></pre>",
            parse_mode=ParseMode.HTML,
        )
        return

    if data == "menu:stats":
        state = load_state()
        bots = state.get("bots", {})
        active = sum(1 for _, b in bots.items() if b.get("status") == "ON")
        total_sz = sum(list_bot_files(bot_dir(bid))["total_size"] for bid in bots)
        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("🧹 Clean Temp", callback_data="action:clean"),
                    InlineKeyboardButton("🔙 Main Menu", callback_data="home"),
                ]
            ]
        )
        await query.message.edit_text(
            f"📊 <b>Server & Host Stats</b>\n"
            f"Total Bots: <b>{len(bots)}</b> | Active: <b>{active}</b>\n"
            f"Disk Used: <code>{human_size(total_sz)}</code>",
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
        )
        return

    if data == "action:clean":
        res = clean_temp_files()
        await query.message.reply_text(f"🧹 {res}")
        return

    if data == "bulk:startall":
        state = load_state()
        c = 0
        for bid in list(state.get("bots", {}).keys()):
            ok, _ = await start_child_bot(bid)
            if ok:
                c += 1
        await query.message.reply_text(f"▶️ {c} bots start ho gaye.")
        return

    if data == "bulk:killall":
        state = load_state()
        c = 0
        for bid in list(state.get("bots", {}).keys()):
            await stop_child_bot(bid, mark_off=True)
            c += 1
        await query.message.reply_text(f"⏹ {c} bots stop ho gaye.")
        return

    if data.startswith("bots:"):
        parts = data.split(":")
        page = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
        mode = parts[2] if len(parts) > 2 else "open"
        text, kb = bots_list_keyboard(page=page, mode=mode)
        await query.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
        return

    if data.startswith("openbot:"):
        parts = data.split(":")
        bid = parts[1]
        page = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
        text, kb = single_bot_keyboard(bid, page=page)
        await query.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
        return

    if data.startswith("editpick:"):
        bid = data.split(":", 1)[1]
        text, kb = single_bot_keyboard(bid, page=0)
        await query.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
        return

    if data.startswith("src:gh:"):
        bid = data.split(":", 2)[2]
        context.user_data["awaiting"] = f"github:{bid}"
        await query.message.reply_text(
            f"🔗 <b>GitHub Link</b> bhejein (public repo URL) for <code>{html.escape(bid)}</code>:",
            parse_mode=ParseMode.HTML,
        )
        return

    if data.startswith("src:file:"):
        bid = data.split(":", 2)[2]
        context.user_data["awaiting"] = f"file:{bid}"
        await query.message.reply_text(
            f"📁 Apni bot file (<code>.py</code> ya <code>.zip</code>) upload karein for <code>{html.escape(bid)}</code>:",
            parse_mode=ParseMode.HTML,
        )
        return

    if data.startswith("updatecode:"):
        parts = data.split(":")
        bid = parts[1]
        await query.message.reply_text(
            f"📂 <b>Update Code — {html.escape(bid)}</b>\nNaya GitHub link ya <code>.py</code>/<code>.zip</code> file kaise bhejna hai chunein:",
            parse_mode=ParseMode.HTML,
            reply_markup=source_choice_keyboard(bid),
        )
        return

    if data.startswith("toggleon:"):
        parts = data.split(":")
        bid = parts[1]
        page = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
        ok, info = await start_child_bot(bid)
        await query.message.reply_text(f"{'✅' if ok else '🚨'} {info}")
        text, kb = single_bot_keyboard(bid, page=page)
        try:
            await query.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
        except Exception:
            pass
        return

    if data.startswith("toggleoff:"):
        parts = data.split(":")
        bid = parts[1]
        page = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
        await stop_child_bot(bid, mark_off=True)
        await query.message.reply_text("⏹ Bot OFF kar diya gaya.")
        text, kb = single_bot_keyboard(bid, page=page)
        try:
            await query.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
        except Exception:
            pass
        return

    if data.startswith("restart:"):
        parts = data.split(":")
        bid = parts[1]
        page = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
        ok, info = await start_child_bot(bid)
        await query.message.reply_text(f"{'🔁' if ok else '🚨'} {info}")
        text, kb = single_bot_keyboard(bid, page=page)
        try:
            await query.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
        except Exception:
            pass
        return

    if data.startswith("livelog_bot:"):
        parts = data.split(":")
        bid = parts[1]
        logs = tail_file(bot_live_log_path(bid), max_lines=35, max_chars=3200)
        await query.message.reply_text(
            f"📜 <b>Live Log — {html.escape(bid)}</b>\n<pre><code>{html.escape(logs)}</code></pre>",
            parse_mode=ParseMode.HTML,
        )
        return

    if data.startswith("errlog_bot:"):
        parts = data.split(":")
        bid = parts[1]
        logs = tail_file(bot_err_log_path(bid), max_lines=30, max_chars=3200)
        await query.message.reply_text(
            f"🚨 <b>Error Log — {html.escape(bid)}</b>\n<pre><code>{html.escape(logs)}</code></pre>",
            parse_mode=ParseMode.HTML,
        )
        return

    if data.startswith("viewfiles:"):
        parts = data.split(":")
        bid = parts[1]
        page = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
        folder = bot_dir(bid)
        info = list_bot_files(folder)
        files = info["files"]
        total_sz = human_size(info["total_size"])

        if not files:
            await query.message.reply_text(f"📄 <b>{html.escape(bid)}</b> mein abhi koi file nahi hai.", parse_mode=ParseMode.HTML)
            return

        lines = [f"📄 <b>{html.escape(f['path'])}</b> — <code>{human_size(f['size'])}</code>" for f in files[:45]]
        extra = f"\n...and {len(files) - 45} more files." if len(files) > 45 else ""
        msg = (
            f"📂 <b>Bot Files — {html.escape(bid)}</b>\n"
            f"Total: <b>{len(files)}</b> files | Size: <code>{total_sz}</code>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            + "\n".join(lines)
            + extra
        )

        previewable = [
            f["path"]
            for f in files
            if f["size"] <= 25000 and any(f["path"].endswith(ext) for ext in (".py", ".txt", ".json", ".env", ".md", ".yaml", ".yml"))
        ][:6]

        btn_rows: List[List[InlineKeyboardButton]] = []
        for i in range(0, len(previewable), 2):
            row = []
            for p_rel in previewable[i : i + 2]:
                short_p = p_rel.split("/")[-1][:15]
                row.append(InlineKeyboardButton(f"👁 {short_p}", callback_data=f"readfile:{bid}:{p_rel}"))
            btn_rows.append(row)

        btn_rows.append(
            [
                InlineKeyboardButton("📦 Export ZIP", callback_data=f"exportzip:{bid}:{page}"),
                InlineKeyboardButton("🔙 Bot Panel", callback_data=f"openbot:{bid}:{page}"),
            ]
        )

        await query.message.reply_text(msg[:3900], parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(btn_rows))
        return

    if data.startswith("readfile:"):
        _, bid, rel_path = data.split(":", 2)
        target = (bot_dir(bid) / rel_path).resolve()
        if not str(target).startswith(str(bot_dir(bid).resolve())) or not target.is_file():
            await query.message.reply_text("❌ File not found.")
            return
        try:
            content = target.read_text(encoding="utf-8", errors="replace")
            if len(content) > 3200:
                content = content[:3200] + "\n... (truncated)"
            await query.message.reply_text(
                f"👁 <b>{html.escape(rel_path)}</b>\n<pre><code>{html.escape(content)}</code></pre>",
                parse_mode=ParseMode.HTML,
            )
        except Exception as e:
            await query.message.reply_text(f"❌ Could not read file: {e}")
        return

    if data.startswith("envmenu:"):
        parts = data.split(":")
        bid = parts[1]
        page = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
        context.user_data["awaiting"] = f"envset:{bid}"
        state = load_state()
        env_vars = state["bots"].get(bid, {}).get("env_vars", {})
        current_str = "\n".join(f"<code>{html.escape(k)}</code>=<code>{html.escape(v)}</code>" for k, v in env_vars.items()) or "None"
        await query.message.reply_text(
            f"🔑 <b>Env Vars — {html.escape(bid)}</b>\n{current_str}\n\n"
            f"Naya variable set karne ke liye <code>KEY=VALUE</code> bhejein (ya <code>/start</code> bhejkar cancel karein):",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Bot Panel", callback_data=f"openbot:{bid}:{page}")]]),
        )
        return

    if data.startswith("exportzip:"):
        bid = data.split(":")[1]
        zpath = create_bot_zip(bid)
        if not zpath or not zpath.exists():
            await query.message.reply_text("❌ Export karne ke liye koi file nahi mili.")
            return
        try:
            with open(zpath, "rb") as f:
                await query.message.reply_document(
                    document=f,
                    filename=f"{bid}.zip",
                    caption=f"📦 Exported code for <code>{html.escape(bid)}</code>",
                    parse_mode=ParseMode.HTML,
                )
        finally:
            zpath.unlink(missing_ok=True)
        return

    if data.startswith("delbot:"):
        parts = data.split(":")
        bid = parts[1]
        page = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
        await stop_child_bot(bid, mark_off=True)
        shutil.rmtree(bot_dir(bid), ignore_errors=True)
        state = load_state()
        bname = state["bots"].pop(bid, {}).get("name", bid)
        save_state(state)
        append_host_log(f"Deleted bot '{bname}' ({bid}).")
        await query.message.reply_text(f"🗑 Bot <b>{html.escape(bname)}</b> delete kar diya gaya.", parse_mode=ParseMode.HTML)
        text, kb = bots_list_keyboard(page=page, mode="open")
        await query.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
        return


async def on_text_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_owner(update) or not update.message or not update.message.text:
        return
    awaiting = context.user_data.get("awaiting", "")
    text = update.message.text.strip()

    if awaiting == "new_bot_name":
        context.user_data.pop("awaiting", None)
        bot_name = text[:40]
        bid = slugify_id(bot_name)
        bot_dir(bid)
        state = load_state()
        state["bots"][bid] = {
            "name": bot_name,
            "status": "OFF",
            "pid": None,
            "source_type": "Pending",
            "source_ref": "",
            "entry_file": None,
            "env_vars": {},
            "last_started": None,
            "last_error_time": None,
            "last_error": "",
            "crash_count": 0,
        }
        save_state(state)
        await update.message.reply_text(
            f"✅ Bot created: <b>{html.escape(bot_name)}</b> (<code>{html.escape(bid)}</code>)\n\n"
            f"Ab source chunein — <b>GitHub Link</b> ya <b>Bot File</b>:",
            parse_mode=ParseMode.HTML,
            reply_markup=source_choice_keyboard(bid),
        )
        return

    if awaiting.startswith("github:"):
        bid = awaiting.split(":", 1)[1]
        context.user_data.pop("awaiting", None)
        status_msg = await update.message.reply_text("⏳ Cloning repository & deploying bot...")
        ok, info = await ingest_github_repo(bid, text)
        if not ok:
            await status_msg.edit_text(f"🚨 {info}")
            return
        started, run_info = await start_child_bot(bid)
        await status_msg.edit_text(
            f"{info}\n{'🟢' if started else '🚨'} <b>Deploy Status:</b> {run_info}",
            parse_mode=ParseMode.HTML,
        )
        return

    if awaiting.startswith("envset:"):
        bid = awaiting.split(":", 1)[1]
        if "=" not in text:
            await update.message.reply_text("❌ Kripya <code>KEY=VALUE</code> format mein bhejein.", parse_mode=ParseMode.HTML)
            return
        k, v = text.split("=", 1)
        k, v = k.strip(), v.strip()
        state = load_state()
        if bid in state["bots"]:
            env_vars = state["bots"][bid].setdefault("env_vars", {})
            env_vars[k] = v
            write_env_file(bot_dir(bid), env_vars)
            save_state(state)
        context.user_data.pop("awaiting", None)
        await update.message.reply_text(f"✅ Saved <code>{html.escape(k)}</code> for <code>{html.escape(bid)}</code>.", parse_mode=ParseMode.HTML)


async def on_document_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_owner(update) or not update.message or not update.message.document:
        return
    awaiting = context.user_data.get("awaiting", "")
    if not awaiting.startswith("file:"):
        return

    bid = awaiting.split(":", 1)[1]
    context.user_data.pop("awaiting", None)
    doc = update.message.document
    fname = doc.file_name or "bot_upload.py"
    status_msg = await update.message.reply_text(f"⏳ Downloading <code>{html.escape(fname)}</code> & deploying...", parse_mode=ParseMode.HTML)

    tmp_path = WORKSPACES_DIR / f"_upload_{bid}_{int(time.time())}_{fname}"
    tg_file = await doc.get_file()
    await tg_file.download_to_drive(custom_path=str(tmp_path))

    ok, info = await ingest_uploaded_file(bid, fname, tmp_path)
    if not ok:
        await status_msg.edit_text(f"🚨 {info}")
        return
    started, run_info = await start_child_bot(bid)
    await status_msg.edit_text(
        f"{info}\n{'🟢' if started else '🚨'} <b>Deploy Status:</b> {run_info}",
        parse_mode=ParseMode.HTML,
    )


flask_app = Flask("sanskari_hoster_health")


@flask_app.route("/")
@flask_app.route("/health")
def health_check():
    state = load_state()
    bots = state.get("bots", {})
    active = sum(1 for _, b in bots.items() if b.get("status") == "ON")
    return jsonify(
        {
            "service": "Sanskari Hoster",
            "status": "ok",
            "uptime_sec": int(time.time() - START_TIME),
            "active_bots": active,
            "total_bots": len(bots),
            "timestamp": now_ist(),
        }
    ), 200


def run_flask() -> None:
    flask_app.run(host="0.0.0.0", port=PORT, debug=False, use_reloader=False)


async def post_init(application: Application) -> None:
    global APP_REF, MAIN_LOOP
    APP_REF = application
    MAIN_LOOP = asyncio.get_running_loop()
    append_host_log("Sanskari Hoster initialized.")

    state = load_state()
    for bid, bcfg in list(state.get("bots", {}).items()):
        if bcfg.get("status") == "ON":
            append_host_log(f"Auto-restoring ON bot '{bcfg.get('name', bid)}' ({bid})...")
            await start_child_bot(bid)


def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN environment variable is missing.")

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    threading.Thread(target=run_flask, daemon=True).start()

    app = Application.builder().token(BOT_TOKEN).post_init(post_init).build()

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("bots", cmd_bots))
    app.add_handler(CommandHandler("addbot", cmd_addbot))
    app.add_handler(CommandHandler("livelog", cmd_livelog))
    app.add_handler(CommandHandler("error", cmd_error))
    app.add_handler(CommandHandler("restart", cmd_restart))
    app.add_handler(CommandHandler("killall", cmd_killall))
    app.add_handler(CommandHandler("startall", cmd_startall))
    app.add_handler(CommandHandler("clean", cmd_clean))
    app.add_handler(CommandHandler("ping", cmd_ping))
    app.add_handler(CommandHandler("env", cmd_env))
    app.add_handler(CommandHandler("find", cmd_find))
    app.add_handler(CommandHandler("stats", cmd_stats))
    app.add_handler(CommandHandler("backup", cmd_backup))

    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.Document.ALL, on_document_input))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text_input))
    app.add_handler(MessageHandler(filters.ALL, silent_non_owner))

    try:
        app.run_polling(
            allowed_updates=Update.ALL_TYPES,
            drop_pending_updates=False,
            stop_signals=None,
        )
    finally:
        if not loop.is_closed():
            loop.close()


if __name__ == "__main__":
    main()
