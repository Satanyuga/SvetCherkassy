import os
import json
import time
import threading
import requests
from flask import Flask, jsonify, send_from_directory, request
from telebot import TeleBot, types
import re
import logging
from datetime import datetime

# Настройка логирования
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(message)s')
logger = logging.getLogger(__name__)

# Украинские месяцы для парсинга
UA_MONTHS = {
    'січня': 1, 'лютого': 2, 'березня': 3, 'квітня': 4,
    'травня': 5, 'червня': 6, 'липня': 7, 'серпня': 8,
    'вересня': 9, 'жовтня': 10, 'листопада': 11, 'грудня': 12
}

# --- КОНФИГУРАЦИЯ ---
ADMIN_ID = 815422710  
TOKEN = os.environ.get("BOT_TOKEN")
GITHUB_TOKEN = os.environ.get("GH_TOKEN")
GITHUB_REPO = os.environ.get("GH_REPO", "Satanyuga/SvetCherkassy")
APP_URL = os.environ.get("APP_URL", "https://svetcherkassy-rw5k.onrender.com") 

app = Flask(__name__)
DATA_FILE = 'data.json'
USERS_FILE = 'users.json'
PRIORITY_FILE = 'admin_priority.json'

import threading

# ============================================================
# СОСТОЯНИЕ В ОТДЕЛЬНОЙ ВЕТКЕ GITHUB (storage)
# Render стирает локальные файлы при рестарте (очереди, уведомления, графики).
# data.json пишется в main с меткой [skip render] (без перезапуска Render),
# остальное - в ветку storage. После рестарта всё возвращается.
# ============================================================
import hashlib
import base64
import email.utils
from datetime import timedelta, timezone

GH_BRANCH = os.environ.get("GH_STORAGE_BRANCH", "storage")
GH_BASE = os.environ.get("GH_BASE_BRANCH", "main")
GH_API = f"https://api.github.com/repos/{GITHUB_REPO}"
STATE_FILES = ['data.json', 'users.json', 'admin_priority.json', 'last_post_id.txt']
GH_LAST_ERROR = None
_gh_lock = threading.Lock()
_gh_branch_ok = False
_gh_hash = {}
_gh_last_alert = 0


# ============================================================
# ТОЧНОЕ ВРЕМЯ ИЗ ИНТЕРНЕТА
# Часы сервера (и тем более телефона) могут врать на минуты и часы.
# Берём время из интернета по заголовку Date (Google → Cloudflare → Telegram),
# запоминаем поправку к локальным часам и применяем её везде.
# Поправка обновляется не чаще раза в час.
# ============================================================
NET_OFFSET = 0.0        # секунды: интернет-время минус локальные часы
NET_SYNCED_AT = 0.0
NET_SOURCE = None
NET_URLS = [
    'https://www.google.com/generate_204',
    'https://www.cloudflare.com/cdn-cgi/trace',
    'https://api.telegram.org',
]


def net_sync_time(force=False):
    """Считает поправку к локальным часам по времени из интернета."""
    global NET_OFFSET, NET_SYNCED_AT, NET_SOURCE
    now = time.time()
    if not force and NET_SYNCED_AT and now - NET_SYNCED_AT < 3600:
        return True
    for url in NET_URLS:
        try:
            t0 = time.time()
            r = requests.head(url, timeout=6, allow_redirects=False)
            t1 = time.time()
            d = r.headers.get('Date')
            if not d:
                continue
            srv = email.utils.parsedate_to_datetime(d)
            if srv is None:
                continue
            if srv.tzinfo is None:
                srv = srv.replace(tzinfo=timezone.utc)
            # заголовок описывает момент генерации ответа (~середина запроса)
            offset = srv.timestamp() - (t0 + t1) / 2
            if abs(offset) > 86400:   # явная ошибка разбора - игнорируем
                continue
            NET_OFFSET = offset
            NET_SYNCED_AT = now
            NET_SOURCE = url
            logger.info(f"🕐 Время синхронизировано с интернетом ({url}), поправка {offset:+.1f} c")
            return True
        except Exception:
            continue
    return False


def net_utcnow():
    """UTC по интернет-времени (с поправкой к локальным часам)."""
    net_sync_time()
    return datetime.now(timezone.utc) + timedelta(seconds=NET_OFFSET)


def kyiv_now():
    """Текущее время Киева (без часового пояса), с точностью из интернета."""
    u = net_utcnow()
    try:
        from zoneinfo import ZoneInfo
        return u.astimezone(ZoneInfo("Europe/Kiev")).replace(tzinfo=None)
    except Exception:
        un = u.replace(tzinfo=None)

        def last_sunday(month):
            d = datetime(un.year, month, 31, 1)
            while d.weekday() != 6:
                d -= timedelta(days=1)
            return d

        # переход на летнее время в 01:00 UTC последнего воскресенья марта/октября
        return un + timedelta(hours=3 if last_sunday(3) <= un < last_sunday(10) else 2)


def fmt_date(dt):
    return dt.strftime("%d.%m.%Y")


def _gh_headers():
    return {"Authorization": f"token {GITHUB_TOKEN}", "Accept": "application/vnd.github+json"}


def _gh_fail(msg):
    """Запоминает ошибку и (не чаще раза в 30 минут) сообщает админу."""
    global GH_LAST_ERROR, _gh_last_alert
    GH_LAST_ERROR = msg
    logger.error(f"❌ GitHub: {msg}")
    tok = os.environ.get("BOT_TOKEN")
    if tok and time.time() - _gh_last_alert > 1800:
        _gh_last_alert = time.time()
        try:
            requests.post(f"https://api.telegram.org/bot{tok}/sendMessage",
                          json={"chat_id": ADMIN_ID, "text": f"⚠️ Не удалось сохранить данные в GitHub:\n{msg}"}, timeout=10)
        except Exception:
            pass
    return False


def gh_ensure_branch():
    """Создаёт ветку storage из main, если её ещё нет."""
    global _gh_branch_ok
    if _gh_branch_ok:
        return True
    if not GITHUB_TOKEN:
        return _gh_fail("GH_TOKEN не задан")
    try:
        r = requests.get(f"{GH_API}/branches/{GH_BRANCH}", headers=_gh_headers(), timeout=10)
        if r.status_code == 200:
            _gh_branch_ok = True
            return True
        if r.status_code != 404:
            return _gh_fail(f"ветка {GH_BRANCH}: {r.status_code}")
        b = requests.get(f"{GH_API}/git/ref/heads/{GH_BASE}", headers=_gh_headers(), timeout=10)
        if b.status_code != 200:
            return _gh_fail(f"нет ветки {GH_BASE}: {b.status_code}")
        c = requests.post(f"{GH_API}/git/refs", headers=_gh_headers(), timeout=10,
                          json={"ref": f"refs/heads/{GH_BRANCH}", "sha": b.json()["object"]["sha"]})
        if c.status_code in (200, 201, 422):  # 422 = уже существует
            _gh_branch_ok = True
            logger.info(f"✅ Ветка {GH_BRANCH} создана")
            return True
        return _gh_fail(f"создание ветки: {c.status_code}")
    except Exception as e:
        return _gh_fail(f"ветка: {e}")


def _gh_put(path, text, message, branch):
    """Один файл в одну ветку. Возвращает True/False."""
    for attempt in range(3):
        try:
            g = requests.get(f"{GH_API}/contents/{path}", params={"ref": branch}, headers=_gh_headers(), timeout=10)
            if g.status_code not in (200, 404):
                return _gh_fail(f"{path} GET {g.status_code}")
            body = {"message": message, "branch": branch,
                    "content": base64.b64encode(text.encode('utf-8')).decode('ascii')}
            if g.status_code == 200:
                body["sha"] = g.json().get("sha")
            p = requests.put(f"{GH_API}/contents/{path}", headers=_gh_headers(), json=body, timeout=20)
            if p.status_code in (200, 201):
                return True
            if p.status_code in (409, 422) and attempt < 2:
                time.sleep(1)
                continue
            return _gh_fail(f"{path} PUT {p.status_code}")
        except Exception as e:
            if attempt == 2:
                return _gh_fail(f"{path}: {e}")
            time.sleep(1)
    return False


def _gh_read(path, branch):
    """Содержимое файла из ветки или None."""
    r = requests.get(f"{GH_API}/contents/{path}", params={"ref": branch}, headers=_gh_headers(), timeout=10)
    if r.status_code != 200:
        return None
    return base64.b64decode(r.json()["content"]).decode('utf-8')


def _gh_commit_time(path, branch):
    """Дата последнего коммита файла в ветке (строка ISO) - чтобы выбрать свежую копию."""
    try:
        r = requests.get(f"{GH_API}/commits", params={"path": path, "sha": branch, "per_page": 1},
                         headers=_gh_headers(), timeout=10)
        if r.status_code == 200 and r.json():
            return r.json()[0]['commit']['committer']['date']
    except Exception:
        pass
    return ''


def gh_push_text(path, text, message="💾 состояние бота", to_main=False):
    """to_main=True (только data.json): график пишется в main, как раньше (виден на GitHub и
    читается сайтом), но с пометкой [skip render] - Render НЕ перезапускается.
    Остальное (очереди, уведомления) лежит в ветке storage.
    Повторно то же содержимое в ту же ветку не отправляется (учёт отдельно по каждой ветке)."""
    global GH_LAST_ERROR
    h = hashlib.md5(text.encode('utf-8')).hexdigest()
    main_key, st_key = (path, GH_BASE), (path, GH_BRANCH)
    with _gh_lock:
        if to_main and GITHUB_TOKEN:
            if _gh_hash.get(main_key) == h:
                return True
            if _gh_put(path, text, message + " [skip render]", GH_BASE):
                _gh_hash[main_key] = h
                GH_LAST_ERROR = None
                logger.info(f"✅ GitHub: {path} сохранён в {GH_BASE}")
                return True
        elif not to_main and _gh_hash.get(st_key) == h:
            return True
        if gh_ensure_branch() and _gh_put(path, text, message, GH_BRANCH):
            _gh_hash[st_key] = h
            if not to_main:
                GH_LAST_ERROR = None
            logger.info(f"✅ GitHub: {path} сохранён в {GH_BRANCH}")
            return True
    return False


def gh_push_file_async(path):
    def _run():
        try:
            with open(path, 'r', encoding='utf-8') as f:
                gh_push_text(path, f.read())
        except Exception as e:
            logger.error(f"❌ GitHub {path}: {e}")
    threading.Thread(target=_run, daemon=True).start()


def gh_pull_all(sync_main=False):
    """После рестарта возвращает users.json, data.json и т.д. (берёт самую свежую копию).
    sync_main=True: если свежий data.json нашёлся не в main - сразу записывает его и в main."""
    if not GITHUB_TOKEN:
        logger.warning("⚠️ GH_TOKEN не задан: очереди пользователей не переживут рестарт")
        return
    for path in STATE_FILES:
        try:
            branches = [GH_BASE, GH_BRANCH] if path == 'data.json' else [GH_BRANCH]
            best = None
            for br in branches:
                text = _gh_read(path, br)
                if text is None:
                    continue
                t = _gh_commit_time(path, br) if len(branches) > 1 else ''
                if best is None or t > best[0]:
                    best = (t, text, br)
            if best:
                with open(path, 'w', encoding='utf-8') as f:
                    f.write(best[1])
                # помечаем как отправленное ТОЛЬКО в ту ветку, откуда взяли
                _gh_hash[(path, best[2])] = hashlib.md5(best[1].encode('utf-8')).hexdigest()
                logger.info(f"📥 Восстановлен {path} (из {best[2]})")
                if sync_main and path == 'data.json' and best[2] != GH_BASE:
                    txt = best[1]
                    threading.Thread(target=gh_push_text, daemon=True,
                                     args=(path, txt, "🔄 Синхронизация графика"),
                                     kwargs={"to_main": True}).start()
        except Exception as e:
            logger.error(f"❌ Восстановление {path}: {e}")


def record_version(data, date_str, group, sched):
    """Запоминает каждую версию графика и минуту суток, когда она опубликована.
    Статистика сайта: прошедшие минуты - по версии, действовавшей тогда, будущие - по последней."""
    versions = data.setdefault('versions', {}).setdefault(date_str, {}).setdefault(group, [])
    if versions and versions[-1].get('s') == sched:
        return False
    try:
        p = int((kyiv_now() - datetime.strptime(date_str, "%d.%m.%Y")).total_seconds() // 60)
    except Exception:
        p = 0
    versions.append({'p': max(0, min(1440, p)), 's': sched})
    return True


def prune_versions(data, keep_days=4):
    """Удаляет версии старых дат, чтобы data.json не разрастался."""
    versions = data.get('versions')
    if not isinstance(versions, dict):
        return
    limit = kyiv_now() - timedelta(days=keep_days)
    for d in list(versions.keys()):
        try:
            if datetime.strptime(d, "%d.%m.%Y") < limit:
                del versions[d]
        except Exception:
            del versions[d]
# ============================================================

# Возвращаем сохранённое состояние после рестарта
gh_pull_all(sync_main=True)

bot = TeleBot(TOKEN, threaded=False) if TOKEN else None

# --- ПАРСИНГ ДАТЫ ---
def parse_date_from_message(text):
    """Парсит дату из украинского текста"""
    current_year = datetime.now().year
    pattern = r'(\d{1,2})\s+(' + '|'.join(UA_MONTHS.keys()) + r')'
    match = re.search(pattern, text.lower())
    
    if match:
        day = int(match.group(1))
        month_name = match.group(2)
        month = UA_MONTHS[month_name]
        date_str = f"{day:02d}.{month:02d}.{current_year}"
        logger.info(f"📅 Распознана дата: {date_str}")
        return date_str
    
    return None

# --- АВТОПИНГ ---
def keep_alive():
    """Пингует сам себя каждые 5 минут"""
    while True:
        try:
            time.sleep(300)
            requests.get(f"{APP_URL}/ping", timeout=10)
            logger.info("🏓 Автопинг")
        except Exception as e:
            logger.error(f"❌ Автопинг: {e}")

# --- ФАЙЛЫ ---
def load_json(filename):
    if not os.path.exists(filename): 
        return {}
    try:
        with open(filename, 'r', encoding='utf-8') as f: 
            return json.load(f)
    except Exception as e:
        logger.error(f"❌ Загрузка {filename}: {e}")
        return {}

def save_json(filename, data):
    try:
        with open(filename, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        logger.info(f"✅ Сохранено {filename}")
        if filename in (USERS_FILE, PRIORITY_FILE):
            gh_push_file_async(filename)
        return True
    except Exception as e:
        logger.error(f"❌ Сохранение {filename}: {e}")
        return False

def update_github_file(content):
    """Сохраняет data.json (в ветку storage - это НЕ перезапускает Render)"""
    ok = gh_push_text('data.json', json.dumps(content, ensure_ascii=False, indent=2), "🔄 Обновление графиков", to_main=True)
    if not ok:
        logger.error(f"❌ GitHub: {GH_LAST_ERROR}")
    return ok

def mark_admin_edit(date_str):
    """Отмечает приоритет админа с временем"""
    priority = load_json(PRIORITY_FILE)
    if 'edited_dates' not in priority:
        priority['edited_dates'] = {}  # Теперь словарь!
    
    # Сохраняем время редактирования
    import time
    priority['edited_dates'][date_str] = time.time()
    save_json(PRIORITY_FILE, priority)
    logger.info(f"📝 Приоритет админа: {date_str}")

# --- ПАРСИНГ ГРАФИКА ---
def parse_schedule_message(text):
    """Парсит графики"""
    schedules = {}
    lines = text.split('\n')
    
    for line in lines:
        line = line.strip()
        if not line:
            continue
            
        match = re.match(r'^(\d+\.\d+)\s*:?\s*(.+)$', line)
        
        if match:
            group = match.group(1).strip()
            # чиним опечатки времени: '12: 00' -> '12:00'
            schedule_text = re.sub(r'(\d{1,2})\s*:\s*(\d{2})', r'\1:\2', match.group(2).strip())
            
            if re.search(r'\d{1,2}:\d{2}', schedule_text):
                schedules[group] = schedule_text
                logger.info(f"📋 Очередь {group}")
    
    return schedules

# --- МЕНЮ ---
def get_menu(uid):
    users = load_json(USERS_FILE)
    u_data = users.get(str(uid), {})
    grp = u_data.get('group', 'Не выбрана')
    is_on = u_data.get('notif_15', False)
    
    notif_text = f"🔔 Уведомлять о изменениях: {'✅ ВКЛ' if is_on else '❌ ВЫКЛ'}"
    
    markup = types.ReplyKeyboardMarkup(resize_keyboard=True)
    markup.add(f"👥 Моя очередь: {grp}")
    markup.add(notif_text)
    return markup

if bot:
    # --- ПЕРЕСЫЛКА ИЗ КАНАЛА ---
    @bot.message_handler(content_types=['text'], func=lambda m: m.from_user.id == ADMIN_ID and m.forward_from_chat is not None)
    def forward_handler(message):
        """Обработка пересылок из канала"""
        text = message.text
        if not text:
            return
        
        logger.info(f"\n📨 Пересылка из {message.forward_from_chat.title if message.forward_from_chat else 'канала'}")
        
        date_str = parse_date_from_message(text)
        if not date_str:
            bot.reply_to(message, "⚠️ Дата не распознана", reply_markup=get_menu(str(message.from_user.id)))
            return
        
        parsed_schedules = parse_schedule_message(text)
        
        if not parsed_schedules:
            bot.reply_to(message, "⚠️ Графики не распознаны", reply_markup=get_menu(str(message.from_user.id)))
            return
        
        data = load_json(DATA_FILE)
        
        if not isinstance(data, dict) or 'dates' not in data:
            data = {'dates': {}}
        
        if date_str not in data['dates']:
            data['dates'][date_str] = {}
        
        updated_groups = []
        for group, schedule in parsed_schedules.items():
            data['dates'][date_str][group] = schedule
            record_version(data, date_str, group, schedule)
            updated_groups.append(group)
        
        prune_versions(data)
        if save_json(DATA_FILE, data):
            logger.info(f"✅ Из канала: {', '.join(updated_groups)}")
            
            github_success = update_github_file(data)
            
            bot.reply_to(message, 
                f"✅ ИЗ КАНАЛА на {date_str}\n\n"
                f"📋 Очереди: {', '.join(sorted(updated_groups))}\n"
                f"🌐 GitHub: {'✅' if github_success else '❌ ' + str(GH_LAST_ERROR)[:150]}\n\n"
                f"ℹ️ БЕЗ приоритета админа",
                reply_markup=get_menu(str(message.from_user.id))
            )
            
            # Уведомления
            users = load_json(USERS_FILE)
            notified_count = 0
            
            for uid_str, u_data in users.items():
                user_group = u_data.get('group')
                
                if user_group in updated_groups:
                    try:
                        schedule_text = data['dates'][date_str][user_group]
                        notification = f"✅ ГРАФИК ИЗ ОБЛЕНЕРГО!\n\n"
                        notification += f"📅 Дата: {date_str}\n\n"
                        notification += f"⚡ Ваша очередь {user_group}:\n{schedule_text}"
                        
                        bot.send_message(int(uid_str), notification)
                        notified_count += 1
                        time.sleep(0.05)
                    except:
                        pass
            

    # --- АДМИН ---
    @bot.message_handler(func=lambda m: m.from_user.id == ADMIN_ID)
    def admin_logic(message):
        text = message.text
        if not text: 
            return

        if "Моя очередь" in text or "Уведомлять о изменениях" in text:
            user_logic(message)
            return

        logger.info(f"\n📨 Админ (ID {ADMIN_ID})")
        
        date_str = parse_date_from_message(text)
        if not date_str:
            logger.warning("⚠️ Дата не распознана")
            bot.reply_to(message, "⚠️ Дата не распознана.\nУкажите: '12 лютого'", reply_markup=get_menu(str(ADMIN_ID)))
            return
        
        parsed_schedules = parse_schedule_message(text)
        
        if not parsed_schedules:
            bot.reply_to(message, "⚠️ Графики не распознаны.\n\nФормат:\n1.1: 01:00 – 04:30", reply_markup=get_menu(str(ADMIN_ID)))
            logger.warning("❌ Графики не распознаны")
            return
        
        data = load_json(DATA_FILE)
        
        if not isinstance(data, dict) or 'dates' not in data:
            data = {'dates': {}}
        
        if date_str not in data['dates']:
            data['dates'][date_str] = {}
        
        updated_groups = []
        
        for group, schedule in parsed_schedules.items():
            data['dates'][date_str][group] = schedule
            record_version(data, date_str, group, schedule)
            updated_groups.append(group)
        
        prune_versions(data)
        if save_json(DATA_FILE, data):
            logger.info(f"✅ Обновлено: {', '.join(updated_groups)}")
            
            # ПРИОРИТЕТ
            mark_admin_edit(date_str)
            
            github_success = update_github_file(data)
            
            confirmation = f"📋 Очереди: {', '.join(sorted(updated_groups))}\n"
            confirmation += f"🌐 GitHub: {'✅' if github_success else '❌ ' + str(GH_LAST_ERROR)[:150]}\n"
            confirmation += "🕒 Действует, пока не придёт более новый график (от вас или из канала)"
            
            bot.reply_to(message, confirmation, reply_markup=get_menu(str(ADMIN_ID)))
            
            users = load_json(USERS_FILE)
            notified_count = 0
            
            for uid_str, u_data in users.items():
                user_group = u_data.get('group')
                
                if user_group in updated_groups:
                    try:
                        schedule_text = data['dates'][date_str][user_group]
                        notification = f"✅ ГРАФИК ИЗ ОБЛЕНЕРГО!\n\n"
                        notification += f"📅 Дата: {date_str}\n\n"
                        notification += f"⚡ Ваша очередь {user_group}:\n{schedule_text}"
                        
                        bot.send_message(int(uid_str), notification)
                        notified_count += 1
                        logger.info(f"✅ Уведомление {uid_str}")
                        time.sleep(0.05)
                    except Exception as e:
                        logger.error(f"❌ Ошибка {uid_str}: {e}")
            
            logger.info(f"\n✅ Готово: {notified_count} уведомлений")
        else:
            bot.reply_to(message, "❌ Ошибка сохранения", reply_markup=get_menu(str(ADMIN_ID)))

    # --- ЮЗЕРЫ ---
    @bot.message_handler(commands=['start'])
    def start(message):
        uid = str(message.from_user.id)
        users = load_json(USERS_FILE)
        
        if uid not in users:
            users[uid] = {'group': None, 'notif_15': False}
            save_json(USERS_FILE, users)
        
        welcome = "⚡ Добро пожаловать!\n\nВыберите очередь через меню."
        bot.send_message(message.chat.id, welcome, reply_markup=get_menu(message.from_user.id))

    @bot.message_handler(func=lambda m: True)
    def user_logic(message):
        uid = str(message.from_user.id)
        msg_text = message.text

        if "Моя очередь" in msg_text:
            markup = types.InlineKeyboardMarkup(row_width=3)
            gs = ['1.1','1.2','2.1','2.2','3.1','3.2','4.1','4.2','5.1','5.2','6.1','6.2']
            btns = [types.InlineKeyboardButton(g, callback_data=f"set_g_{g}") for g in gs]
            markup.add(*btns)
            bot.send_message(message.chat.id, "Выберите очередь:", reply_markup=markup)
            
        elif "Уведомлять о изменениях" in msg_text:
            users = load_json(USERS_FILE)
            if uid not in users: 
                users[uid] = {'group': None, 'notif_15': False}
            
            users[uid]['notif_15'] = not users[uid]['notif_15']
            save_json(USERS_FILE, users)
            
            status = "ВКЛЮЧЕНЫ ✅" if users[uid]['notif_15'] else "ВЫКЛЮЧЕНЫ ❌"
            bot.send_message(message.chat.id, f"🔔 Уведомления {status}", reply_markup=get_menu(uid))
        else:
            if message.from_user.id != ADMIN_ID:
                bot.send_message(message.chat.id, "⛔ Используйте меню", reply_markup=get_menu(uid))

    @bot.callback_query_handler(func=lambda call: call.data.startswith("set_g_"))
    def callback_handler(call):
        group = call.data.replace("set_g_", "")
        uid = str(call.from_user.id)
        users = load_json(USERS_FILE)
        
        if uid not in users: 
            users[uid] = {'group': None, 'notif_15': False}
            
        users[uid]['group'] = group
        save_json(USERS_FILE, users)
        
        bot.answer_callback_query(call.id, f"✅ Очередь {group}")
        bot.edit_message_text(f"✅ Очередь: {group}", call.message.chat.id, call.message.message_id)
        
        data = load_json(DATA_FILE)
        now = kyiv_now()
        today = fmt_date(now)
        tomorrow = fmt_date(now + timedelta(days=1))
        dates = data.get('dates', {}) if isinstance(data, dict) else {}

        def day_text(d):
            return dates.get(d, {}).get(group) or "график ещё не опубликован"

        info = (f"📍 Очередь: {group}\n\n"
                f"📅 Сегодня {today}\n⚡ Отключения: {day_text(today)}\n\n"
                f"📅 Завтра {tomorrow}\n⚡ Отключения: {day_text(tomorrow)}")
        bot.send_message(call.message.chat.id, info, reply_markup=get_menu(uid))

# --- ЗАПУСК БОТА ---
def setup_webhook():
    """Настройка webhook вместо polling"""
    if not bot:
        logger.error("❌ Бот не создан")
        return
    
    try:
        # Удаляем старый webhook
        bot.remove_webhook()
        time.sleep(1)
        
        # Устанавливаем новый webhook
        webhook_url = f"{APP_URL}/webhook/{TOKEN}"
        bot.set_webhook(url=webhook_url)
        logger.info(f"✅ Webhook установлен: {webhook_url}")
    except Exception as e:
        logger.error(f"❌ Ошибка webhook: {e}")

# --- WEB ---
@app.route('/')
def index():
    response = send_from_directory('.', 'index.html')
    response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    response.headers['Pragma'] = 'no-cache'
    response.headers['Expires'] = '0'
    return response

@app.route('/data.json')
def get_data():
    response = jsonify(load_json(DATA_FILE))
    response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    response.headers['Pragma'] = 'no-cache'
    response.headers['Expires'] = '0'
    return response

@app.route('/manifest.json')
def manifest():
    return send_from_directory('.', 'manifest.json')

@app.route('/sw.js')
def service_worker():
    response = send_from_directory('.', 'sw.js')
    response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    response.headers['Pragma'] = 'no-cache'
    response.headers['Expires'] = '0'
    return response

@app.route(f'/webhook/{TOKEN}', methods=['POST'])
def webhook():
    """Обработчик webhook от Telegram"""
    if request.headers.get('content-type') == 'application/json':
        json_string = request.get_data().decode('utf-8')
        update = types.Update.de_json(json_string)
        bot.process_new_updates([update])
        return '', 200
    else:
        return '', 403

@app.route('/ping')
def ping(): 
    return "PONG"

@app.route('/time')
def server_time():
    """Точное время Киева по интернету (для клиентов с неверными часами)."""
    k = kyiv_now()
    return jsonify({
        "kyiv": k.strftime("%Y-%m-%d %H:%M:%S"),
        "kyiv_iso": k.strftime("%Y-%m-%dT%H:%M:%S"),
        "ts": int((net_utcnow().replace(tzinfo=timezone.utc)).timestamp()),
        "offset": round(NET_OFFSET, 1),
        "source": NET_SOURCE
    })

@app.route('/status')
def status():
    data = load_json(DATA_FILE)
    users = load_json(USERS_FILE)
    
    return jsonify({
        "schedules_count": len(data),
        "users_count": len(users),
        "github_token_set": bool(GITHUB_TOKEN),
        "bot_token_set": bool(TOKEN),
        "storage_last_error": GH_LAST_ERROR
    })

if __name__ == '__main__':
    print("\n" + "="*60)
    print("🚀 ЗАПУСК")
    print("="*60)
    print(f"✅ BOT_TOKEN: {'Да' if TOKEN else '❌'}")
    print(f"✅ GH_TOKEN: {'Да' if GITHUB_TOKEN else '⚠️'}")
    print(f"✅ ADMIN_ID: {ADMIN_ID}")
    print("="*60 + "\n")
    
    ping_thread = threading.Thread(target=keep_alive, daemon=True)
    ping_thread.start()
    logger.info("🏓 Автопинг активирован")
    
    # WEBHOOK вместо polling!
    if bot:
        setup_webhook()
    
    logger.info("🌐 Запуск веб-сервера")
    app.run(host='0.0.0.0', port=int(os.environ.get("PORT", 10000)))
