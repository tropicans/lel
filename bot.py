import asyncio
import html
import os
import re
import sqlite3
import urllib.request
import json
import base64
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, BotCommand
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    ContextTypes,
    filters,
)
from playwright.async_api import async_playwright

TOKEN = os.environ["TELEGRAM_TOKEN"]
ALLOWED_ID = int(os.environ["ALLOWED_CHAT_ID"])
STATE_FILE = "/app/state/storageState.json"
DB_FILE = "/app/state/fb_sniper.db"
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "https://sembilan.kelazz.my.id/v1").rstrip("/")
LLM_API_KEY = os.getenv("LLM_API_KEY", "")
LLM_MODEL = os.getenv("LLM_MODEL", "sumopod")




async def verify_comment_posted(page, expected_text: str) -> bool:
    """Cek apakah komentar yang baru dikirim muncul di daftar div[role='article']."""
    try:
        needle = expected_text.strip().lower()
        found = await page.evaluate(
            """(needle) => {
                const arts = document.querySelectorAll('div[role="article"]');
                for (const el of arts) {
                    const txt = (el.innerText || '').toLowerCase();
                    if (txt.includes(needle)) return true;
                }
                return false;
            }""",
            needle,
        )
        return bool(found)
    except Exception:
        return False

async def block_heavy_assets(page):
    """Blokir gambar, video, dan font agar loading halaman snipe jauh lebih cepat & ringan."""
    async def _route_handler(route):
        if route.request.resource_type in ("image", "media", "font"):
            await route.abort()
        else:
            await route.continue_()
    await page.route("**/*", _route_handler)

async def is_logged_out(page) -> bool:
    """Deteksi cepat apakah sesi cookie Facebook sudah kedaluwarsa/logout."""
    try:
        url = (page.url or "").lower()
        if "facebook.com/login" in url or "checkpoint" in url:
            return True
        login_inputs = await page.locator('input[name="email"], input[name="pass"]').count()
        if login_inputs >= 2:
            return True
        body = (await page.inner_text("body")).lower()
        markers = [
            "see more on facebook",
            "lihat selengkapnya di facebook",
            "you must log in to continue",
            "anda harus masuk untuk melanjutkan",
        ]
        if any(m in body for m in markers):
            return True
    except Exception:
        pass
    return False

def init_db():
    with sqlite3.connect(DB_FILE) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS last_scan (
                idx TEXT PRIMARY KEY,
                url TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS jobs (
                job_id TEXT PRIMARY KEY,
                chat_id INTEGER NOT NULL,
                url TEXT NOT NULL,
                comment TEXT NOT NULL,
                target_iso TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS watchlist (
                item_num TEXT PRIMARY KEY,
                url TEXT NOT NULL,
                note TEXT DEFAULT ''
            )
        """)

def save_scan_to_db(scan_dict: dict):
    with sqlite3.connect(DB_FILE) as conn:
        conn.execute("DELETE FROM last_scan")
        conn.executemany(
            "INSERT INTO last_scan (idx, url) VALUES (?, ?)",
            [(str(k), v) for k, v in scan_dict.items()],
        )

def load_scan_from_db() -> dict:
    with sqlite3.connect(DB_FILE) as conn:
        rows = conn.execute("SELECT idx, url FROM last_scan").fetchall()
    return {str(idx): url for idx, url in rows}

def save_job_to_db(job_id: str, chat_id: int, url: str, comment: str, target_dt: datetime):
    with sqlite3.connect(DB_FILE) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO jobs (job_id, chat_id, url, comment, target_iso) VALUES (?, ?, ?, ?, ?)",
            (job_id, chat_id, url, comment, target_dt.isoformat()),
        )

def delete_job_from_db(job_id: str):
    with sqlite3.connect(DB_FILE) as conn:
        conn.execute("DELETE FROM jobs WHERE job_id = ?", (job_id,))

def load_jobs_from_db():
    with sqlite3.connect(DB_FILE) as conn:
        return conn.execute("SELECT job_id, chat_id, url, comment, target_iso FROM jobs").fetchall()

def add_watch(item_num: str, url: str, note: str = ""):
    with sqlite3.connect(DB_FILE) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO watchlist (item_num, url, note) VALUES (?, ?, ?)",
            (str(item_num), url, note),
        )

def remove_watch(item_num: str):
    with sqlite3.connect(DB_FILE) as conn:
        conn.execute("DELETE FROM watchlist WHERE item_num = ?", (str(item_num),))

def get_watchlist():
    with sqlite3.connect(DB_FILE) as conn:
        return conn.execute("SELECT item_num, url, note FROM watchlist ORDER BY CAST(item_num AS INTEGER), item_num").fetchall()
WIB = ZoneInfo("Asia/Jakarta")
PAGE_SIZE = 12

jobs = {}       # job_id -> {"task": Task, "url": str, "target": datetime, "comment": str}
last_scan = {}  # "1" -> url

def extract_closing_time(text: str) -> str:
    patterns = [
        r"\b(?:closing|close|closed|tutup|end|ends|ended|selesai|cut\s*off|cutoff|berakhir|deadline|batas\s*bid)\b[^\n]{0,90}",
        r"\b(?:jam|pukul)\s*\d{1,2}(?:[:.]\d{2}(?:[:.]\d{2})?)?(?:\s*wib)?\b",
        r"\b\d{1,2}[:.]\d{2}(?:[:.]\d{2})?\s*(?:wib|wita|wit)\b",
    ]
    found = []
    for pat in patterns:
        for m in re.findall(pat, text, flags=re.IGNORECASE):
            cleaned = m.strip()
            if cleaned not in found:
                found.append(cleaned)
    return " | ".join(found[:3]) if found else "Belum terdeteksi"

def extract_next_bid(text: str) -> int:
    """Cari nilai kelipatan bid (next bid / NB / inc / +5k) dari caption, default 1 (1k)."""
    patterns = [
        r"\b(?:next\s*bid|nb|kelipatan|inc|increment|min\s*bid|minimal\s*bid)\s*[:=]?\s*\+?\s*(?:rp\.?\s*)?(\d{1,3}(?:[.,]\d{3})+|\d{1,3})\s*(k|rb|ribu)?\b",
        r"\+\s*(?:rp\.?\s*)?(\d{1,3}(?:[.,]\d{3})+|\d{1,3})\s*(k|rb|ribu)\b",
    ]
    for pat in patterns:
        m = re.search(pat, text, flags=re.IGNORECASE)
        if m:
            num_str, unit = m.group(1), m.group(2)
            digits = int(re.sub(r"[.,]", "", num_str))
            if digits >= 1000:
                return max(1, digits // 1000)
            if 1 <= digits <= 100:
                return digits
    return 1

def parse_bid_amounts(text: str):
    amounts = []
    comment_body = text.split("|")[-1].strip().lower()
    for m in re.findall(r"\b(\d{1,3}(?:[.,]\d{3})+|\d{1,4})\s*(k|rb|ribu)?\b", comment_body):
        num_str, unit = m
        digits = int(re.sub(r"[.,]", "", num_str))
        if unit in ("k", "rb", "ribu"):
            val = digits * 1000
        elif digits >= 10000:
            val = digits
        elif 10 <= digits <= 9999 and comment_body.strip() == num_str:
            val = digits * 1000
        else:
            continue
        if 5000 <= val <= 50000000:
            amounts.append(val)
    return amounts

def main_menu_markup():
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("📋 Daftar Item", callback_data="page:1"),
            InlineKeyboardButton("⭐ Watchlist", callback_data="watch:list"),
        ],
        [
            InlineKeyboardButton("⏱ Jadwal Aktif", callback_data="jobs"),
            InlineKeyboardButton("📊 Harga Rekap", callback_data="rekap:stats"),
        ],
        [
            InlineKeyboardButton("🔍 Cara Scan Album", callback_data="help:scan"),
            InlineKeyboardButton("ℹ️ Bantuan", callback_data="help:all"),
        ],
    ])

def build_page_message(page_num: int):
    total = len(last_scan)
    if total == 0:
        return (
            "📭 <b>Belum ada hasil scan.</b>\n"
            "Kirim link album Facebook langsung ke chat ini (atau ketik <code>/scan &lt;url&gt;</code>).",
            main_menu_markup(),
        )

    total_pages = (total + PAGE_SIZE - 1) // PAGE_SIZE
    page_num = max(1, min(page_num, total_pages))

    start = (page_num - 1) * PAGE_SIZE + 1
    end = min(start + PAGE_SIZE - 1, total)

    lines = [
        f"📋 <b>Daftar Item #{start}–#{end}</b> (dari {total})",
        f"Halaman {page_num}/{total_pages} — <i>Tap tombol nomor untuk /cek:</i>",
        "",
    ]

    item_buttons = []
    row = []
    for i in range(start, end + 1):
        row.append(InlineKeyboardButton(f"🔍 #{i}", callback_data=f"cek:{i}"))
        if len(row) == 3:
            item_buttons.append(row)
            row = []
    if row:
        item_buttons.append(row)

    nav = []
    if page_num > 1:
        nav.append(InlineKeyboardButton("◀ Prev", callback_data=f"page:{page_num - 1}"))
    nav.append(InlineKeyboardButton("🏠 Menu", callback_data="menu"))
    if page_num < total_pages:
        nav.append(InlineKeyboardButton("Next ▶", callback_data=f"page:{page_num + 1}"))
    item_buttons.append(nav)

    return "\n".join(lines), InlineKeyboardMarkup(item_buttons)

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ALLOWED_ID:
        return
    await update.message.reply_text(
        "🤖 <b>FB Auction Sniper — Menu Utama</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"📦 Item tersimpan: <b>{len(last_scan)}</b>\n"
        f"⏱ Jadwal aktif: <b>{len(jobs)}</b>\n\n"
        "Pilih tombol di bawah, atau langsung <b>paste link album Facebook</b> untuk scan otomatis.",
        reply_markup=main_menu_markup(),
        parse_mode="HTML",
    )

async def run_scan(chat_id: int, url: str, app: Application):
    status_msg = await app.bot.send_message(chat_id, "🔍 Memindai album & membaca caption lelang...")
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            context = await browser.new_context(
                storage_state=STATE_FILE,
                viewport={"width": 1280, "height": 900},
                timezone_id="Asia/Jakarta",
            )
            page = await context.new_page()
            await page.goto(url, wait_until="domcontentloaded", timeout=60000)
            await asyncio.sleep(4)

            # Klik tombol "See more" / "Lihat selengkapnya" dengan dispatchEvent mouse penuh
            try:
                await page.evaluate("""
                    () => {
                        for (const el of document.querySelectorAll('div[role="button"], span')) {
                            const t = (el.textContent || '').trim();
                            if (/^(See more|Lihat selengkapnya)$/i.test(t)) {
                                el.scrollIntoView();
                                el.dispatchEvent(new MouseEvent('mousedown', {bubbles: true}));
                                el.dispatchEvent(new MouseEvent('mouseup', {bubbles: true}));
                                el.dispatchEvent(new MouseEvent('click', {bubbles: true}));
                            }
                        }
                    }
                """)
                await asyncio.sleep(2)
            except Exception:
                pass

            body_text = await page.inner_text("body")
            closing_info = extract_closing_time(body_text)
            next_step = extract_next_bid(body_text)

            seen_fbid = set()
            unique_photos = []
            stagnant_rounds = 0

            for _ in range(35):
                raw_links = await page.evaluate("""
                    () => Array.from(document.querySelectorAll('a[href]'))
                        .map(a => a.href)
                        .filter(href => href.includes('/photo/?fbid=') || href.includes('/photo.php?fbid='))
                """)
                prev_count = len(seen_fbid)
                for href in raw_links:
                    m = re.search(r"fbid=(\d+)", href)
                    if m and m.group(1) not in seen_fbid:
                        seen_fbid.add(m.group(1))
                        unique_photos.append(f"https://www.facebook.com/photo/?fbid={m.group(1)}")

                if len(seen_fbid) == prev_count:
                    stagnant_rounds += 1
                    if stagnant_rounds >= 4:
                        break
                else:
                    stagnant_rounds = 0

                await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                await asyncio.sleep(1.5)

            shot_path = "/app/state/last_scan.png"
            await page.screenshot(path=shot_path, full_page=False)
            await browser.close()

        last_scan.clear()
        for idx, photo_url in enumerate(unique_photos, start=1):
            last_scan[str(idx)] = photo_url
        save_scan_to_db(last_scan)

        caption = (
            f"✅ <b>Hasil Scan Album</b>\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"⏰ <b>Waktu Tutup:</b> {html.escape(closing_info)}\n"
            f"📸 <b>Total Foto:</b> {len(unique_photos)} item"
        )
        with open(shot_path, "rb") as photo:
            await app.bot.send_photo(chat_id, photo, caption=caption[:1024], parse_mode="HTML")

        if unique_photos:
            text, markup = build_page_message(1)
            await app.bot.send_message(chat_id, text, reply_markup=markup, parse_mode="HTML")
        await status_msg.delete()
    except Exception as e:
        await app.bot.send_message(chat_id, f"❌ Gagal scan: {e}")

async def cmd_scan(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ALLOWED_ID:
        return
    if not context.args:
        await update.message.reply_text("Format: <code>/scan &lt;link_album&gt;</code>", parse_mode="HTML")
        return
    await run_scan(update.effective_chat.id, context.args[0], context.application)

async def handle_plain_link(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ALLOWED_ID:
        return
    text = (update.message.text or "").strip()
    if "facebook.com/media/set" in text:
        await run_scan(update.effective_chat.id, text, context.application)

async def run_cek(chat_id: int, target: str, app: Application):
    if target.startswith("#") and target[1:] in last_scan:
        url = last_scan[target[1:]]
        item_num = target[1:]
    elif target.isdigit() and target in last_scan:
        url = last_scan[target]
        item_num = target
    else:
        url = target
        item_num = None

    wait_msg = await app.bot.send_message(chat_id, f"🔎 Mengecek komentar {'#' + item_num if item_num else 'item'}...")
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            context = await browser.new_context(
                storage_state=STATE_FILE,
                viewport={"width": 1280, "height": 900},
                timezone_id="Asia/Jakarta",
            )
            page = await context.new_page()
            await page.goto(url, wait_until="domcontentloaded", timeout=60000)
            await asyncio.sleep(4)
            if await is_logged_out(page):
                await browser.close()
                await app.bot.send_message(
                    chat_id,
                    "⚠️ <b>Sesi Facebook kedaluwarsa!</b>\n"
                    "Silakan perbarui <code>storageState.json</code> sebelum jam lelang tutup.",
                    parse_mode="HTML",
                )
                return

            # Klik tombol See more / Lihat selengkapnya di dalam run_cek
            try:
                await page.evaluate("""
                    () => {
                        for (const el of document.querySelectorAll('div[role="button"], span')) {
                            const t = (el.textContent || '').trim();
                            if (/^(See more|Lihat selengkapnya)$/i.test(t)) {
                                el.scrollIntoView();
                                el.dispatchEvent(new MouseEvent('mousedown', {bubbles: true}));
                                el.dispatchEvent(new MouseEvent('mouseup', {bubbles: true}));
                                el.dispatchEvent(new MouseEvent('click', {bubbles: true}));
                            }
                        }
                    }
                """)
                await asyncio.sleep(2)
            except Exception as e:
                print("DEBUG See more error:", e, flush=True)

            for label in ["Paling relevan", "Most relevant"]:
                btn = page.get_by_role("button", name=re.compile(label, re.I)).first
                if await btn.count() > 0:
                    try:
                        await btn.click(timeout=3000)
                        await asyncio.sleep(1)
                        newest = page.get_by_role("menuitem", name=re.compile(r"Terbaru|Newest|Semua komentar|All comments", re.I)).first
                        if await newest.count() > 0:
                            await newest.click(timeout=3000)
                            await asyncio.sleep(2)
                    except Exception:
                        pass
                    break

            comment_els = await page.evaluate("""
                () => Array.from(document.querySelectorAll('div[role="article"]'))
                    .map(el => el.innerText.trim())
                    .filter(t => t.length > 0 && t.length < 400)
            """)

            body_text = await page.inner_text("body")
            closing_info = extract_closing_time(body_text)
            next_step = extract_next_bid(body_text)
            shot_path = "/app/state/last_cek.png"
            await page.screenshot(path=shot_path)
            await browser.close()

        all_bids = []
        recent_lines = []
        ignore_words = {
            "suka", "balas", "bagikan", "like", "reply", "share",
            "ikuti", "follow", "disunting", "edited",
            "lihat terjemahan", "see translation", "teratas", "penulis", "author",
        }

        for c in comment_els[-15:]:
            cleaned = [
                ln.strip() for ln in c.splitlines()
                if ln.strip() and ln.strip() != "·" and ln.strip().lower() not in ignore_words
                and not re.match(r"^(monday|tuesday|wednesday|thursday|friday|saturday|sunday),", ln.strip(), re.I)
            ]
            if not cleaned:
                continue

            full_text = " | ".join(cleaned)
            all_bids.extend(parse_bid_amounts(full_text))

            author = html.escape(cleaned[0])
            if len(cleaned) >= 3:
                rel_time = html.escape(cleaned[1])
                body = html.escape(" ".join(cleaned[2:]))
                recent_lines.append(f"• <b>{body[:100]}</b>  —  {author} ({rel_time})")
            elif len(cleaned) == 2:
                body = html.escape(cleaned[1])
                recent_lines.append(f"• <b>{body[:100]}</b>  —  {author}")
            else:
                recent_lines.append(f"• {author}")

        highest = f"Rp {max(all_bids):,}".replace(",", ".") if all_bids else "Belum terdeteksi"
        item_label = f"#{item_num}" if item_num else "Item"
        header = (
            f"📊 <b>Hasil Cek {item_label}</b>\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"💰 <b>Bid Tertinggi:</b> {highest}\n"
            f"➕ <b>Kelipatan Bid:</b> +{next_step}k\n"
            f"⏰ <b>Waktu Tutup:</b> {html.escape(closing_info)}\n\n"
            f"💬 <b>Komentar Terbaru ({len(comment_els)})</b>\n"
        )
        body_msg = "\n".join(recent_lines[-8:]) if recent_lines else "<i>(Tidak ada komentar terbaca)</i>"

        buttons = []
        if item_num:
            action_row = [InlineKeyboardButton("🔄 Refresh", callback_data=f"cek:{item_num}")]
            if all_bids:
                next_bid = (max(all_bids) // 1000) + next_step
                action_row.append(InlineKeyboardButton(f"⚡ Bid {next_bid}", callback_data=f"askbid:{item_num}:{next_bid}"))
            buttons.append(action_row)
            page_back = ((int(item_num) - 1) // PAGE_SIZE) + 1
            buttons.append([
                InlineKeyboardButton("⭐ Watchlist", callback_data=f"watch:add:{item_num}"),
                InlineKeyboardButton("⏱ Info Snipe", callback_data=f"snipehint:{item_num}"),
            ])
            buttons.append([
                InlineKeyboardButton("◀ Daftar Item", callback_data=f"page:{page_back}"),
            ])

        markup = InlineKeyboardMarkup(buttons) if buttons else main_menu_markup()
        msg = header + body_msg
        with open(shot_path, "rb") as photo:
            ref = find_price_ref(msg)
        if ref:
            msg += (
                f"\n\n📊 <b>Ref Harga Rekap ({ref['count']}x):</b> "
                f"Min {ref['min']}k | Avg <b>{ref['avg']}k</b> | Max {ref['max']}k"
            )
        await app.bot.send_photo(chat_id, photo, caption=msg[:1024], reply_markup=markup, parse_mode="HTML")
        if len(msg) > 1024:
            await app.bot.send_message(chat_id, msg[1024:4000], parse_mode="HTML")
        await wait_msg.delete()
    except Exception as e:
        await app.bot.send_message(chat_id, f"❌ Gagal cek item: {e}")

async def cmd_cek(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ALLOWED_ID:
        return
    if not context.args:
        await update.message.reply_text("Format: <code>/cek #nomor</code> atau <code>/cek &lt;url&gt;</code>", parse_mode="HTML")
        return
    await run_cek(update.effective_chat.id, context.args[0], context.application)

async def cmd_list(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ALLOWED_ID:
        return
    page_num = int(context.args[0]) if context.args and context.args[0].isdigit() else 1
    text, markup = build_page_message(page_num)
    await update.message.reply_text(text, reply_markup=markup, parse_mode="HTML")

async def run_snipe(app: Application, chat_id: int, url: str, comment: str, target_dt: datetime, job_id: str):
    try:
        preload_dt = target_dt - timedelta(seconds=90)
        wait_preload = (preload_dt - datetime.now(WIB)).total_seconds()
        if wait_preload > 0:
            await asyncio.sleep(wait_preload)

        await app.bot.send_message(chat_id, f"[{job_id}] Membuka halaman & bersiap...")

        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            context = await browser.new_context(
                storage_state=STATE_FILE,
                viewport={"width": 1280, "height": 800},
                timezone_id="Asia/Jakarta",
            )
            page = await context.new_page()
            await block_heavy_assets(page)
            await page.goto(url, wait_until="domcontentloaded", timeout=60000)
            if await is_logged_out(page):
                await browser.close()
                await app.bot.send_message(chat_id, f"⚠️ [{job_id}] Gagal: Sesi Facebook kedaluwarsa. Perbarui storageState.json!")
                return

            box = page.get_by_role("textbox", name=re.compile(r"komentar|comment|tulis|write", re.I)).first
            await box.wait_for(state="visible", timeout=30000)
            await box.click()
            await box.fill(comment)

            remaining = (target_dt - datetime.now(WIB)).total_seconds()
            if remaining > 0:
                await asyncio.sleep(remaining)

            fire_dt = datetime.now(WIB)
            await page.keyboard.press("Enter")
            drift_ms = int((fire_dt - target_dt).total_seconds() * 1000)
            await asyncio.sleep(2)
            verified = await verify_comment_posted(page, comment)
            if not verified:
                await page.keyboard.press("Enter")
                await asyncio.sleep(2)
                verified = await verify_comment_posted(page, comment)
            status_txt = "✅ Terverifikasi masuk" if verified else "⚠️ Belum terlihat di komentar (cek manual!)"

            shot_path = f"/app/state/result_{job_id}.png"
            await page.screenshot(path=shot_path)
            await browser.close()

        with open(shot_path, "rb") as photo:
            await app.bot.send_photo(
                chat_id,
                photo,
                caption=f"{status_txt} [{job_id}] '{comment}' pada {fire_dt.strftime('%H:%M:%S.%f')[:-3]} WIB (drift: {drift_ms:+d} ms).",
            )
    except asyncio.CancelledError:
        await app.bot.send_message(chat_id, f"🛑 [{job_id}] Jadwal dibatalkan.")
    except Exception as e:
        await app.bot.send_message(chat_id, f"❌ [{job_id}] Gagal: {e}")
    finally:
        jobs.pop(job_id, None)
        delete_job_from_db(job_id)

async def cmd_snipe(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ALLOWED_ID:
        return
    if len(context.args) < 3:
        await update.message.reply_text("Format: <code>/snipe #nomor HH:MM:SS komentar</code>", parse_mode="HTML")
        return

    target = context.args[0]
    url = last_scan[target[1:]] if target.startswith("#") and target[1:] in last_scan else target
    time_str = context.args[1]
    comment = " ".join(context.args[2:])

    now = datetime.now(WIB)
    hh, mm, ss = map(int, time_str.split(":"))
    target_dt = now.replace(hour=hh, minute=mm, second=ss, microsecond=0)
    if target_dt <= now:
        target_dt += timedelta(days=1)

    job_id = str(int(now.timestamp()))[-4:]
    task = asyncio.create_task(run_snipe(context.application, update.effective_chat.id, url, comment, target_dt, job_id))
    jobs[job_id] = {"task": task, "url": url, "target": target_dt, "comment": comment}
    save_job_to_db(job_id, update.effective_chat.id, url, comment, target_dt)
    markup = InlineKeyboardMarkup([[InlineKeyboardButton(f"❌ Batalkan [{job_id}]", callback_data=f"cancel:{job_id}")]])
    await update.message.reply_text(
        f"⏱ <b>Jadwal [{job_id}] aktif</b>\n"
        f"Target: <b>{target_dt.strftime('%d-%m %H:%M:%S')} WIB</b>\n"
        f"Komentar: <code>{html.escape(comment)}</code>",
        reply_markup=markup,
        parse_mode="HTML",
    )

async def cmd_bid(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ALLOWED_ID:
        return
    if len(context.args) < 2:
        await update.message.reply_text("Format: <code>/bid #nomor komentar</code>", parse_mode="HTML")
        return

    target = context.args[0]
    url = last_scan[target[1:]] if target.startswith("#") and target[1:] in last_scan else target
    comment = " ".join(context.args[1:])
    now = datetime.now(WIB)
    job_id = "BID" + str(int(now.timestamp()))[-3:]

    await update.message.reply_text(f"⚡ [{job_id}] Mengirim bid sekarang: <b>{html.escape(comment)}</b>", parse_mode="HTML")
    asyncio.create_task(run_snipe(context.application, update.effective_chat.id, url, comment, now, job_id))


async def run_smart_snipe(app: Application, chat_id: int, url: str, max_bid_k: int, target_dt: datetime, job_id: str, extra_steps: int = 0):
    try:
        preload_dt = target_dt - timedelta(seconds=60)
        wait_preload = (preload_dt - datetime.now(WIB)).total_seconds()
        if wait_preload > 0:
            await asyncio.sleep(wait_preload)

        limit_label = "NO LIMIT" if max_bid_k == 0 else f"{max_bid_k}k"
        extra_label = f", +{extra_steps} extra" if extra_steps > 0 else ""
        await app.bot.send_message(chat_id, f"[{job_id}] Smart Snipe aktif: membuka halaman & mengecek bid terbaru (Max: {limit_label}{extra_label})...")

        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            context = await browser.new_context(
                storage_state=STATE_FILE,
                viewport={"width": 1280, "height": 900},
                timezone_id="Asia/Jakarta",
            )
            page = await context.new_page()
            await block_heavy_assets(page)
            await page.goto(url, wait_until="domcontentloaded", timeout=60000)
            await asyncio.sleep(3)
            if await is_logged_out(page):
                await browser.close()
                await app.bot.send_message(chat_id, f"⚠️ [{job_id}] Smart Snipe berhenti: Sesi Facebook kedaluwarsa. Perbarui storageState.json!")
                return

            # Klik See more agar kelipatan bid terbaca
            try:
                await page.evaluate("""
                    () => {
                        for (const el of document.querySelectorAll('div[role="button"], span')) {
                            const t = (el.textContent || '').trim();
                            if (/^(See more|Lihat selengkapnya)$/i.test(t)) {
                                el.scrollIntoView();
                                el.dispatchEvent(new MouseEvent('mousedown', {bubbles: true}));
                                el.dispatchEvent(new MouseEvent('mouseup', {bubbles: true}));
                                el.dispatchEvent(new MouseEvent('click', {bubbles: true}));
                            }
                        }
                    }
                """)
                await asyncio.sleep(1)
            except Exception:
                pass

            # Tunggu sampai T-8 detik untuk refresh komentar terbaru
            wait_check = ((target_dt - timedelta(seconds=8)) - datetime.now(WIB)).total_seconds()
            if wait_check > 0:
                await asyncio.sleep(wait_check)

            # Urutkan komentar ke Terbaru/Newest
            for label in ["Paling relevan", "Most relevant"]:
                btn = page.get_by_role("button", name=re.compile(label, re.I)).first
                if await btn.count() > 0:
                    try:
                        await btn.click(timeout=2000)
                        await asyncio.sleep(0.5)
                        newest = page.get_by_role("menuitem", name=re.compile(r"Terbaru|Newest|Semua komentar|All comments", re.I)).first
                        if await newest.count() > 0:
                            await newest.click(timeout=2000)
                            await asyncio.sleep(1.5)
                    except Exception:
                        pass
                    break

            comment_els = await page.evaluate("""
                () => Array.from(document.querySelectorAll('div[role="article"]'))
                    .map(el => el.innerText.trim())
                    .filter(t => t.length > 0 && t.length < 400)
            """)
            body_text = await page.inner_text("body")
            next_step = extract_next_bid(body_text)

            all_bids = []
            for c in comment_els[-15:]:
                cleaned = [
                    ln.strip() for ln in c.splitlines()
                    if ln.strip() and ln.strip() != "·"
                    and not re.match(r"^(monday|tuesday|wednesday|thursday|friday|saturday|sunday),", ln.strip(), re.I)
                ]
                if cleaned:
                    all_bids.extend(parse_bid_amounts(" | ".join(cleaned)))

            sorted_bids_k = sorted({b // 1000 for b in all_bids if b > 0}, reverse=True)
            current_high_k = sorted_bids_k[0] if sorted_bids_k else 0

            # Sanity check: jika mode nolimit & bid tertinggi melonjak > 2x dari bid kedua tertinggi (dan selisih > 50k), batalkan!
            if max_bid_k == 0 and len(sorted_bids_k) >= 2:
                second_high_k = sorted_bids_k[1]
                if second_high_k > 0 and current_high_k > second_high_k * 2 and (current_high_k - second_high_k) > 50:
                    shot_path = f"/app/state/abort_anomaly_{job_id}.png"
                    await page.screenshot(path=shot_path)
                    await browser.close()
                    with open(shot_path, "rb") as photo:
                        await app.bot.send_photo(
                            chat_id,
                            photo,
                            caption=(
                                f"🛑 [{job_id}] Smart Snipe DIBATALKAN (Anomali Angka)!\n"
                                f"Bid tertinggi terbaca <b>{current_high_k}k</b>, padahal sebelumnya <b>{second_high_k}k</b>.\n"
                                f"Kemungkinan typo komentar atau salah baca DOM."
                            ),
                            parse_mode="HTML",
                        )
                    return

            total_jump = next_step * (1 + extra_steps)
            if current_high_k > 0:
                bid_k = current_high_k + total_jump
            else:
                bid_k = max_bid_k if max_bid_k > 0 else total_jump

            if max_bid_k > 0 and current_high_k > 0 and bid_k > max_bid_k:
                shot_path = f"/app/state/abort_{job_id}.png"
                await page.screenshot(path=shot_path)
                await browser.close()
                with open(shot_path, "rb") as photo:
                    await app.bot.send_photo(
                        chat_id,
                        photo,
                        caption=f"🛑 [{job_id}] Smart Snipe DIBATALKAN.\nBid tertinggi sudah {current_high_k}k (+{next_step}k = {bid_k}k), melebihi batas max {max_bid_k}k.",
                    )
                return

            comment = str(bid_k)
            box = page.get_by_role("textbox", name=re.compile(r"komentar|comment|tulis|write", re.I)).first
            await box.wait_for(state="visible", timeout=10000)
            await box.click()
            await box.fill(comment)

            remaining = (target_dt - datetime.now(WIB)).total_seconds()
            if remaining > 0:
                await asyncio.sleep(remaining)

            fire_dt = datetime.now(WIB)
            await page.keyboard.press("Enter")
            drift_ms = int((fire_dt - target_dt).total_seconds() * 1000)
            await asyncio.sleep(2)
            verified = await verify_comment_posted(page, comment)
            if not verified:
                await page.keyboard.press("Enter")
                await asyncio.sleep(2)
                verified = await verify_comment_posted(page, comment)
            status_txt = "✅ Terverifikasi masuk" if verified else "⚠️ Belum terlihat di komentar (cek manual!)"

            shot_path = f"/app/state/result_{job_id}.png"
            await page.screenshot(path=shot_path)
            await browser.close()

        with open(shot_path, "rb") as photo:
            await app.bot.send_photo(
                chat_id,
                photo,
                caption=f"{status_txt} [{job_id}] Smart Snipe: {comment}k (sebelumnya {current_high_k}k, max {max_bid_k}k) pada {fire_dt.strftime('%H:%M:%S.%f')[:-3]} WIB (drift: {drift_ms:+d} ms).",
            )
    except asyncio.CancelledError:
        await app.bot.send_message(chat_id, f"🛑 [{job_id}] Smart Snipe dibatalkan.")
    except Exception as e:
        await app.bot.send_message(chat_id, f"❌ [{job_id}] Smart Snipe gagal: {e}")
    finally:
        jobs.pop(job_id, None)
        delete_job_from_db(job_id)

async def cmd_autosnipe(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ALLOWED_ID:
        return
    if len(context.args) < 3:
        await update.message.reply_text(
            "Format: <code>/autosnipe #nomor HH:MM:SS &lt;max_bid|nolimit&gt; [+extra]</code>\n"
            "Contoh:\n"
            "• <code>/autosnipe #13 21:00:57 150</code>\n"
            "• <code>/autosnipe #13 21:00:58 nolimit</code>\n"
            "• <code>/autosnipe #13 21:00:58 nolimit +1</code>",
            parse_mode="HTML",
        )
        return

    target = context.args[0]
    url = last_scan[target[1:]] if target.startswith("#") and target[1:] in last_scan else target
    time_str = context.args[1]
    arg_limit = context.args[2].strip().lower()

    if arg_limit in ("nolimit", "unlimited", "gas", "inf", "0"):
        max_bid_k = 0
    else:
        raw_max = re.sub(r"[^\d]", "", arg_limit)
        if not raw_max:
            await update.message.reply_text("Nilai max_bid harus berupa angka (misal 150) atau <code>nolimit</code>.", parse_mode="HTML")
            return
        max_bid_k = int(raw_max)
        if max_bid_k >= 1000:
            max_bid_k = max_bid_k // 1000

    extra_steps = 0
    if len(context.args) >= 4:
        m_extra = re.search(r"(\d+)", context.args[3])
        if m_extra:
            extra_steps = min(5, int(m_extra.group(1)))

    now = datetime.now(WIB)
    hh, mm, ss = map(int, time_str.split(":"))
    target_dt = now.replace(hour=hh, minute=mm, second=ss, microsecond=0)
    if target_dt <= now:
        target_dt += timedelta(days=1)

    job_id = "AUTO" + str(int(now.timestamp()))[-3:]
    db_comment = f"AUTO:{max_bid_k}:{extra_steps}"
    limit_str = "NO LIMIT" if max_bid_k == 0 else f"Rp {max_bid_k}.000"
    extra_str = f" (+{extra_steps} extra kelipatan)" if extra_steps > 0 else ""

    task = asyncio.create_task(run_smart_snipe(context.application, update.effective_chat.id, url, max_bid_k, target_dt, job_id, extra_steps))
    jobs[job_id] = {"task": task, "url": url, "target": target_dt, "comment": f"AUTO {limit_str}{extra_str}"}
    save_job_to_db(job_id, update.effective_chat.id, url, db_comment, target_dt)

    markup = InlineKeyboardMarkup([[InlineKeyboardButton(f"❌ Batalkan [{job_id}]", callback_data=f"cancel:{job_id}")]])
    await update.message.reply_text(
        f"🤖 <b>Smart Snipe [{job_id}] aktif</b>\n"
        f"Target: <b>{target_dt.strftime('%d-%m %H:%M:%S')} WIB</b>\n"
        f"Batas Maksimal: <b>{limit_str}</b>{extra_str}",
        reply_markup=markup,
        parse_mode="HTML",
    )


def build_watch_view():
    rows = get_watchlist()
    if not rows:
        return (
            "⭐ <b>Watchlist Kosong</b>\n\nTap tombol <b>⭐ Watchlist</b> pada hasil <code>/cek</code> untuk menandai item incaran.",
            InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Menu", callback_data="menu")]]),
        )
    lines = ["⭐ <b>Item Incaran (Watchlist)</b>\n━━━━━━━━━━━━━━━━━━"]
    btns = []
    for item_num, url, note in rows:
        label = f"#{item_num}"
        if note:
            lines.append(f"• <b>{label}</b> — {html.escape(note)}")
        else:
            lines.append(f"• <b>{label}</b>")
        btns.append([
            InlineKeyboardButton(f"🔍 Cek {label}", callback_data=f"cek:{item_num}"),
            InlineKeyboardButton(f"🗑 Hapus {label}", callback_data=f"watch:del:{item_num}"),
        ])
    btns.append([InlineKeyboardButton("🏠 Menu", callback_data="menu")])
    return "\n".join(lines), InlineKeyboardMarkup(btns)

async def cmd_watch(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ALLOWED_ID:
        return
    if context.args:
        raw = context.args[0].lstrip("#")
        note = " ".join(context.args[1:])
        if raw in last_scan:
            add_watch(raw, last_scan[raw], note)
            await update.message.reply_text(f"⭐ Item <b>#{raw}</b> ditambahkan ke Watchlist.", parse_mode="HTML")
            return
    text, markup = build_watch_view()
    await update.message.reply_text(text, reply_markup=markup, parse_mode="HTML")


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ALLOWED_ID:
        return
    msg = await update.message.reply_text("🩺 Mengecek status sesi Facebook...")
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            context = await browser.new_context(
                storage_state=STATE_FILE,
                viewport={"width": 1280, "height": 800},
                timezone_id="Asia/Jakarta",
            )
            page = await context.new_page()
            await page.goto("https://www.facebook.com/", wait_until="domcontentloaded", timeout=45000)
            await asyncio.sleep(3)
            logged_out = await is_logged_out(page)
            await browser.close()

        if logged_out:
            await msg.edit_text("⚠️ <b>Sesi Facebook: KEDALUWARSA</b>\nPerbarui <code>storageState.json</code>.", parse_mode="HTML")
        else:
            await msg.edit_text(
                "✅ <b>Sesi Facebook: AKTIF</b>\n"
                f"📦 Item tersimpan (SQLite): <b>{len(last_scan)}</b>\n"
                f"⏱ Jadwal aktif: <b>{len(jobs)}</b>",
                parse_mode="HTML",
            )
    except Exception as e:
        await msg.edit_text(f"❌ Gagal cek status: {e}")




def find_price_ref(query_text: str):
    """Cari referensi harga dari price_history berdasarkan kemiripan kata kunci."""
    if not query_text:
        return None
    stop = {
        "paket", "junk", "original", "ori", "tamiya", "non", "dan", "yang",
        "dari", "kondisi", "anggap", "saja", "dapat", "semua", "gambar",
        "merk", "direct", "only", "no", "cancel", "drama", "bid", "open",
        "next", "bin", "closing", "wib", "take", "all", "isi", "pcs", "new",
    }
    words = [w for w in re.findall(r"[a-zA-Z0-9]+", query_text.lower()) if len(w) >= 2 and w not in stop]
    if not words:
        return None
    with sqlite3.connect(DB_FILE) as conn:
        all_rows = conn.execute("SELECT barang, last_bid FROM price_history").fetchall()
        try:
            arch_rows = conn.execute(
                """
                SELECT caption, final_bid FROM album_archive
                WHERE final_bid > 0
                  AND caption NOT LIKE 'Annri Mega Setiawan%'
                  AND caption NOT LIKE '1\n%'
                  AND caption NOT LIKE '3\n%'
              AND caption NOT LIKE 'DIRECT TF ONLY%'
                """
            ).fetchall()
            all_rows.extend([(str(c).splitlines()[0][:100], p) for c, p in arch_rows if c])
        except Exception:
            pass
    scored = []
    q_set = set(words)
    for barang, price in all_rows:
        b_words = {w for w in re.findall(r"[a-zA-Z0-9]+", str(barang).lower()) if len(w) >= 2 and w not in stop}
        overlap = len(q_set & b_words)
        if overlap >= 2 or (len(q_set) == 1 and overlap == 1):
            scored.append((overlap, barang, int(price)))
    if not scored:
        return None
    scored.sort(key=lambda x: x[0], reverse=True)
    best_overlap = scored[0][0]
    matched = [s for s in scored if s[0] == best_overlap]
    prices = [p for _, _, p in matched]
    return {
        "count": len(prices),
        "min": min(prices),
        "avg": int(sum(prices) / len(prices)),
        "max": max(prices),
        "sample": matched[0][1],
    }

def insert_price_history(rows: list, album_title: str = ""):
    with sqlite3.connect(DB_FILE) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS price_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kota TEXT,
                bidder TEXT,
                barang TEXT NOT NULL,
                last_bid INTEGER NOT NULL,
                album_title TEXT DEFAULT '',
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS idx_price_history_uniq
            ON price_history (album_title, kota, barang, last_bid)
        """)
        conn.executemany(
            "INSERT OR IGNORE INTO price_history (kota, bidder, barang, last_bid, album_title) VALUES (?, ?, ?, ?, ?)",
            [
                (
                    str(r.get("kota", "")).strip(),
                    str(r.get("bidder", "")).strip(),
                    str(r.get("barang", "")).strip(),
                    int(r.get("last_bid", 0)),
                    album_title.strip(),
                )
                for r in rows
                if str(r.get("barang", "")).strip() and int(r.get("last_bid", 0) or 0) > 0
            ],
        )

def call_vision_extract_rekap(img_bytes: bytes) -> list:
    b64 = base64.b64encode(img_bytes).decode("utf-8")
    prompt = (
        "Ekstrak semua baris tabel pemenang lelang dari gambar ini menjadi JSON array murni "
        "tanpa markdown/penjelasan. Tiap objek wajib memiliki key: "
        "\"kota\" (string), \"bidder\" (string), \"barang\" (string), \"last_bid\" (integer dalam ribuan, contoh 150). "
        "Jika gambar bukan tabel rekap lelang, kembalikan []."
    )
    payload = {
        "model": LLM_MODEL,
        "temperature": 0,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                ],
            }
        ],
    }
    req = urllib.request.Request(
        f"{LLM_BASE_URL}/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {LLM_API_KEY}",
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=90) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    content = data["choices"][0]["message"]["content"].strip()
    content = re.sub(r"^```(?:json)?\s*|\s*```$", "", content, flags=re.I)
    return json.loads(content)

async def run_import_rekap_album(app: Application, chat_id: int, album_url: str, max_photos: int = 5):
    msg = await app.bot.send_message(chat_id, "🔍 Membuka album rekap & mengambil daftar foto...")
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            context = await browser.new_context(
                storage_state=STATE_FILE,
                viewport={"width": 1280, "height": 900},
                timezone_id="Asia/Jakarta",
            )
            page = await context.new_page()
            await page.goto(album_url, wait_until="domcontentloaded", timeout=60000)
            await asyncio.sleep(4)
            if await is_logged_out(page):
                await browser.close()
                await msg.edit_text("⚠️ Sesi Facebook kedaluwarsa. Perbarui storageState.json!")
                return

            # Ambil judul album sebagai penanda episode
            album_title = ""
            try:
                raw_title = await page.evaluate("""() => {
                    const h1 = document.querySelector('h1');
                    return (h1 && h1.innerText.trim()) || document.title || '';
                }""")
                album_title = str(raw_title).replace("| Facebook", "").strip()[:120]
            except Exception:
                pass
            if not album_title:
                m_set = re.search(r"set=([^&]+)", album_url)
                album_title = m_set.group(1) if m_set else ""

            # Scroll sedikit untuk memastikan semua foto di album termuat
            for _ in range(4):
                await page.mouse.wheel(0, 1500)
                await asyncio.sleep(1.5)

            # Ambil URL halaman foto di dalam album
            photo_links = await page.evaluate("""
                () => {
                    const urls = new Set();
                    for (const a of document.querySelectorAll('a[href*="photo"]')) {
                        const h = a.href;
                        if (h.includes("fbid=") || h.includes("/photo/")) {
                            urls.add(h);
                        }
                    }
                    return Array.from(urls);
                }
            """)

            if not photo_links:
                await browser.close()
                await msg.edit_text("❌ Tidak ditemukan foto di album tersebut.")
                return

            target_links = photo_links[:max_photos]
            await msg.edit_text(f"📸 Ditemukan {len(photo_links)} foto. Memproses {len(target_links)} foto pertama via Vision LLM...")
            total_inserted = 0

            for idx, p_url in enumerate(target_links, start=1):
                try:
                    await page.goto(p_url, wait_until="domcontentloaded", timeout=60000)
                    await asyncio.sleep(3)
                    # Ambil gambar terbesar yang sedang tampil di modal/halaman foto
                    img_url = await page.evaluate("""
                        () => {
                            let best = null;
                            let maxArea = 0;
                            for (const img of document.querySelectorAll('img')) {
                                const r = img.getBoundingClientRect();
                                const area = r.width * r.height;
                                if (area > maxArea && img.src && img.src.startsWith('http')) {
                                    maxArea = area;
                                    best = img.src;
                                }
                            }
                            return best;
                        }
                    """)
                    if not img_url:
                        continue

                    resp = await context.request.get(img_url)
                    if not resp.ok:
                        continue
                    img_bytes = await resp.body()
                    rows = await asyncio.to_thread(call_vision_extract_rekap, img_bytes)
                    if rows:
                        insert_price_history(rows, album_title)
                        total_inserted += len(rows)
                except Exception as e:
                    print(f"Error ekstrak foto rekap #{idx}: {e}", flush=True)

            await browser.close()
            await msg.edit_text(
                f"✅ <b>Import Rekap Selesai!</b>\n"
                f"Foto diproses: <b>{len(target_links)}</b>\n"
                f"Data harga tersimpan: <b>{total_inserted}</b> baris.",
                parse_mode="HTML",
            )
    except Exception as e:
        await msg.edit_text(f"❌ Gagal import album rekap: {e}")


ARCHIVE_DIR = "/app/state/archive"

def save_archive_item(album_url: str, item_num: str, url: str, caption: str, photo_path: str):
    with sqlite3.connect(DB_FILE) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS album_archive (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                album_url TEXT,
                item_num TEXT,
                url TEXT UNIQUE,
                caption TEXT,
                photo_path TEXT,
                final_bid INTEGER DEFAULT 0,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.execute(
            """INSERT OR REPLACE INTO album_archive
               (album_url, item_num, url, caption, photo_path, final_bid)
               VALUES (?, ?, ?, ?, ?, COALESCE((SELECT final_bid FROM album_archive WHERE url = ?), 0))""",
            (album_url, item_num, url, caption, photo_path, url),
        )

def sync_rekap_to_archive() -> int:
    """Cocokkan nomor item di awal nama barang pada price_history ke album_archive."""
    updated = 0
    with sqlite3.connect(DB_FILE) as conn:
        rows = conn.execute("SELECT barang, last_bid FROM price_history").fetchall()
        for barang, last_bid in rows:
            m = re.match(r"^\s*(\d{1,3})\s*[.:\-]", str(barang))
            if not m:
                continue
            num_raw = m.group(1)
            num_norm = str(int(num_raw))
            cur = conn.execute(
                "UPDATE album_archive SET final_bid = ? WHERE item_num IN (?, ?)",
                (int(last_bid), num_raw, num_norm),
            )
            updated += cur.rowcount
    return updated

async def run_archive_album(app: Application, chat_id: int, album_url: str, max_items: int = 30):
    os.makedirs(ARCHIVE_DIR, exist_ok=True)
    msg = await app.bot.send_message(chat_id, f"🗂️ Membuka album untuk diarsipkan (maks {max_items} item)...")
    saved = 0
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            context = await browser.new_context(
                storage_state=STATE_FILE,
                viewport={"width": 1280, "height": 900},
                timezone_id="Asia/Jakarta",
            )
            page = await context.new_page()
            await page.goto(album_url, wait_until="domcontentloaded", timeout=60000)
            await asyncio.sleep(4)
            if await is_logged_out(page):
                await browser.close()
                await msg.edit_text("⚠️ Sesi Facebook kedaluwarsa. Perbarui storageState.json!")
                return

            for _ in range(5):
                await page.mouse.wheel(0, 1500)
                await asyncio.sleep(1.5)

            photo_links = await page.evaluate("""
                () => {
                    const urls = new Set();
                    for (const a of document.querySelectorAll('a[href*="photo"]')) {
                        const h = a.href;
                        if (h.includes("fbid=") || h.includes("/photo/")) {
                            urls.add(h);
                        }
                    }
                    return Array.from(urls);
                }
            """)

            if not photo_links:
                await browser.close()
                await msg.edit_text("❌ Tidak ditemukan foto di album tersebut.")
                return

            target_links = photo_links[:max_items]
            await msg.edit_text(f"📦 Ditemukan {len(photo_links)} item. Mengarsipkan {len(target_links)} item pertama...")

            for idx, p_url in enumerate(target_links, start=1):
                try:
                    await page.goto(p_url, wait_until="domcontentloaded", timeout=60000)
                    await asyncio.sleep(2.5)

                    try:
                        see_more = page.locator('div[role="button"]:has-text("See more"), div[role="button"]:has-text("Lihat selengkapnya")').first
                        if await see_more.count() > 0:
                            await see_more.click(timeout=2000)
                            await asyncio.sleep(0.5)
                    except Exception:
                        pass

                    raw_caption = await page.evaluate("""
                        () => {
                            const main = document.querySelector('div[role="complementary"]') || document.body;
                            return (main.innerText || '').trim();
                        }
                    """)
                    # Hapus zero-width / combining grapheme joiner anti-scraping FB
                    caption = re.sub(r"[\u034f\u200b-\u200f\ufeff]", "", raw_caption)
                    # Ambil teks mulai dari baris nomor item jika ketemu
                    m_start = re.search(r"(?:^|\n)\s*(?:no|nomor|#)?\s*\d{1,3}\s*[.:\-]", caption, flags=re.I)
                    if m_start:
                        caption = caption[m_start.start():].strip()
                    caption = caption[:2000]

                    m_num = re.search(r"\b(?:no|nomor|#)?\s*(\d{1,3})\s*[.:\-]", caption, flags=re.I)
                    item_num = m_num.group(1) if m_num else str(idx)

                    img_url = await page.evaluate("""
                        () => {
                            let best = null;
                            let maxArea = 0;
                            for (const img of document.querySelectorAll('img')) {
                                const r = img.getBoundingClientRect();
                                const area = r.width * r.height;
                                if (area > maxArea && img.src && img.src.startsWith('http')) {
                                    maxArea = area;
                                    best = img.src;
                                }
                            }
                            return best;
                        }
                    """)
                    photo_path = ""
                    if img_url:
                        resp = await context.request.get(img_url)
                        if resp.ok:
                            img_bytes = await resp.body()
                            fname = f"item_{item_num}_{int(datetime.now(WIB).timestamp())}_{idx}.jpg"
                            photo_path = os.path.join(ARCHIVE_DIR, fname)
                            with open(photo_path, "wb") as fp:
                                fp.write(img_bytes)

                    save_archive_item(album_url, item_num, p_url, caption, photo_path)
                    saved += 1
                    if saved % 3 == 0 or idx == len(target_links):
                        try:
                            await msg.edit_text(
                                f"📦 Mengarsipkan: <b>{saved}/{len(target_links)}</b> item (terbaru: <code>#{item_num}</code>)...",
                                parse_mode="HTML",
                            )
                        except Exception:
                            pass
                except Exception as e:
                    print(f"Error arsip #{idx}: {e}", flush=True)

            await browser.close()
            synced = sync_rekap_to_archive()
            await msg.edit_text(
                f"✅ <b>Arsip Album Selesai!</b>\n"
                f"Item tersimpan: <b>{saved}</b> (foto + caption)\n"
                f"Cocok dengan harga rekap: <b>{synced}</b> baris",
                parse_mode="HTML",
            )
    except Exception as e:
        await msg.edit_text(f"❌ Gagal arsip album: {e}")


async def cmd_cari(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ALLOWED_ID:
        return
    if not context.args:
        await update.message.reply_text("Format: <code>/cari &lt;kata kunci&gt;</code>\nContoh: <code>/cari super 1</code>", parse_mode="HTML")
        return
    kw = " ".join(context.args).strip()
    like_kw = f"%{kw}%"
    with sqlite3.connect("/app/state/fb_sniper.db") as conn:
        rows = conn.execute(
            """
            SELECT item_num, final_bid, caption, photo_path
            FROM album_archive
            WHERE caption LIKE ?
              AND caption NOT LIKE 'Annri Mega Setiawan%'
              AND caption NOT LIKE '1
%'
              AND caption NOT LIKE '3
%'
            ORDER BY final_bid DESC
            """,
            (like_kw,),
        ).fetchall()

    if not rows:
        await update.message.reply_text(f"Tidak ada arsip yang cocok untuk <b>{kw}</b>.", parse_mode="HTML")
        return

    bids = [r[1] for r in rows if r[1] and r[1] > 0]
    if bids:
        stats = f"Min: <b>{min(bids)}k</b> | Avg: <b>{int(sum(bids)/len(bids))}k</b> | Max: <b>{max(bids)}k</b> ({len(bids)} ada harga)"
    else:
        stats = "Belum ada data final_bid > 0 untuk kata kunci ini."

    await update.message.reply_text(
        f"🔍 Arsip untuk <b>{kw}</b>: ditemukan <b>{len(rows)}</b> item\n{stats}",
        parse_mode="HTML",
    )

    for item_num, final_bid, cap, photo_path in rows[:3]:
        judul = (cap or "").splitlines()[0][:120]
        harga = f"{final_bid}k" if final_bid else "belum tercatat"
        text = f"<b>#{item_num}</b> — Final Bid: <b>{harga}</b>\n{judul}"
        if photo_path and os.path.exists(photo_path):
            try:
                with open(photo_path, "rb") as img:
                    await update.message.reply_photo(photo=img, caption=text, parse_mode="HTML")
                continue
            except Exception:
                pass
        await update.message.reply_text(text, parse_mode="HTML")


async def cmd_archive(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ALLOWED_ID:
        return
    if not context.args:
        await update.message.reply_text(
            "Format: <code>/archive &lt;url_album&gt; [limit]</code>\n"
            "Contoh: <code>/archive https://www.facebook.com/media/set/?... 30</code>",
            parse_mode="HTML",
        )
        return
    album_url = context.args[0].strip()
    max_items = 30
    if len(context.args) >= 2 and context.args[1].isdigit():
        max_items = max(1, min(300, int(context.args[1])))
    asyncio.create_task(run_archive_album(context.application, update.effective_chat.id, album_url, max_items))

async def cmd_importrekap(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ALLOWED_ID:
        return
    if not context.args:
        await update.message.reply_text(
            "Format: <code>/importrekap &lt;url_album_rekap&gt;</code>",
            parse_mode="HTML",
        )
        return
    album_url = context.args[0].strip()
    max_photos = 5
    if len(context.args) >= 2 and context.args[1].isdigit():
        max_photos = max(1, min(30, int(context.args[1])))
    asyncio.create_task(run_import_rekap_album(context.application, update.effective_chat.id, album_url, max_photos))

async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ALLOWED_ID:
        return
    if not context.args or context.args[0] not in jobs:
        await update.message.reply_text(f"ID tidak ditemukan. Aktif: {list(jobs.keys())}")
        return
    jobs[context.args[0]]["task"].cancel()

async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if query.from_user.id != ALLOWED_ID:
        await query.answer()
        return
    data = query.data

    if data == "menu":
        await query.answer()
        await query.edit_message_text(
            "🤖 <b>FB Auction Sniper — Menu Utama</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"📦 Item tersimpan: <b>{len(last_scan)}</b>\n"
            f"⏱ Jadwal aktif: <b>{len(jobs)}</b>\n\n"
            "Pilih tombol di bawah atau paste link album Facebook.",
            reply_markup=main_menu_markup(),
            parse_mode="HTML",
        )
    elif data.startswith("page:"):
        await query.answer()
        page_num = int(data.split(":")[1])
        text, markup = build_page_message(page_num)
        await query.edit_message_text(text, reply_markup=markup, parse_mode="HTML")
    elif data.startswith("cek:"):
        item_num = data.split(":")[1]
        await query.answer(f"Mengecek #{item_num}...")
        await run_cek(query.message.chat_id, f"#{item_num}", context.application)
    elif data.startswith("askbid:"):
        _, item_num, amount = data.split(":")
        await query.answer()
        markup = InlineKeyboardMarkup([
            [
                InlineKeyboardButton(f"✅ Ya, Bid {amount}", callback_data=f"dobid:{item_num}:{amount}"),
                InlineKeyboardButton("✖ Batal", callback_data=f"cek:{item_num}"),
            ]
        ])
        await context.bot.send_message(
            query.message.chat_id,
            f"⚠️ Konfirmasi kirim komentar <b>{amount}</b> sekarang di item <b>#{item_num}</b>?",
            reply_markup=markup,
            parse_mode="HTML",
        )
    elif data.startswith("dobid:"):
        _, item_num, amount = data.split(":")
        await query.answer("Mengirim bid...")
        if item_num in last_scan:
            url = last_scan[item_num]
            now = datetime.now(WIB)
            job_id = "BID" + str(int(now.timestamp()))[-3:]
            await query.edit_message_text(f"⚡ [{job_id}] Mengirim bid <b>{amount}</b> ke #{item_num}...", parse_mode="HTML")
            asyncio.create_task(run_snipe(context.application, query.message.chat_id, url, amount, now, job_id))
        else:
            await query.edit_message_text("Item tidak ditemukan (perlu /scan ulang).")
    elif data.startswith("snipehint:"):
        item_num = data.split(":")[1]
        await query.answer()
        await context.bot.send_message(
            query.message.chat_id,
            f"⏱ Copy & ubah jam/nominal lalu kirim:\n<code>/snipe #{item_num} 21:59:58 125</code>",
            parse_mode="HTML",
        )
    elif data == "watch:list":
        await query.answer()
        text, markup = build_watch_view()
        await query.edit_message_text(text, reply_markup=markup, parse_mode="HTML")
    elif data.startswith("watch:add:"):
        item_num = data.split(":")[2]
        if item_num in last_scan:
            add_watch(item_num, last_scan[item_num])
            await query.answer(f"⭐ #{item_num} disimpan ke Watchlist!")
        else:
            await query.answer("Item tidak ditemukan di last_scan.", show_alert=True)
    elif data.startswith("watch:del:"):
        item_num = data.split(":")[2]
        remove_watch(item_num)
        await query.answer(f"#{item_num} dihapus dari Watchlist.")
        text, markup = build_watch_view()
        await query.edit_message_text(text, reply_markup=markup, parse_mode="HTML")
    elif data == "rekap:stats":
        await query.answer()
        with sqlite3.connect(DB_FILE) as conn:
            total = conn.execute("SELECT COUNT(*) FROM price_history").fetchone()[0]
        await query.edit_message_text(
            f"📊 <b>Database Harga Rekap</b>\n"
            f"Total data tersimpan: <b>{total}</b> baris.\n\n"
            f"Kirim/forward foto tabel rekap dengan caption <code>/rekap</code> untuk menambah data.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Menu", callback_data="menu")]]),
            parse_mode="HTML",
        )
    elif data == "jobs":
        await query.answer()
        if not jobs:
            await query.edit_message_text("⏱ Tidak ada jadwal snipe aktif.", reply_markup=main_menu_markup())
        else:
            lines = ["⏱ <b>Jadwal Snipe Aktif</b>\n"]
            btns = []
            for jid, info in jobs.items():
                lines.append(f"• <b>[{jid}]</b> {info['target'].strftime('%H:%M:%S')} WIB — <code>{html.escape(info['comment'])}</code>")
                btns.append([InlineKeyboardButton(f"❌ Batalkan [{jid}]", callback_data=f"cancel:{jid}")])
            btns.append([InlineKeyboardButton("🏠 Menu", callback_data="menu")])
            await query.edit_message_text("\n".join(lines), reply_markup=InlineKeyboardMarkup(btns), parse_mode="HTML")
    elif data.startswith("cancel:"):
        jid = data.split(":")[1]
        if jid in jobs:
            jobs[jid]["task"].cancel()
            await query.answer(f"Membatalkan [{jid}]")
        else:
            await query.answer("Jadwal sudah tidak aktif.")
    elif data == "help:scan":
        await query.answer()
        await query.edit_message_text(
            "🔍 <b>Cara Scan Album</b>\n"
            "Cukup paste link album Facebook (mengandung <code>/media/set</code>) langsung ke chat ini, atau ketik:\n"
            "<code>/scan https://www.facebook.com/media/set?...</code>",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Menu", callback_data="menu")]]),
            parse_mode="HTML",
        )
    elif data == "help:all":
        await query.answer()
        await query.edit_message_text(
            "ℹ️ <b>Daftar Perintah</b>\n"
            "• <code>/start</code> — Buka menu tombol interaktif\n"
            "• <code>/scan &lt;url&gt;</code> — Pindai seluruh foto album\n"
            "• <code>/list [hal]</code> — Daftar item dengan tombol cek\n"
            "• <code>/cek #nomor</code> — Cek bid tertinggi & screenshot\n"
            "• <code>/bid #nomor teks</code> — Bid langsung sekarang\n"
            "• <code>/snipe #nomor HH:MM:SS teks</code> — Jadwalkan snipe\n"
            "• <code>/cancel ID</code> — Batalkan jadwal snipe",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Menu", callback_data="menu")]]),
            parse_mode="HTML",
        )

async def post_init(app: Application):
    init_db()
    saved_scan = load_scan_from_db()
    last_scan.update(saved_scan)
    print(f"DB loaded: {len(last_scan)} scan items", flush=True)

    now = datetime.now(WIB)
    for job_id, chat_id, url, comment, target_iso in load_jobs_from_db():
        try:
            target_dt = datetime.fromisoformat(target_iso)
            if target_dt.tzinfo is None:
                target_dt = target_dt.replace(tzinfo=WIB)
            if target_dt > now:
                if comment.startswith("AUTO:"):
                    parts = comment.split(":")
                    m_bid = int(parts[1])
                    e_steps = int(parts[2]) if len(parts) >= 3 else 0
                    task = asyncio.create_task(run_smart_snipe(app, chat_id, url, m_bid, target_dt, job_id, e_steps))
                else:
                    task = asyncio.create_task(run_snipe(app, chat_id, url, comment, target_dt, job_id))
                jobs[job_id] = {"task": task, "url": url, "target": target_dt, "comment": comment}
                print(f"Resumed job [{job_id}] -> {target_dt.strftime('%d-%m %H:%M:%S')} WIB", flush=True)
            else:
                delete_job_from_db(job_id)
        except Exception as e:
            print(f"Failed resume job [{job_id}]: {e}", flush=True)

    await app.bot.set_my_commands([
        BotCommand("start", "Menu tombol interaktif"),
        BotCommand("list", "Lihat daftar item lelang"),
        BotCommand("scan", "Pindai album Facebook"),
        BotCommand("cek", "Cek bid tertinggi item"),
        BotCommand("bid", "Kirim bid sekarang"),
        BotCommand("snipe", "Jadwalkan snipe presisi"),
        BotCommand("autosnipe", "Smart snipe dengan batas max_bid"),
        BotCommand("watch", "Lihat item incaran (Watchlist)"),
        BotCommand("status", "Cek status sesi login FB"),
        BotCommand("importrekap", "Import seluruh album rekap ke SQLite"),
        BotCommand("archive", "Arsipkan foto + caption album ke SQLite"),
        BotCommand("cancel", "Batalkan jadwal snipe"),
    ])

def main():
    app = Application.builder().token(TOKEN).post_init(post_init).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("menu", cmd_start))
    app.add_handler(CommandHandler("scan", cmd_scan))
    app.add_handler(CommandHandler("list", cmd_list))
    app.add_handler(CommandHandler("cek", cmd_cek))
    app.add_handler(CommandHandler("bid", cmd_bid))
    app.add_handler(CommandHandler("snipe", cmd_snipe))
    app.add_handler(CommandHandler("autosnipe", cmd_autosnipe))
    app.add_handler(CommandHandler("watch", cmd_watch))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("importrekap", cmd_importrekap))
    app.add_handler(CommandHandler("archive", cmd_archive))
    app.add_handler(CommandHandler("cari", cmd_cari))
    app.add_handler(CommandHandler("cancel", cmd_cancel))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_plain_link))
    app.run_polling()

if __name__ == "__main__":
    main()
