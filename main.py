import os
import asyncio
import threading
import json
import time
import requests
import subprocess
import logging
from flask import Flask
from telegram import Update
from telegram.ext import ApplicationBuilder, CommandHandler, MessageHandler, filters, ContextTypes
import yt_dlp

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
logger = logging.getLogger(__name__)

TOKEN = "9234893293:AAH2D0btjTHGawsfVSkI2_rq1rS1-Q0b71A"
CHANNEL_ID = "-1003855454152"
MIXDROP_API_KEY = "7XWBFLVG92gjsKnc"
MIXDROP_EMAIL = "mllegend249@gmail.com"
MIXDROP_FOLDER_ID = os.getenv('MIXDROP_FOLDER_ID')
PORT = int(os.getenv('PORT', 10000))

LINKS = []
WATCH_FILE = "watchlist.json"
recording_tasks = {}
background_tasks = set()
bot_app = None

app_web = Flask(__name__)
@app_web.route('/')
def home(): return "Bot is Alive!"
@app_web.route('/health')
def health(): return "OK", 200
@app_web.route('/ping')
def ping(): return "Pong! Bot Alive!", 200
def run_web(): app_web.run(host="0.0.0.0", port=PORT)

def load_watchlist():
    data = []; seen = set()
    if os.path.exists(WATCH_FILE):
        try:
            with open(WATCH_FILE, 'r') as f:
                data = json.load(f)
                for item in data: seen.add(item['url'])
        except Exception:
            logger.exception("watchlist.json කියවන්න බැරි වුනා")
            data = []
    for url in LINKS:
        if url and url not in seen and "example.com" not in url:
            data.append({'url': url, 'title': 'Live'}); seen.add(url)
    return data

def save_watchlist(data):
    with open(WATCH_FILE, 'w') as f: json.dump(data, f, indent=2)

def get_m3u8_link(url):
    try:
        result = subprocess.run(['yt-dlp', '-g', '--no-warnings', '--no-playlist', '-S', 'res:480', url],
                                capture_output=True, text=True, timeout=30)
        out = result.stdout.strip()
        if not out:
            logger.warning("m3u8 හම්බුනේ නෑ: %s | %s", url, result.stderr.strip()[-300:])
            return None
        m3u8 = out.split('\n')[0]
        return m3u8 if m3u8.startswith('http') else None
    except Exception:
        logger.exception("get_m3u8_link fail: %s", url)
        return None

def get_title(url):
    try:
        with yt_dlp.YoutubeDL({'quiet': True, 'no_warnings': True, 'noplaylist': True}) as ydl:
            info = ydl.extract_info(url, download=False)
            return info.get('title', 'Live'), info.get('thumbnail', None)
    except Exception:
        logger.exception("get_title fail: %s", url)
        return "Live", None

def download_thumb(thumb_url, title):
    if not thumb_url:
        logger.warning("Thumbnail URL එකක් නෑ: %s", title)
        return None
    try:
        os.makedirs('downloads', exist_ok=True)
        safe = "".join(c for c in title if c.isalnum() or c in (' ', '-', '_')).strip()[:30]
        path = f"downloads/{safe}_{int(time.time())}_thumb.jpg"
        r = requests.get(thumb_url, timeout=20, headers={'User-Agent': 'Mozilla/5.0'})
        logger.info("Thumb status: %s", r.status_code)
        if r.status_code == 200:
            with open(path, 'wb') as f: f.write(r.content)
            return path
        logger.warning("Thumbnail download fail, status=%s", r.status_code)
    except Exception:
        logger.exception("Thumbnail download fail: %s", title)
    return None

def upload_to_mixdrop(file_path):
    try:
        with open(file_path, 'rb') as f:
            files = {'file': (os.path.basename(file_path), f)}
            data = {'email': MIXDROP_EMAIL, 'key': MIXDROP_API_KEY}
            if MIXDROP_FOLDER_ID:
                data['folder'] = MIXDROP_FOLDER_ID
            r = requests.post("https://ul.mixdrop.ag/api", files=files, data=data, timeout=None)
            logger.info("MixDrop response: %s", r.text)
            res = r.json()
            if res.get('success'):
                return f"https://mixdrop.ag/f/{res['result']['fileref']}"
            logger.warning("MixDrop upload success නෑ: %s", res)
            return None
    except Exception:
        logger.exception("MixDrop upload fail: %s", file_path)
        return None

def get_duration(file_path):
    try:
        result = subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'format=duration',
                                 '-of', 'default=noprint_wrappers=1:nokey=1', file_path],
                                capture_output=True, text=True)
        return float(result.stdout.strip())
    except Exception:
        logger.exception("get_duration fail: %s", file_path)
        return 0

async def send_channel(text):
    if not bot_app: return
    try:
        await bot_app.bot.send_message(chat_id=CHANNEL_ID, text=text)
    except Exception:
        logger.exception("Channel message එක යවන්න බැරි වුනා: %s", text[:80])

async def split_and_send_telegram(bot, full_file, title, part_label):
    part_num = 0; offset = 0
    total_duration = await asyncio.to_thread(get_duration, full_file)
    logger.info("Splitting %s (%ss) into 45MB...", part_label, total_duration)
    base_name = os.path.splitext(full_file)[0]
    while True:
        part_num += 1
        part_file = f"{base_name}_tg{part_num}.mp4"
        cmd = ['ffmpeg', '-y', '-ss', str(offset), '-i', full_file, '-fs', '45M',
               '-c', 'copy', '-bsf:a', 'aac_adtstoasc',
               '-movflags', '+faststart', part_file]
        await asyncio.to_thread(subprocess.run, cmd, capture_output=True)

        if not os.path.exists(part_file) or os.path.getsize(part_file) < 100000:
            if os.path.exists(part_file):
                try: os.remove(part_file)
                except Exception: logger.exception("Part file එක අයින් කරන්න බැරි වුනා: %s", part_file)
            break

        sent_ok = False
        for attempt in range(1, 4):
            try:
                with open(part_file, 'rb') as vid:
                    await bot.send_video(chat_id=CHANNEL_ID, video=vid,
                        caption=f"{title}\n\n{part_label} - Part {part_num}\n45MB | LIVE RECORD\n\nEnjoy!")
                sent_ok = True
                break
            except Exception:
                logger.exception("Video යවන්න බැරි වුනා, try %s/3: Part %s", attempt, part_num)
                await asyncio.sleep(10)
        if not sent_ok:
            try:
                with open(part_file, 'rb') as doc:
                    await bot.send_document(chat_id=CHANNEL_ID, document=doc,
                        caption=f"{title} - {part_label} Part {part_num}")
            except Exception:
                logger.exception("Document විදියටත් යවන්න බැරි වුනා: Part %s", part_num)

        part_dur = await asyncio.to_thread(get_duration, part_file)
        try: os.remove(part_file)
        except Exception: logger.exception("Part file එක අයින් කරන්න බැරි වුනා: %s", part_file)

        if part_dur <= 0: break
        offset += part_dur
        if offset >= total_duration - 1: break
        logger.info("ඊළඟ 45MB part එකට තත්පර 10ක් ඉන්නවා...")
        await asyncio.sleep(10)
    return part_num

# Upload + split background එකේ. MixDrop success වෙනකම් file එක delete කරන්නේ නෑ.
async def process_part(full_file, title, label, results):
    try:
        size_mb = os.path.getsize(full_file) / (1024 * 1024)
        mix_link = None
        attempt = 0
        while not mix_link:
            attempt += 1
            await send_channel(f"Uploading {label} to MixDrop... (Try {attempt})\n{title}\n{size_mb:.1f} MB")
            mix_link = await asyncio.to_thread(upload_to_mixdrop, full_file)
            if mix_link:
                results['links'].append((label, mix_link))
                logger.info("%s MixDrop success, try %s", label, attempt)
            else:
                logger.warning("%s upload fail, තත්පර 30කින් ආයෙ try කරනවා. File එක තියාගන්නවා: %s", label, full_file)
                await asyncio.sleep(30)

        await send_channel(f"Splitting {label} into 45MB Parts...\n{title}")
        tg_parts = await split_and_send_telegram(bot_app.bot, full_file, title, label)
        results['tg_parts'] += tg_parts
    except Exception:
        logger.exception("process_part fail: %s %s", title, label)
    finally:
        # මෙතනට එන්නේ upload එකත් split එකත් ඉවර වුනාට පස්සේ විතරයි
        try: os.remove(full_file)
        except Exception: logger.exception("Full file එක අයින් කරන්න බැරි වුනා: %s", full_file)

def spawn_background(coro):
    task = asyncio.create_task(coro)
    background_tasks.add(task)
    task.add_done_callback(background_tasks.discard)
    return task

async def record_live(url, title, thumb_url=None):
    os.makedirs('downloads', exist_ok=True)
    logger.info("Recording started (FULL): %s", title)

    if not thumb_url:
        _, thumb_url = await asyncio.to_thread(get_title, url)
    thumb_path = await asyncio.to_thread(download_thumb, thumb_url, title) if thumb_url else None
    await send_channel(f"LIVE STARTED!\n\n{title}\n\nFull Recording Started...\nFull MixDrop + 45MB Parts Channel!")

    safe_title = "".join(c for c in title if c.isalnum() or c in (' ', '-', '_')).strip()[:30]
    results = {'links': [], 'tg_parts': 0}
    part_tasks = []
    full_part_no = 0

    while True:
        m3u8 = await asyncio.to_thread(get_m3u8_link, url)
        if not m3u8:
            logger.info("Live ended: %s", title)
            break

        full_part_no += 1
        label = f"FULL Part {full_part_no}"
        if full_part_no > 1:
            await send_channel(f"Live Reconnected!\n{title}\n{label} Recording Started...")

        # නමට වෙලාව දානවා, crash වෙලා ඉතුරු වුනු file එක උඩින් ලියවෙන්නේ නෑ
        full_file = f"downloads/{safe_title}_{label.replace(' ', '_')}_{int(time.time())}.mp4"
        # Fragmented mp4: මැදදි crash වුනත් file එක play කරන්න පුළුවන්
        cmd = ['ffmpeg', '-y', '-reconnect', '1', '-reconnect_streamed', '1',
               '-reconnect_delay_max', '3', '-i', m3u8, '-fs', '350M',
               '-c', 'copy', '-bsf:a', 'aac_adtstoasc',
               '-movflags', '+frag_keyframe+empty_moov+default_base_moof', full_file]
        logger.info("Recording %s...", label)
        try:
            await asyncio.to_thread(subprocess.run, cmd, capture_output=True, timeout=7200)
        except Exception:
            logger.exception("%s record කරද්දී error/timeout", label)

        if not os.path.exists(full_file) or os.path.getsize(full_file) < 100000:
            try: os.remove(full_file)
            except Exception: logger.exception("හිස් file එක අයින් කරන්න බැරි වුනා: %s", full_file)
            await asyncio.sleep(3)
            if await asyncio.to_thread(get_m3u8_link, url):
                full_part_no -= 1
                continue
            break

        logger.info("%s recorded: %.1f MB", label, os.path.getsize(full_file) / (1024 * 1024))
        # Upload එක background එකේ, record එක දිගටම යනවා
        part_tasks.append(spawn_background(process_part(full_file, title, label, results)))

        await asyncio.sleep(3)
        if not await asyncio.to_thread(get_m3u8_link, url):
            break

    # Live ඉවරයි, හැබැයි upload ඔක්කොම ඉවර වෙනකම් final message එක යවන්නේ නෑ
    if part_tasks:
        await asyncio.gather(*part_tasks, return_exceptions=True)

    if bot_app:
        text = f"LIVE ENDED!\n\n{title}\n\nTotal Telegram Parts: {results['tg_parts']}\n45MB Each\n\n"
        if results['links']:
            text += "MixDrop FULL Links:\n\n"
            for label, link in sorted(results['links']):
                text += f"{label}: {link}\n"
        text += "\nRecording Complete!\nThanks for Watching!"
        try:
            if thumb_path and os.path.exists(thumb_path):
                try:
                    with open(thumb_path, 'rb') as photo:
                        await bot_app.bot.send_photo(chat_id=CHANNEL_ID, photo=photo,
                            caption=f"LIVE ENDED!\n\n{title}\n\nRecording Complete!")
                    try: os.remove(thumb_path)
                    except Exception: logger.exception("Thumbnail එක අයින් කරන්න බැරි වුනා")
                except Exception:
                    logger.exception("Thumbnail එක යවන්න බැරි වුනා")
            sent = await bot_app.bot.send_message(chat_id=CHANNEL_ID, text=text)
            try:
                await bot_app.bot.pin_chat_message(chat_id=CHANNEL_ID,
                    message_id=sent.message_id, disable_notification=True)
                logger.info("Pinned: %s", title)
            except Exception:
                logger.exception("Pin කරන්න බැරි වුනා, bot admin ද බලන්න")
        except Exception:
            logger.exception("Final message එක යවන්න බැරි වුනා")

    logger.info("Finished: %s - %s parts - %s", title, results['tg_parts'], results['links'])

# Crash වෙලා ඉතුරු වුනු files ආයෙ start වෙද්දී upload කරනවා
async def recover_leftovers():
    await asyncio.sleep(15)
    try:
        if not os.path.isdir('downloads'): return
        for name in sorted(os.listdir('downloads')):
            path = os.path.join('downloads', name)
            if not name.endswith('.mp4') or '_tg' in name: continue
            if os.path.getsize(path) < 100000:
                try: os.remove(path)
                except Exception: logger.exception("හිස් leftover එක අයින් කරන්න බැරි වුනා: %s", path)
                continue
            logger.info("Leftover file එකක් හම්බුනා, upload කරනවා: %s", path)
            await send_channel(f"Recovered Recording Found!\n\n{name}\n\nUploading to MixDrop + 45MB Parts...")
            results = {'links': [], 'tg_parts': 0}
            await process_part(path, name, "RECOVERED", results)
            if results['links']:
                await send_channel(f"Recovered Recording Complete!\n\n{name}\n\nMixDrop FULL Links:\n{results['links'][0][1]}")
    except Exception:
        logger.exception("recover_leftovers fail")

async def monitor_loop():
    await asyncio.sleep(10)
    while True:
        try:
            for item in load_watchlist():
                url = item['url']; title = item.get('title', 'Live')
                if url in recording_tasks: continue
                if await asyncio.to_thread(get_m3u8_link, url):
                    real_title, thumb = await asyncio.to_thread(get_title, url)
                    if real_title and real_title != "Live": title = real_title
                    task = asyncio.create_task(record_live(url, title, thumb))
                    recording_tasks[url] = task
                    task.add_done_callback(lambda t, u=url: recording_tasks.pop(u, None))
        except Exception:
            logger.exception("Monitor loop error")
        await asyncio.sleep(30)

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message: return
    await update.message.reply_text("Welcome!\n\nCartoon Live Auto Record Bot!\n\nCommands:\n/add <link>\n/list\n/remove <link>\n/live\n/record <link>")

async def add_site(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if not msg or not context.args:
        await msg.reply_text("Usage: /add <link>"); return
    url = context.args[0].strip()
    watchlist = load_watchlist()
    if any(x['url'] == url for x in watchlist):
        await msg.reply_text("Already Added!"); return
    title, _ = await asyncio.to_thread(get_title, url)
    watchlist.append({'url': url, 'title': title}); save_watchlist(watchlist)
    await msg.reply_text(f"Added Successfully!\n\n{title}\n{url}")

async def list_sites(update: Update, context: ContextTypes.DEFAULT_TYPE):
    watchlist = load_watchlist()
    if not watchlist:
        await update.message.reply_text("No Sites Added Yet!"); return
    text = "Watchlist:\n\n"
    for i, item in enumerate(watchlist, 1):
        status = "RECORDING" if item['url'] in recording_tasks else "Waiting..."
        text += f"{i}. {item.get('title','Live')}\n{status}\n{item['url']}\n\n"
    await update.message.reply_text(text)

async def remove_site(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if not msg or not context.args:
        await msg.reply_text("Usage: /remove <link>"); return
    url = context.args[0].strip()
    watchlist = load_watchlist()
    new_list = [x for x in watchlist if x['url'] != url]
    if len(new_list) == len(watchlist):
        await msg.reply_text("Not Found!"); return
    save_watchlist(new_list)
    await msg.reply_text(f"Removed!\n{url}")

async def live_now(update: Update, context: ContextTypes.DEFAULT_TYPE):
    watchlist = load_watchlist()
    if not watchlist:
        await update.message.reply_text("Watchlist Empty!"); return
    await update.message.reply_text("Checking Live...")
    text = "Live Status:\n\n"
    for item in watchlist:
        m3u8 = await asyncio.to_thread(get_m3u8_link, item['url'])
        text += f"{'LIVE' if m3u8 else 'OFFLINE'} - {item.get('title','Live')}\n"
    await update.message.reply_text(text)

async def record_now(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if not msg or not context.args:
        await msg.reply_text("Usage: /record <link>"); return
    url = context.args[0].strip()
    if url in recording_tasks:
        await msg.reply_text("Already Recording!"); return
    await msg.reply_text("Checking if Live...")
    if not await asyncio.to_thread(get_m3u8_link, url):
        await msg.reply_text("Not Live Yet."); return
    title, thumb = await asyncio.to_thread(get_title, url)
    task = asyncio.create_task(record_live(url, title, thumb))
    recording_tasks[url] = task
    task.add_done_callback(lambda t, u=url: recording_tasks.pop(u, None))
    await msg.reply_text(f"Recording Started!\n\n{title}")

async def handle_user_video(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if not msg: return
    try:
        if msg.video:
            await context.bot.send_video(chat_id=CHANNEL_ID, video=msg.video.file_id)
        elif msg.document and msg.document.mime_type and msg.document.mime_type.startswith('video'):
            await context.bot.send_document(chat_id=CHANNEL_ID, document=msg.document.file_id)
    except Exception:
        logger.exception("Video forward fail")

def main():
    global bot_app
    if not TOKEN:
        raise RuntimeError("TOKEN environment variable එක දාලා නෑ")
    threading.Thread(target=run_web, daemon=True).start()
    app = ApplicationBuilder().token(TOKEN).build()
    bot_app = app
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("add", add_site))
    app.add_handler(CommandHandler("list", list_sites))
    app.add_handler(CommandHandler("remove", remove_site))
    app.add_handler(CommandHandler("live", live_now))
    app.add_handler(CommandHandler("record", record_now))
    app.add_handler(MessageHandler(filters.VIDEO | filters.Document.VIDEO, handle_user_video))
    logger.info("Bot started on port %s", PORT)
    loop = asyncio.get_event_loop()
    loop.create_task(monitor_loop())
    loop.create_task(recover_leftovers())
    app.run_polling(drop_pending_updates=True, allowed_updates=Update.ALL_TYPES)

if __name__ == "__main__":
    asyncio.set_event_loop(asyncio.new_event_loop())
    main()
