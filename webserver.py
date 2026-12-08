import os
import sqlite3
import hashlib
import secrets
import time
import json
import random
import base64
import threading
import urllib.request
import urllib.parse
from collections import deque
import psycopg2
from psycopg2 import pool
from flask import Flask, render_template, request, jsonify
from flask_socketio import SocketIO, emit, join_room, leave_room
from pywebpush import webpush, WebPushException

app = Flask(
    __name__,
    template_folder='templates',
    static_folder='static'
)
app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY', 'speczvyazok_secret_key_2026')

socketio = SocketIO(
    app,
    cors_allowed_origins="*",
    max_http_buffer_size=25 * 1024 * 1024,
    async_mode=None,
    ping_timeout=30,
    ping_interval=10
)

DATABASE_URL = os.environ.get('DATABASE_URL')
VAPID_PUBLIC_KEY = os.environ.get('VAPID_PUBLIC_KEY', '')
VAPID_PRIVATE_KEY = os.environ.get('VAPID_PRIVATE_KEY', '')
VAPID_CLAIM_EMAIL = os.environ.get('VAPID_CLAIM_EMAIL', 'mailto:admin@example.com')
CLOUDINARY_URL = os.environ.get('CLOUDINARY_URL', '')
ADMIN_USERNAME = os.environ.get('ADMIN_USERNAME', '').strip()

# --- БАЗА ДАННЫХ ---

_pg_pool = None

class PooledConnWrapper:
    def __init__(self, conn, pg_pool):
        self._conn = conn
        self._pool = pg_pool
        self._closed = False

    def cursor(self):
        return self._conn.cursor()

    def commit(self):
        return self._conn.commit()

    def rollback(self):
        return self._conn.rollback()

    def close(self):
        if not self._closed:
            self._closed = True
            try:
                if not self._conn.closed:
                    self._conn.rollback()
                    self._pool.putconn(self._conn)
                else:
                    self._pool.putconn(self._conn, close=True)
            except Exception:
                pass

def _clean_pg_url(raw_url):
    url = raw_url.replace("postgres://", "postgresql://", 1)
    parsed = urllib.parse.urlparse(url)
    qs = urllib.parse.parse_qs(parsed.query)
    qs.pop('channel_binding', None)
    if 'sslmode' not in qs:
        qs['sslmode'] = ['require']
    new_query = urllib.parse.urlencode(qs, doseq=True)
    return urllib.parse.urlunparse(parsed._replace(query=new_query))

def _init_pg_pool():
    global _pg_pool
    if _pg_pool is None and DATABASE_URL:
        clean_url = _clean_pg_url(DATABASE_URL)
        _pg_pool = pool.ThreadedConnectionPool(1, 10, dsn=clean_url, connect_timeout=10)
    return _pg_pool

def get_db():
    if DATABASE_URL:
        pg_pool = _init_pg_pool()
        conn = pg_pool.getconn()
        try:
            with conn.cursor() as c:
                c.execute("SELECT 1")
            conn.commit()
        except Exception:
            try:
                pg_pool.putconn(conn, close=True)
            except Exception:
                pass
            conn = pg_pool.getconn()
        return PooledConnWrapper(conn, pg_pool), 'postgres'
    else:
        BASE_DIR = os.path.dirname(os.path.abspath(__file__))
        DB_PATH = os.path.join(BASE_DIR, "messenger.db")
        conn = sqlite3.connect(DB_PATH, timeout=10)
        return conn, 'sqlite'

_channels_cache = {'data': None, 'ts': 0}
_users_cache = {'data': None, 'ts': 0}

def _invalidate_caches():
    _channels_cache['ts'] = 0
    _users_cache['ts'] = 0

def _purge_expired_records():
    try:
        conn, db_type = get_db()
        cur = conn.cursor()
        now = int(time.time())
        cutoff_session = now - (30 * 86400)
        if db_type == 'postgres':
            cur.execute("DELETE FROM sessions WHERE created_at > 0 AND created_at < %s", (cutoff_session,))
            cur.execute("DELETE FROM messages WHERE expires_at > 0 AND expires_at <= %s", (now,))
        else:
            cur.execute("DELETE FROM sessions WHERE created_at > 0 AND created_at < ?", (cutoff_session,))
            cur.execute("DELETE FROM messages WHERE expires_at > 0 AND expires_at <= ?", (now,))
        conn.commit()
        conn.close()
    except Exception:
        pass

def _keepalive_db_loop():
    tick = 0
    while True:
        time.sleep(30)
        tick += 1
        _purge_expired_records()
        if tick % 8 == 0 and DATABASE_URL:
            try:
                conn, _ = get_db()
                with conn.cursor() as c:
                    c.execute("SELECT 1")
                conn.commit()
                conn.close()
            except Exception:
                pass

_keepalive_started = False
_keepalive_lock = threading.Lock()

def _start_keepalive_once():
    global _keepalive_started
    with _keepalive_lock:
        if not _keepalive_started:
            _keepalive_started = True
            threading.Thread(target=_keepalive_db_loop, daemon=True).start()

def _ensure_extra_schema(cur, conn, db_type):
    if db_type == 'postgres':
        for sql in [
            "ALTER TABLE messages ADD COLUMN IF NOT EXISTS expires_at BIGINT DEFAULT 0;",
            """CREATE TABLE IF NOT EXISTS runner_scores (
                username VARCHAR(255) PRIMARY KEY,
                score INT DEFAULT 0,
                updated_at BIGINT DEFAULT 0
            );"""
        ]:
            try:
                cur.execute(sql)
                conn.commit()
            except Exception:
                conn.rollback()
        if ADMIN_USERNAME:
            try:
                cur.execute("UPDATE users SET role = 'admin' WHERE username = %s;", (ADMIN_USERNAME,))
                conn.commit()
            except Exception:
                conn.rollback()
    else:
        for sql in [
            "ALTER TABLE messages ADD COLUMN expires_at INTEGER DEFAULT 0",
            """CREATE TABLE IF NOT EXISTS runner_scores (
                username TEXT PRIMARY KEY,
                score INTEGER DEFAULT 0,
                updated_at INTEGER DEFAULT 0
            )"""
        ]:
            try:
                cur.execute(sql)
                conn.commit()
            except Exception:
                pass
        if ADMIN_USERNAME:
            try:
                cur.execute("UPDATE users SET role = 'admin' WHERE username = ?", (ADMIN_USERNAME,))
                conn.commit()
            except Exception:
                pass

def init_db():
    conn, db_type = get_db()
    cur = conn.cursor()
    try:
        cur.execute("SELECT 1 FROM users LIMIT 1")
        cur.execute("SELECT 1 FROM channels LIMIT 1")
        cur.execute("SELECT 1 FROM messages LIMIT 1")
        cur.execute("SELECT 1 FROM sessions LIMIT 1")
        conn.commit()
        _ensure_extra_schema(cur, conn, db_type)
        conn.close()
        return
    except Exception:
        conn.rollback()

    if db_type == 'postgres':
        cur.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id SERIAL PRIMARY KEY,
                username VARCHAR(255) UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                salt TEXT NOT NULL,
                role VARCHAR(50) DEFAULT 'user',
                avatar TEXT DEFAULT '',
                language VARCHAR(10) DEFAULT 'ru',
                region VARCHAR(20) DEFAULT 'auto',
                last_seen BIGINT DEFAULT 0
            );
        """)
        conn.commit()
        for col_sql in [
            "ALTER TABLE users ADD COLUMN language VARCHAR(10) DEFAULT 'ru';",
            "ALTER TABLE users ADD COLUMN region VARCHAR(20) DEFAULT 'auto';"
        ]:
            try:
                cur.execute(col_sql)
                conn.commit()
            except Exception:
                conn.rollback()

        cur.execute("""
            CREATE TABLE IF NOT EXISTS sessions (
                token VARCHAR(128) PRIMARY KEY,
                username VARCHAR(255) NOT NULL,
                created_at BIGINT DEFAULT 0
            );
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS channels (
                id SERIAL PRIMARY KEY,
                name VARCHAR(255) UNIQUE NOT NULL,
                creator VARCHAR(255) NOT NULL,
                mods TEXT DEFAULT '',
                banned TEXT DEFAULT '',
                pinned_msg TEXT DEFAULT '',
                description TEXT DEFAULT '',
                avatar TEXT DEFAULT '',
                members TEXT DEFAULT '[]'
            );
        """)
        conn.commit()
        for col_sql in [
            "ALTER TABLE channels ADD COLUMN description TEXT DEFAULT '';",
            "ALTER TABLE channels ADD COLUMN avatar TEXT DEFAULT '';",
            "ALTER TABLE channels ADD COLUMN members TEXT DEFAULT '[]';"
        ]:
            try:
                cur.execute(col_sql)
                conn.commit()
            except Exception:
                conn.rollback()
        cur.execute("INSERT INTO channels (name, creator, members) VALUES ('#general', 'system', '[]') ON CONFLICT (name) DO NOTHING;")

        cur.execute("""
            CREATE TABLE IF NOT EXISTS messages (
                id SERIAL PRIMARY KEY,
                sender VARCHAR(255) NOT NULL,
                target VARCHAR(255) NOT NULL,
                message TEXT NOT NULL,
                msg_type VARCHAR(50) DEFAULT 'text',
                reply_to INT DEFAULT NULL,
                reply_text TEXT DEFAULT '',
                reactions TEXT DEFAULT '{}',
                ttl INT DEFAULT 0,
                is_read INT DEFAULT 0,
                is_edited INT DEFAULT 0,
                timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_messages_target ON messages (target, id DESC);")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_messages_dm ON messages (sender, target, id DESC);")

        cur.execute("""
            CREATE TABLE IF NOT EXISTS push_subscriptions (
                id SERIAL PRIMARY KEY,
                username VARCHAR(255) NOT NULL,
                subscription TEXT UNIQUE NOT NULL
            );
        """)
        _ensure_extra_schema(cur, conn, db_type)
    else:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                salt TEXT NOT NULL,
                role TEXT DEFAULT 'user',
                avatar TEXT DEFAULT '',
                language TEXT DEFAULT 'ru',
                region TEXT DEFAULT 'auto',
                last_seen INTEGER DEFAULT 0
            )
        """)
        for col_sql in [
            "ALTER TABLE users ADD COLUMN language TEXT DEFAULT 'ru'",
            "ALTER TABLE users ADD COLUMN region TEXT DEFAULT 'auto'"
        ]:
            try:
                cur.execute(col_sql)
            except Exception:
                pass

        cur.execute("""
            CREATE TABLE IF NOT EXISTS sessions (
                token TEXT PRIMARY KEY,
                username TEXT NOT NULL,
                created_at INTEGER DEFAULT 0
            )
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS channels (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT UNIQUE NOT NULL,
                creator TEXT NOT NULL,
                mods TEXT DEFAULT '',
                banned TEXT DEFAULT '',
                pinned_msg TEXT DEFAULT '',
                description TEXT DEFAULT '',
                avatar TEXT DEFAULT '',
                members TEXT DEFAULT '[]'
            )
        """)
        for col_sql in [
            "ALTER TABLE channels ADD COLUMN description TEXT DEFAULT ''",
            "ALTER TABLE channels ADD COLUMN avatar TEXT DEFAULT ''",
            "ALTER TABLE channels ADD COLUMN members TEXT DEFAULT '[]'"
        ]:
            try:
                cur.execute(col_sql)
            except Exception:
                pass
        cur.execute("INSERT OR IGNORE INTO channels (name, creator, members) VALUES ('#general', 'system', '[]')")

        cur.execute("""
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sender TEXT NOT NULL,
                target TEXT NOT NULL,
                message TEXT NOT NULL,
                msg_type TEXT DEFAULT 'text',
                reply_to INTEGER DEFAULT NULL,
                reply_text TEXT DEFAULT '',
                reactions TEXT DEFAULT '{}',
                ttl INTEGER DEFAULT 0,
                is_read INTEGER DEFAULT 0,
                is_edited INTEGER DEFAULT 0,
                timestamp DATETIME DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_messages_target ON messages (target, id DESC);")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_messages_dm ON messages (sender, target, id DESC);")

        cur.execute("""
            CREATE TABLE IF NOT EXISTS push_subscriptions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL,
                subscription TEXT UNIQUE NOT NULL
            )
        """)
        _ensure_extra_schema(cur, conn, db_type)

    conn.commit()
    conn.close()

init_db()
_start_keepalive_once()

def _is_admin_user(username, role=None):
    if not username:
        return False
    if ADMIN_USERNAME and username == ADMIN_USERNAME:
        return True
    if role == 'admin':
        return True
    conn, db_type = get_db()
    cur = conn.cursor()
    try:
        if db_type == 'postgres':
            cur.execute("SELECT role FROM users WHERE username = %s", (username,))
        else:
            cur.execute("SELECT role FROM users WHERE username = ?", (username,))
        r = cur.fetchone()
        return bool(r and r[0] == 'admin')
    finally:
        conn.close()

def hash_password(password, salt=None):
    if salt is None:
        salt = os.urandom(16).hex()
    key = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), salt.encode('utf-8'), 100000)
    return key.hex(), salt

def create_session_token(username):
    token = secrets.token_hex(32)
    conn, db_type = get_db()
    cur = conn.cursor()
    now = int(time.time())
    if db_type == 'postgres':
        cur.execute("INSERT INTO sessions (token, username, created_at) VALUES (%s, %s, %s)", (token, username, now))
    else:
        cur.execute("INSERT INTO sessions (token, username, created_at) VALUES (?, ?, ?)", (token, username, now))
    conn.commit()
    conn.close()
    return token

# --- СЕССИОННЫЙ УЧЕТ СОКЕТОВ, АВТОРИЗАЦИЯ И АНТИСПАМ ---

sid_to_user = {}
_sid_lock = threading.Lock()

RATE_LIMIT_MAX_EVENTS = 12
RATE_LIMIT_WINDOW_SEC = 5.0
_rate_limit_buckets = {}
_rate_limit_lock = threading.Lock()

def _bind_sid(username):
    sid = getattr(request, 'sid', None)
    if username and sid:
        with _sid_lock:
            sid_to_user[sid] = username

def _unbind_sid():
    sid = getattr(request, 'sid', None)
    if sid:
        with _sid_lock:
            sid_to_user.pop(sid, None)

def _authed_user(fallback=None):
    sid = getattr(request, 'sid', None)
    if not sid:
        return None
    with _sid_lock:
        return sid_to_user.get(sid)

def _require_authed_user():
    user = _authed_user()
    if not user:
        emit('auth_required', {'reason': 'unauthenticated'})
        return None
    return user

def _check_rate_limit(key, max_msgs=RATE_LIMIT_MAX_EVENTS, window_sec=RATE_LIMIT_WINDOW_SEC):
    now = time.monotonic()
    with _rate_limit_lock:
        bucket = _rate_limit_buckets.setdefault(key, deque())
        while bucket and (now - bucket[0]) > window_sec:
            bucket.popleft()
        if len(bucket) >= max_msgs:
            return False
        bucket.append(now)
        return True

def _get_message_chat_rooms(msg_id):
    """Возвращает список комнат (или пользователей) для адресной рассылки обновления сообщения."""
    if not msg_id:
        return []
    conn, db_type = get_db()
    cur = conn.cursor()
    try:
        if db_type == 'postgres':
            cur.execute("SELECT sender, target FROM messages WHERE id = %s", (msg_id,))
        else:
            cur.execute("SELECT sender, target FROM messages WHERE id = ?", (msg_id,))
        row = cur.fetchone()
    finally:
        conn.close()
    if not row:
        return []
    sender, target = row[0], row[1]
    if target and str(target).startswith('#'):
        return [target]
    rooms = []
    for u in (sender, target):
        if u and u not in rooms:
            rooms.append(u)
    return rooms

# --- ЛОГИКА ИГРЫ "МАФИЯ" ---

class MafiaRoom:
    def __init__(self, room_id, name):
        self.room_id = room_id
        self.name = name
        self.state = 'lobby'
        self.players = {}
        self.max_slots = 6
        self.night_actions = {'mafia': {}, 'doc': None, 'cop': None}
        self.day_votes = {}
        self.logs = []
        self.timer_end = 0

    def add_player(self, username):
        if self.state == 'lobby' and username not in self.players and len(self.players) < self.max_slots:
            taken_slots = [p['slot'] for p in self.players.values()]
            free_slot = 0
            for s in range(self.max_slots):
                if s not in taken_slots:
                    free_slot = s
                    break
            self.players[username] = {'role': None, 'alive': True, 'mic': True, 'slot': free_slot}
            return True
        return False

    def remove_player(self, username):
        if username in self.players:
            del self.players[username]
            if len(self.players) == 0:
                self.state = 'lobby'
                self.logs = []
                self.timer_end = 0
            return True
        return False

    def start_game(self):
        plist = list(self.players.keys())
        if len(plist) < 3:
            return False, "Нужно минимум 3 игрока!"
        random.shuffle(plist)
        mafia_count = max(1, len(plist) // 3)
        roles = ['mafia'] * mafia_count
        if len(plist) >= 4:
            roles.append('doc')
        if len(plist) >= 5:
            roles.append('cop')
        while len(roles) < len(plist):
            roles.append('citizen')
        random.shuffle(roles)

        for i, u in enumerate(plist):
            self.players[u]['role'] = roles[i]
            self.players[u]['alive'] = True
            self.players[u]['mic'] = False

        self.state = 'night'
        self.timer_end = int(time.time()) + 60
        self.night_actions = {'mafia': {}, 'doc': None, 'cop': None}
        self.day_votes = {}
        self.logs = ["Игра началась! Наступила ночь (60 сек)."]
        return True, "Игра запущена!"

    def check_win(self):
        alive_mafia = sum(1 for p in self.players.values() if p['alive'] and p['role'] == 'mafia')
        alive_others = sum(1 for p in self.players.values() if p['alive'] and p['role'] != 'mafia')
        if alive_mafia == 0:
            self.state = 'ended'
            self.timer_end = 0
            return "Мирные жители победили!"
        if alive_mafia >= alive_others:
            self.state = 'ended'
            self.timer_end = 0
            return "Мафия победила!"
        return None

    def process_night(self):
        mafia_targets = list(self.night_actions['mafia'].values())
        killed = max(set(mafia_targets), key=mafia_targets.count) if mafia_targets else None
        saved = self.night_actions['doc']
        msg = "Утро. "
        if killed and killed != saved:
            self.players[killed]['alive'] = False
            self.players[killed]['mic'] = False
            msg += f"Ночью был убит игрок **{killed}**."
        else:
            msg += "Ночью никто не погиб!"
        self.logs.append(msg)
        win = self.check_win()
        if win:
            self.logs.append(f"🎉 **{win}**")
        else:
            self.state = 'day'
            self.timer_end = int(time.time()) + 60
            for u, p in self.players.items():
                if p['alive']:
                    p['mic'] = True
        self.night_actions = {'mafia': {}, 'doc': None, 'cop': None}
        return msg

    def process_day(self):
        if not self.day_votes:
            self.logs.append("Днем никто не был исключен.")
        else:
            targets = list(self.day_votes.values())
            exiled = max(set(targets), key=targets.count)
            self.players[exiled]['alive'] = False
            self.players[exiled]['mic'] = False
            self.logs.append(f"Город выгнал игрока **{exiled}** ({self.players[exiled]['role']}).")
        win = self.check_win()
        if win:
            self.logs.append(f"🎉 **{win}**")
        else:
            self.state = 'night'
            self.timer_end = int(time.time()) + 60
            self.logs.append("Наступает ночь... Город засыпает (60 сек).")
            for u, p in self.players.items():
                p['mic'] = False
        self.day_votes = {}

mafia_rooms = {f"room_{i}": MafiaRoom(f"room_{i}", f"Комната №{i}") for i in range(1, 6)}
call_rooms = {}
online_users = {}
user_active_chats = {}

# --- WEB PUSH ---

def _delete_stale_push_subscription(sub_raw):
    try:
        conn, db_type = get_db()
        cur = conn.cursor()
        if db_type == 'postgres':
            cur.execute("DELETE FROM push_subscriptions WHERE subscription = %s", (sub_raw,))
        else:
            cur.execute("DELETE FROM push_subscriptions WHERE subscription = ?", (sub_raw,))
        conn.commit()
        conn.close()
    except Exception:
        pass

def send_web_push(username, title, body):
    if not VAPID_PUBLIC_KEY or not VAPID_PRIVATE_KEY:
        return
    conn, db_type = get_db()
    cur = conn.cursor()
    if db_type == 'postgres':
        cur.execute("SELECT subscription FROM push_subscriptions WHERE username = %s", (username,))
    else:
        cur.execute("SELECT subscription FROM push_subscriptions WHERE username = ?", (username,))
    rows = cur.fetchall()
    conn.close()

    payload = json.dumps({'title': title, 'body': body})
    for row in rows:
        sub_raw = row[0]
        try:
            sub_info = json.loads(sub_raw)
            webpush(
                subscription_info=sub_info,
                data=payload,
                vapid_private_key=VAPID_PRIVATE_KEY,
                vapid_claims={"sub": VAPID_CLAIM_EMAIL},
                ttl=86400,
                headers={"Urgency": "high"}
            )
        except WebPushException as e:
            status_code = getattr(getattr(e, 'response', None), 'status_code', None)
            if status_code in (404, 410):
                _delete_stale_push_subscription(sub_raw)
            print("Push Error:", e)
        except Exception as e:
            print("Push Error:", e)

def _send_push_async(username, title, body):
    """Отправляет Web Push в фоновом потоке, чтобы не задерживать доставку сообщения."""
    def _worker():
        try:
            send_web_push(username, title, body)
        except Exception as e:
            print("Async Push Error:", e)

    threading.Thread(target=_worker, daemon=True).start()

# --- ОБЛАЧНАЯ ЗАГРУЗКА МЕДИА (CLOUDINARY ЕСЛИ ЗАДАН) ---

def upload_to_cloudinary(data_uri, resource_type="auto"):
    if not CLOUDINARY_URL or not CLOUDINARY_URL.startswith("cloudinary://"):
        return None
    try:
        parsed = urllib.parse.urlparse(CLOUDINARY_URL)
        api_key = parsed.username
        api_secret = parsed.password
        cloud_name = parsed.hostname
        timestamp = int(time.time())
        to_sign = f"timestamp={timestamp}{api_secret}"
        signature = hashlib.sha1(to_sign.encode('utf-8')).hexdigest()

        url = f"https://api.cloudinary.com/v1_1/{cloud_name}/{resource_type}/upload"
        payload = urllib.parse.urlencode({
            'file': data_uri,
            'api_key': api_key,
            'timestamp': timestamp,
            'signature': signature
        }).encode('utf-8')
        req = urllib.request.Request(url, data=payload, method='POST')
        with urllib.request.urlopen(req, timeout=20) as resp:
            res = json.loads(resp.read().decode('utf-8'))
            return res.get('secure_url')
    except Exception as e:
        print("Cloudinary upload error:", e)
        return None

@app.route('/upload_media', methods=['POST'])
def upload_media_route():
    data = request.get_json(silent=True) or {}
    data_uri = data.get('data_uri', '')
    res_type = data.get('resource_type', 'auto')
    if not data_uri:
        return jsonify({'status': 'error'}), 400
    cloud_url = upload_to_cloudinary(data_uri, res_type)
    if cloud_url:
        return jsonify({'status': 'ok', 'url': cloud_url})
    return jsonify({'status': 'fallback'})

@app.route('/upload_avatar', methods=['POST'])
def upload_avatar_route():
    data = request.get_json(silent=True) or {}
    user = (data.get('user') or '').strip()
    avatar = data.get('avatar') or ''
    if not user or not avatar:
        return jsonify({'status': 'error', 'message': 'Пустые данные'}), 400
    try:
        cloud_url = upload_to_cloudinary(avatar, "image") if CLOUDINARY_URL else None
        final_avatar = cloud_url if cloud_url else avatar
        conn, db_type = get_db()
        cur = conn.cursor()
        if db_type == 'postgres':
            cur.execute("UPDATE users SET avatar = %s WHERE username = %s", (final_avatar, user))
        else:
            cur.execute("UPDATE users SET avatar = ? WHERE username = ?", (final_avatar, user))
        conn.commit()
        conn.close()
        _invalidate_caches()
        socketio.emit('avatar_updated', {'user': user, 'avatar': final_avatar})
        return jsonify({'status': 'ok', 'avatar': final_avatar})
    except Exception as e:
        print("Upload avatar HTTP error:", e)
        return jsonify({'status': 'error', 'message': str(e)}), 500

# --- HTTP МАРШРУТЫ ---

@app.route('/')
def index():
    return render_template('index.html', vapid_public_key=VAPID_PUBLIC_KEY)

@app.route('/manifest.json')
def serve_manifest():
    return {
        "name": "Спецзвязочок Ultra",
        "short_name": "Спецзвязок",
        "description": "Защищенный мессенджер с поддержкой групповых звонков и игр",
        "start_url": "/",
        "display": "standalone",
        "background_color": "#121212",
        "theme_color": "#1F6AA5",
        "icons": [
            {
                "src": "https://cdn-icons-png.flaticon.com/512/732/732200.png",
                "sizes": "512x512",
                "type": "image/png",
                "purpose": "any maskable"
            }
        ]
    }, 200, {'Content-Type': 'application/json'}

@app.route('/sw.js')
def serve_sw():
    sw_code = """
    self.addEventListener('install', (e) => { self.skipWaiting(); });
    self.addEventListener('activate', (e) => { e.waitUntil(self.clients.claim()); });
    self.addEventListener('fetch', (e) => {});

    self.addEventListener('push', function(event) {
        let data = {};
        if (event.data) {
            try { data = event.data.json(); }
            catch(e) { data = { title: 'Новое сообщение', body: event.data.text() }; }
        }
        const title = data.title || 'Спецзвязочок';
        const options = {
            body: data.body || '',
            icon: 'https://cdn-icons-png.flaticon.com/512/732/732200.png',
            vibrate: [200, 100, 200, 100, 200],
            tag: 'speczvyazok-msg',
            renotify: true,
            data: { url: '/' }
        };
        event.waitUntil(self.registration.showNotification(title, options));
    });

    self.addEventListener('notificationclick', function(event) {
        event.notification.close();
        event.waitUntil(
            clients.matchAll({ type: 'window', includeUncontrolled: true }).then(clientList => {
                for (let client of clientList) {
                    if ('focus' in client) return client.focus();
                }
                if (clients.openWindow) return clients.openWindow('/');
            })
        );
    });
    """
    return sw_code, 200, {'Content-Type': 'application/javascript'}

# --- СОБЫТИЯ SOCKET.IO ---

@socketio.on('connect')
def on_connect():
    _start_keepalive_once()

@socketio.on('disconnect')
def on_disconnect():
    _unbind_sid()
    sid = request.sid
    for uname, s_id in list(online_users.items()):
        if s_id == sid:
            del online_users[uname]
            if uname in user_active_chats:
                del user_active_chats[uname]
            conn, db_type = get_db()
            cur = conn.cursor()
            now = int(time.time())
            if db_type == 'postgres':
                cur.execute("UPDATE users SET last_seen = %s WHERE username = %s", (now, uname))
            else:
                cur.execute("UPDATE users SET last_seen = ? WHERE username = ?", (now, uname))
            conn.commit()
            conn.close()
            on_get_users(broadcast_all=True)
            break

    for room_id, users in list(call_rooms.items()):
        if sid in users:
            users.remove(sid)
            emit('user_left_call', {'sid': sid}, room=room_id, include_self=False)
            if not users:
                del call_rooms[room_id]

@socketio.on('update_current_chat')
def on_update_current_chat(data):
    user = _require_authed_user()
    if not user:
        return
    active_chat = (data or {}).get('active_chat')
    if active_chat:
        user_active_chats[user] = active_chat

@socketio.on('save_push_subscription')
def on_save_push_subscription(data):
    username = _require_authed_user()
    if not username:
        return
    sub = (data or {}).get('subscription')
    if not sub:
        return
    sub_json = json.dumps(sub)
    conn, db_type = get_db()
    cur = conn.cursor()
    try:
        if db_type == 'postgres':
            cur.execute("""
                INSERT INTO push_subscriptions (username, subscription)
                VALUES (%s, %s) ON CONFLICT (subscription) DO NOTHING
            """, (username, sub_json))
        else:
            cur.execute("""
                INSERT OR IGNORE INTO push_subscriptions (username, subscription)
                VALUES (?, ?)
            """, (username, sub_json))
        conn.commit()
    except Exception as e:
        print("Save push sub error:", e)
    finally:
        conn.close()

def _build_users_list(cur):
    cur.execute("SELECT username, role, last_seen, avatar, region, language FROM users")
    return [
        {
            'username': r[0],
            'role': r[1],
            'online': (r[0] in online_users),
            'last_seen': r[2],
            'avatar': r[3] or '',
            'region': r[4] or 'auto',
            'language': r[5] or 'ru'
        }
        for r in cur.fetchall()
    ]

def _format_msg_row(r):
    msg_id, sender, target, msg_val, msg_type = r[0], r[1], r[2], r[3], r[4]
    if msg_type in ('file', 'voice', 'video_note') and msg_val and len(msg_val) > 60000:
        try:
            parsed = json.loads(msg_val)
            if isinstance(parsed, dict) and parsed.get('data') and not parsed.get('url'):
                stub = {'lazy': True, 'id': msg_id}
                if parsed.get('name'):
                    stub['name'] = parsed['name']
                if parsed.get('mime'):
                    stub['mime'] = parsed['mime']
                msg_val = json.dumps(stub, ensure_ascii=False)
        except Exception:
            pass
    return {
        'id': msg_id, 'sender': sender, 'target': target, 'msg': msg_val,
        'msg_type': msg_type, 'reply_to': r[5], 'reply_text': r[6],
        'reactions': r[7], 'ttl': r[8], 'is_read': r[9], 'is_edited': r[10]
    }

def _fetch_history_payload(cur, db_type, user, target, before_id=None, after_id=None, mode=None, limit=25):
    pinned_msg = ""
    now = int(time.time())
    if target.startswith('#'):
        if not before_id and not after_id:
            if db_type == 'postgres':
                cur.execute("SELECT pinned_msg FROM channels WHERE name = %s", (target,))
            else:
                cur.execute("SELECT pinned_msg FROM channels WHERE name = ?", (target,))
            p_row = cur.fetchone()
            if p_row:
                pinned_msg = p_row[0] or ""

        if after_id:
            if db_type == 'postgres':
                cur.execute("""
                    SELECT id, sender, target, message, msg_type, reply_to, reply_text, reactions, ttl, is_read, is_edited
                    FROM messages WHERE target = %s AND id > %s AND (expires_at = 0 OR expires_at IS NULL OR expires_at > %s)
                    ORDER BY id ASC LIMIT %s
                """, (target, after_id, now, limit))
            else:
                cur.execute("""
                    SELECT id, sender, target, message, msg_type, reply_to, reply_text, reactions, ttl, is_read, is_edited
                    FROM messages WHERE target = ? AND id > ? AND (expires_at = 0 OR expires_at IS NULL OR expires_at > ?)
                    ORDER BY id ASC LIMIT ?
                """, (target, after_id, now, limit))
            rows = cur.fetchall()
            return {
                'target': target,
                'mode': mode or 'since',
                'messages': [_format_msg_row(r) for r in rows],
                'pinned_msg': pinned_msg,
                'has_more': False,
                'prepend': False
            }

        if before_id:
            if db_type == 'postgres':
                cur.execute("""
                    SELECT id, sender, target, message, msg_type, reply_to, reply_text, reactions, ttl, is_read, is_edited
                    FROM messages WHERE target = %s AND id < %s AND (expires_at = 0 OR expires_at IS NULL OR expires_at > %s)
                    ORDER BY id DESC LIMIT %s
                """, (target, before_id, now, limit + 1))
            else:
                cur.execute("""
                    SELECT id, sender, target, message, msg_type, reply_to, reply_text, reactions, ttl, is_read, is_edited
                    FROM messages WHERE target = ? AND id < ? AND (expires_at = 0 OR expires_at IS NULL OR expires_at > ?)
                    ORDER BY id DESC LIMIT ?
                """, (target, before_id, now, limit + 1))
        else:
            if db_type == 'postgres':
                cur.execute("""
                    SELECT id, sender, target, message, msg_type, reply_to, reply_text, reactions, ttl, is_read, is_edited
                    FROM messages WHERE target = %s AND (expires_at = 0 OR expires_at IS NULL OR expires_at > %s)
                    ORDER BY id DESC LIMIT %s
                """, (target, now, limit + 1))
            else:
                cur.execute("""
                    SELECT id, sender, target, message, msg_type, reply_to, reply_text, reactions, ttl, is_read, is_edited
                    FROM messages WHERE target = ? AND (expires_at = 0 OR expires_at IS NULL OR expires_at > ?)
                    ORDER BY id DESC LIMIT ?
                """, (target, now, limit + 1))
    else:
        if after_id:
            if db_type == 'postgres':
                cur.execute("""
                    SELECT id, sender, target, message, msg_type, reply_to, reply_text, reactions, ttl, is_read, is_edited
                    FROM messages
                    WHERE ((sender = %s AND target = %s) OR (sender = %s AND target = %s))
                      AND id > %s AND (expires_at = 0 OR expires_at IS NULL OR expires_at > %s)
                    ORDER BY id ASC LIMIT %s
                """, (user, target, target, user, after_id, now, limit))
            else:
                cur.execute("""
                    SELECT id, sender, target, message, msg_type, reply_to, reply_text, reactions, ttl, is_read, is_edited
                    FROM messages
                    WHERE ((sender = ? AND target = ?) OR (sender = ? AND target = ?))
                      AND id > ? AND (expires_at = 0 OR expires_at IS NULL OR expires_at > ?)
                    ORDER BY id ASC LIMIT ?
                """, (user, target, target, user, after_id, now, limit))
            rows = cur.fetchall()
            return {
                'target': target,
                'mode': mode or 'since',
                'messages': [_format_msg_row(r) for r in rows],
                'pinned_msg': pinned_msg,
                'has_more': False,
                'prepend': False
            }

        if before_id:
            if db_type == 'postgres':
                cur.execute("""
                    SELECT id, sender, target, message, msg_type, reply_to, reply_text, reactions, ttl, is_read, is_edited
                    FROM messages
                    WHERE ((sender = %s AND target = %s) OR (sender = %s AND target = %s))
                      AND id < %s AND (expires_at = 0 OR expires_at IS NULL OR expires_at > %s)
                    ORDER BY id DESC LIMIT %s
                """, (user, target, target, user, before_id, now, limit + 1))
            else:
                cur.execute("""
                    SELECT id, sender, target, message, msg_type, reply_to, reply_text, reactions, ttl, is_read, is_edited
                    FROM messages
                    WHERE ((sender = ? AND target = ?) OR (sender = ? AND target = ?))
                      AND id < ? AND (expires_at = 0 OR expires_at IS NULL OR expires_at > ?)
                    ORDER BY id DESC LIMIT ?
                """, (user, target, target, user, before_id, now, limit + 1))
        else:
            if db_type == 'postgres':
                cur.execute("""
                    SELECT id, sender, target, message, msg_type, reply_to, reply_text, reactions, ttl, is_read, is_edited
                    FROM messages
                    WHERE ((sender = %s AND target = %s) OR (sender = %s AND target = %s))
                      AND (expires_at = 0 OR expires_at IS NULL OR expires_at > %s)
                    ORDER BY id DESC LIMIT %s
                """, (user, target, target, user, now, limit + 1))
            else:
                cur.execute("""
                    SELECT id, sender, target, message, msg_type, reply_to, reply_text, reactions, ttl, is_read, is_edited
                    FROM messages
                    WHERE ((sender = ? AND target = ?) OR (sender = ? AND target = ?))
                      AND (expires_at = 0 OR expires_at IS NULL OR expires_at > ?)
                    ORDER BY id DESC LIMIT ?
                """, (user, target, target, user, now, limit + 1))

    fetched = cur.fetchall()
    has_more = len(fetched) > limit
    rows = list(reversed(fetched[:limit]))
    return {
        'target': target,
        'mode': mode or ('prepend' if before_id else 'latest'),
        'messages': [_format_msg_row(r) for r in rows],
        'pinned_msg': pinned_msg,
        'has_more': has_more,
        'prepend': bool(before_id)
    }

def _complete_login(username, role, avatar, lang, region, token=None):
    online_users[username] = request.sid
    _bind_sid(username)
    user_active_chats[username] = '#general'
    join_room(username)
    join_room('#general')

    conn, db_type = get_db()
    cur = conn.cursor()
    channels = []
    users = []
    init_history = {'messages': [], 'pinned_msg': ''}
    try:
        cur.execute("SELECT name, creator, description, avatar, members, mods, pinned_msg FROM channels ORDER BY id ASC")
        for r in cur.fetchall():
            members = _parse_json_list(r[4])
            if r[1] and r[1] != 'system' and r[1] not in members:
                members.insert(0, r[1])
            ch_obj = {
                'name': r[0],
                'creator': r[1] or 'system',
                'description': r[2] or '',
                'avatar': r[3] or '',
                'members': members,
                'mods': _parse_json_list(r[5]),
                'pinned_msg': r[6] or ''
            }
            channels.append(ch_obj)
            if ch_obj['name'] == '#general' or username in members or ch_obj['creator'] == username:
                join_room(ch_obj['name'])

        users = _build_users_list(cur)
        init_history = _fetch_history_payload(cur, db_type, username, '#general')
    except Exception as e:
        print("Complete login fetch error:", e)
    finally:
        conn.close()

    payload = {
        'status': 'ok',
        'username': username,
        'role': role,
        'avatar': avatar or '',
        'language': lang or 'ru',
        'region': region or 'auto',
        'channels': channels,
        'users': users,
        'init_history': init_history
    }
    if token:
        payload['token'] = token
    emit('auth_response', payload)
    emit('users_list', {'users': users}, broadcast=True, include_self=False)

@socketio.on('login')
def on_login(data):
    username = (data or {}).get('username', '').strip()
    password = (data or {}).get('password', '').strip()
    conn, db_type = get_db()
    cur = conn.cursor()

    if db_type == 'postgres':
        cur.execute("SELECT password_hash, salt, role, avatar, language, region FROM users WHERE username = %s", (username,))
    else:
        cur.execute("SELECT password_hash, salt, role, avatar, language, region FROM users WHERE username = ?", (username,))

    row = cur.fetchone()
    conn.close()

    if row:
        pwd_hash, salt, role, avatar, lang, region = row[0], row[1], row[2], row[3], row[4], row[5]
        check_hash, _ = hash_password(password, salt)
        if check_hash == pwd_hash:
            token = create_session_token(username)
            _complete_login(username, role, avatar, lang, region, token=token)
        else:
            emit('auth_response', {'status': 'error', 'message': 'Неверный пароль'})
    else:
        emit('auth_response', {'status': 'error', 'message': 'Пользователь не найден'})

@socketio.on('login_token')
def on_login_token(data):
    token = ((data or {}).get('token') or '').strip()
    if not token:
        emit('auth_required', {'reason': 'missing_token'})
        return
    conn, db_type = get_db()
    cur = conn.cursor()
    cutoff = int(time.time()) - (30 * 86400)
    if db_type == 'postgres':
        cur.execute("""
            SELECT u.username, u.role, u.avatar, u.language, u.region
            FROM sessions s JOIN users u ON s.username = u.username
            WHERE s.token = %s AND (s.created_at = 0 OR s.created_at >= %s)
        """, (token, cutoff))
    else:
        cur.execute("""
            SELECT u.username, u.role, u.avatar, u.language, u.region
            FROM sessions s JOIN users u ON s.username = u.username
            WHERE s.token = ? AND (s.created_at = 0 OR s.created_at >= ?)
        """, (token, cutoff))
    row = cur.fetchone()
    conn.close()

    if row:
        _complete_login(row[0], row[1], row[2], row[3], row[4], token=token)
    else:
        emit('session_expired')

@socketio.on('logout_all_sessions')
def on_logout_all_sessions(data=None):
    user = _require_authed_user()
    if not user:
        return
    conn, db_type = get_db()
    cur = conn.cursor()
    if db_type == 'postgres':
        cur.execute("DELETE FROM sessions WHERE username = %s", (user,))
    else:
        cur.execute("DELETE FROM sessions WHERE username = ?", (user,))
    conn.commit()
    conn.close()
    emit('session_expired', room=user)

@socketio.on('logout_token')
def on_logout_token(data):
    _unbind_sid()
    token = ((data or {}).get('token') or '').strip()
    if not token:
        return
    conn, db_type = get_db()
    cur = conn.cursor()
    if db_type == 'postgres':
        cur.execute("DELETE FROM sessions WHERE token = %s", (token,))
    else:
        cur.execute("DELETE FROM sessions WHERE token = ?", (token,))
    conn.commit()
    conn.close()

@socketio.on('register')
def on_register(data):
    username = ((data or {}).get('username') or '').strip()
    password = ((data or {}).get('password') or '').strip()
    if not username or not password:
        return
    pwd_hash, salt = hash_password(password)
    conn, db_type = get_db()
    cur = conn.cursor()
    try:
        cur.execute("SELECT COUNT(*) FROM users")
        user_count = cur.fetchone()[0]
        role = 'admin' if (user_count == 0 or (ADMIN_USERNAME and username == ADMIN_USERNAME)) else 'user'
        if db_type == 'postgres':
            cur.execute("INSERT INTO users (username, password_hash, salt, role, language, region) VALUES (%s, %s, %s, %s, 'ru', 'auto')", (username, pwd_hash, salt, role))
        else:
            cur.execute("INSERT INTO users (username, password_hash, salt, role, language, region) VALUES (?, ?, ?, ?, 'ru', 'auto')", (username, pwd_hash, salt, role))
        conn.commit()
        emit('auth_response', {'status': 'error', 'message': 'Успешно! Теперь войдите.'})
    except Exception:
        emit('auth_response', {'status': 'error', 'message': 'Логин занят'})
    finally:
        conn.close()

@socketio.on('change_language')
def on_change_language(data):
    user = _require_authed_user()
    if not user:
        return
    lang = (data or {}).get('language', 'ru')
    if lang not in ('ru', 'en'):
        lang = 'ru'
    conn, db_type = get_db()
    cur = conn.cursor()
    if db_type == 'postgres':
        cur.execute("UPDATE users SET language = %s WHERE username = %s", (lang, user))
    else:
        cur.execute("UPDATE users SET language = ? WHERE username = ?", (lang, user))
    conn.commit()
    conn.close()
    _invalidate_caches()
    emit('language_changed', {'language': lang})
    on_get_users(broadcast_all=True)

@socketio.on('change_region')
def on_change_region(data):
    user = _require_authed_user()
    if not user:
        return
    region = (data or {}).get('region', 'auto')
    allowed_regions = {'auto', 'ua', 'eu', 'pl', 'de', 'us', 'asia'}
    if region not in allowed_regions:
        region = 'auto'
    conn, db_type = get_db()
    cur = conn.cursor()
    if db_type == 'postgres':
        cur.execute("UPDATE users SET region = %s WHERE username = %s", (region, user))
    else:
        cur.execute("UPDATE users SET region = ? WHERE username = ?", (region, user))
    conn.commit()
    conn.close()
    _invalidate_caches()
    on_get_users(broadcast_all=True)

# --- WEBRTC ЗВОНКИ ---

@socketio.on('join_call')
def handle_join_call(data):
    user = _require_authed_user()
    if not user:
        return
    room_id = (data or {}).get('roomId', 'default-room')
    sid = request.sid
    join_room(room_id)
    if room_id not in call_rooms:
        call_rooms[room_id] = []
    existing_users = call_rooms[room_id].copy()
    if sid not in call_rooms[room_id]:
        call_rooms[room_id].append(sid)
    emit('current_room_users', {'users': existing_users})
    emit('user_joined_call', {'sid': sid, 'user': user}, room=room_id, include_self=False)

@socketio.on('signal_to_peer')
def handle_signal_to_peer(data):
    user = _require_authed_user()
    if not user:
        return
    target_sid = (data or {}).get('targetSid')
    if target_sid:
        emit('signal_from_peer', {
            'senderSid': request.sid,
            'signal': (data or {}).get('signal')
        }, room=target_sid)

@socketio.on('leave_call')
def handle_leave_call(data):
    user = _require_authed_user()
    if not user:
        return
    room_id = (data or {}).get('roomId', 'default-room')
    sid = request.sid
    leave_room(room_id)
    if room_id in call_rooms and sid in call_rooms[room_id]:
        call_rooms[room_id].remove(sid)
        if not call_rooms[room_id]:
            del call_rooms[room_id]
    emit('user_left_call', {'sid': sid}, room=room_id, include_self=False)

@socketio.on('call_start')
def on_call_start(data):
    caller = _require_authed_user()
    if not caller:
        return
    payload = data or {}
    target = payload.get('target')
    if not target:
        return
    is_video = bool(payload.get('isVideo', False))
    room_id = payload.get('roomId', f"call_{min(caller, target)}_{max(caller, target)}")

    push_title = f"📹 Входящий видеозвонок от {caller}" if is_video else f"📞 Входящий звонок от {caller}"
    _send_push_async(target, push_title, "Нажмите, чтобы ответить на звонок")

    call_payload = {
        'caller': caller,
        'target': target,
        'roomId': room_id,
        'offer': payload.get('offer'),
        'isVideo': is_video
    }

    if target not in online_users:
        conn, db_type = get_db()
        cur = conn.cursor()
        msg_text = "📹 Пропущенный видеозвонок" if is_video else "📞 Пропущенный звонок"
        if db_type == 'postgres':
            cur.execute("INSERT INTO messages (sender, target, message, msg_type) VALUES (%s, %s, %s, 'text')", (caller, target, msg_text))
        else:
            cur.execute("INSERT INTO messages (sender, target, message, msg_type) VALUES (?, ?, ?, 'text')", (caller, target, msg_text))
        conn.commit()
        conn.close()
        emit('call_failed', {'target': target, 'reason': 'offline'}, room=request.sid)
    else:
        call_msg = {
            'id': int(time.time() * 1000),
            'sender': caller,
            'target': target,
            'msg': f"{'📹 Входящий видеозвонок' if is_video else '📞 Входящий звонок'}...",
            'msg_type': 'call_card',
            'roomId': room_id,
            'isVideo': is_video,
            'is_read': 0,
            'is_edited': 0
        }
        emit('new_msg', call_msg, room=target)
        emit('new_msg', call_msg, room=caller)
        emit('incoming_call', call_payload, room=target)

@socketio.on('call_signal')
def on_call_signal(data):
    caller = _require_authed_user()
    if not caller:
        return
    payload = dict(data or {})
    payload['sender'] = caller
    target = payload.get('target')
    if target:
        emit('call_signal', payload, room=target)

@socketio.on('call_accept')
def on_call_accept(data):
    accepter = _require_authed_user()
    if not accepter:
        return
    payload = dict(data or {})
    payload['accepted_by'] = accepter
    target = payload.get('target')
    if target:
        emit('call_accepted', payload, room=target)

@socketio.on('call_end')
def on_call_end(data):
    caller = _require_authed_user()
    if not caller:
        return
    payload = dict(data or {})
    target = payload.get('target')
    if target:
        emit('call_ended', payload, room=target)
    emit('call_ended', payload, room=caller)

# --- ГРУППЫ / КАНАЛЫ И ПОЛЬЗОВАТЕЛИ ---

def _parse_json_list(val):
    if not val:
        return []
    try:
        res = json.loads(val)
        return res if isinstance(res, list) else []
    except Exception:
        return [x.strip() for x in str(val).split(',') if x.strip()]

def get_all_channels(force=False):
    now = time.time()
    if not force and _channels_cache['data'] is not None and (now - _channels_cache['ts'] < 15):
        return _channels_cache['data']
    conn, db_type = get_db()
    cur = conn.cursor()
    cur.execute("SELECT name, creator, description, avatar, members, mods, pinned_msg FROM channels ORDER BY id ASC")
    chs = []
    for r in cur.fetchall():
        members = _parse_json_list(r[4])
        if r[1] and r[1] != 'system' and r[1] not in members:
            members.insert(0, r[1])
        chs.append({
            'name': r[0],
            'creator': r[1] or 'system',
            'description': r[2] or '',
            'avatar': r[3] or '',
            'members': members,
            'mods': _parse_json_list(r[5]),
            'pinned_msg': r[6] or ''
        })
    conn.close()
    _channels_cache['data'] = chs
    _channels_cache['ts'] = now
    return chs

@socketio.on('create_channel')
def on_create_channel(data):
    creator = _require_authed_user()
    if not creator:
        return
    payload = data or {}
    ch_name = (payload.get('name') or '').strip()
    if not ch_name:
        return
    if not ch_name.startswith('#'):
        ch_name = '#' + ch_name
    desc = (payload.get('description') or '').strip()
    init_members = [m for m in (payload.get('members') or []) if isinstance(m, str) and m.strip()]
    if creator not in init_members:
        init_members.insert(0, creator)
    members_json = json.dumps(init_members, ensure_ascii=False)

    conn, db_type = get_db()
    cur = conn.cursor()
    try:
        if db_type == 'postgres':
            cur.execute(
                "INSERT INTO channels (name, creator, description, members) VALUES (%s, %s, %s, %s)",
                (ch_name, creator, desc, members_json)
            )
        else:
            cur.execute(
                "INSERT INTO channels (name, creator, description, members) VALUES (?, ?, ?, ?)",
                (ch_name, creator, desc, members_json)
            )
        conn.commit()
        join_room(ch_name)
    except Exception as e:
        print("create_channel error:", e)
    finally:
        conn.close()
    _invalidate_caches()
    emit('channels_list', {'channels': get_all_channels(force=True)}, broadcast=True)

@socketio.on('get_channels')
def on_get_channels():
    emit('channels_list', {'channels': get_all_channels()})

@socketio.on('get_group_info')
def on_get_group_info(data):
    user = _require_authed_user()
    if not user:
        return
    name = (data or {}).get('name', '')
    if not name:
        return
    conn, db_type = get_db()
    cur = conn.cursor()
    if db_type == 'postgres':
        cur.execute("SELECT name, creator, description, avatar, members, mods, pinned_msg FROM channels WHERE name = %s", (name,))
    else:
        cur.execute("SELECT name, creator, description, avatar, members, mods, pinned_msg FROM channels WHERE name = ?", (name,))
    r = cur.fetchone()
    if r:
        members = _parse_json_list(r[4])
        if r[1] and r[1] != 'system' and r[1] not in members:
            members.insert(0, r[1])
        if name == '#general':
            cur.execute("SELECT username FROM users")
            all_u = [u[0] for u in cur.fetchall()]
            for u in all_u:
                if u not in members:
                    members.append(u)
        conn.close()
        emit('group_info_data', {
            'name': r[0],
            'creator': r[1] or 'system',
            'description': r[2] or '',
            'avatar': r[3] or '',
            'members': members,
            'mods': _parse_json_list(r[5]),
            'pinned_msg': r[6] or ''
        })
    else:
        conn.close()

@socketio.on('update_group_settings')
def on_update_group_settings(data):
    user = _require_authed_user()
    if not user:
        return
    payload = data or {}
    old_name = (payload.get('old_name') or '').strip()
    new_name = (payload.get('new_name') or old_name).strip()
    if new_name and not new_name.startswith('#'):
        new_name = '#' + new_name
    if old_name == '#general':
        new_name = '#general'
    desc = (payload.get('description') or '').strip()
    avatar = payload.get('avatar')

    conn, db_type = get_db()
    cur = conn.cursor()
    if db_type == 'postgres':
        cur.execute("SELECT creator, mods, avatar FROM channels WHERE name = %s", (old_name,))
    else:
        cur.execute("SELECT creator, mods, avatar FROM channels WHERE name = ?", (old_name,))
    row = cur.fetchone()
    if not row:
        conn.close()
        return

    creator, mods_raw, old_avatar = row[0], row[1], row[2]
    mods = _parse_json_list(mods_raw)
    if user != creator and user not in mods and not _is_admin_user(user) and creator != 'system':
        conn.close()
        return

    final_avatar = old_avatar
    if avatar is not None:
        if avatar == '':
            final_avatar = ''
        else:
            cloud_url = upload_to_cloudinary(avatar, "image") if CLOUDINARY_URL else None
            final_avatar = cloud_url if cloud_url else avatar

    try:
        if db_type == 'postgres':
            cur.execute(
                "UPDATE channels SET name = %s, description = %s, avatar = %s WHERE name = %s",
                (new_name, desc, final_avatar, old_name)
            )
            if new_name != old_name:
                cur.execute("UPDATE messages SET target = %s WHERE target = %s", (new_name, old_name))
        else:
            cur.execute(
                "UPDATE channels SET name = ?, description = ?, avatar = ? WHERE name = ?",
                (new_name, desc, final_avatar, old_name)
            )
            if new_name != old_name:
                cur.execute("UPDATE messages SET target = ? WHERE target = ?", (new_name, old_name))
        conn.commit()
    except Exception as e:
        print("update_group_settings error:", e)
    finally:
        conn.close()

    emit('group_updated', {'old_name': old_name, 'new_name': new_name}, broadcast=True)
    _invalidate_caches()
    emit('channels_list', {'channels': get_all_channels(force=True)}, broadcast=True)

@socketio.on('group_member_action')
def on_group_member_action(data):
    actor = _require_authed_user()
    if not actor:
        return
    payload = data or {}
    group_name = payload.get('group_name', '')
    target_user = payload.get('target_user', '')
    action = payload.get('action', '')

    conn, db_type = get_db()
    cur = conn.cursor()
    if db_type == 'postgres':
        cur.execute("SELECT creator, members, mods FROM channels WHERE name = %s", (group_name,))
    else:
        cur.execute("SELECT creator, members, mods FROM channels WHERE name = ?", (group_name,))
    row = cur.fetchone()
    if not row:
        conn.close()
        return

    creator, members_raw, mods_raw = row[0], row[1], row[2]
    members = _parse_json_list(members_raw)
    mods = _parse_json_list(mods_raw)
    if creator and creator != 'system' and creator not in members:
        members.insert(0, creator)

    is_admin = (actor == creator or actor in mods or _is_admin_user(actor))

    if action == 'join':
        if actor not in members:
            members.append(actor)
            join_room(group_name)
    elif action == 'leave':
        if actor in members and actor != creator:
            members.remove(actor)
            if actor in mods:
                mods.remove(actor)
    elif action == 'add' and is_admin:
        if target_user and target_user not in members:
            members.append(target_user)
    elif action == 'remove' and is_admin:
        if target_user in members and target_user != creator:
            members.remove(target_user)
            if target_user in mods:
                mods.remove(target_user)
    elif action == 'toggle_mod' and (actor == creator or _is_admin_user(actor)):
        if target_user in mods:
            mods.remove(target_user)
        elif target_user in members and target_user != creator:
            mods.append(target_user)

    if db_type == 'postgres':
        cur.execute("UPDATE channels SET members = %s, mods = %s WHERE name = %s", (json.dumps(members), json.dumps(mods), group_name))
    else:
        cur.execute("UPDATE channels SET members = ?, mods = ? WHERE name = ?", (json.dumps(members), json.dumps(mods), group_name))
    conn.commit()
    conn.close()

    emit('group_updated', {'old_name': group_name, 'new_name': group_name}, broadcast=True)
    _invalidate_caches()
    emit('channels_list', {'channels': get_all_channels(force=True)}, broadcast=True)

@socketio.on('delete_group')
def on_delete_group(data):
    actor = _require_authed_user()
    if not actor:
        return
    group_name = (data or {}).get('group_name', '')
    if not group_name or group_name == '#general':
        return
    conn, db_type = get_db()
    cur = conn.cursor()
    if db_type == 'postgres':
        cur.execute("SELECT creator FROM channels WHERE name = %s", (group_name,))
    else:
        cur.execute("SELECT creator FROM channels WHERE name = ?", (group_name,))
    row = cur.fetchone()
    if row and (row[0] == actor or _is_admin_user(actor)):
        if db_type == 'postgres':
            cur.execute("DELETE FROM channels WHERE name = %s", (group_name,))
            cur.execute("DELETE FROM messages WHERE target = %s", (group_name,))
        else:
            cur.execute("DELETE FROM channels WHERE name = ?", (group_name,))
            cur.execute("DELETE FROM messages WHERE target = ?", (group_name,))
        conn.commit()
    conn.close()
    emit('group_deleted', {'group_name': group_name}, broadcast=True)
    _invalidate_caches()
    emit('channels_list', {'channels': get_all_channels(force=True)}, broadcast=True)

@socketio.on('admin_get_users')
def on_admin_get_users():
    actor = _require_authed_user()
    if not actor or not _is_admin_user(actor):
        return
    conn, db_type = get_db()
    cur = conn.cursor()
    cur.execute("SELECT username, role FROM users")
    users = [{'username': r[0], 'role': r[1]} for r in cur.fetchall()]
    conn.close()
    emit('admin_users_data', {'users': users})

@socketio.on('admin_change_role')
def on_admin_change_role(data):
    actor = _require_authed_user()
    if not actor or not _is_admin_user(actor):
        return
    payload = data or {}
    target_user = (payload.get('target_user') or '').strip()
    new_role = payload.get('role')
    if not target_user or new_role not in ('user', 'admin'):
        return
    conn, db_type = get_db()
    cur = conn.cursor()
    if db_type == 'postgres':
        cur.execute("UPDATE users SET role = %s WHERE username = %s", (new_role, target_user))
    else:
        cur.execute("UPDATE users SET role = ? WHERE username = ?", (new_role, target_user))
    conn.commit()
    conn.close()
    on_admin_get_users()

@socketio.on('admin_delete_user')
def on_admin_delete_user(data):
    actor = _require_authed_user()
    if not actor or not _is_admin_user(actor):
        return
    target_user = ((data or {}).get('target_user') or '').strip()
    if not target_user or target_user == actor:
        return
    conn, db_type = get_db()
    cur = conn.cursor()
    if db_type == 'postgres':
        cur.execute("DELETE FROM users WHERE username = %s", (target_user,))
    else:
        cur.execute("DELETE FROM users WHERE username = ?", (target_user,))
    conn.commit()
    conn.close()
    on_admin_get_users()

@socketio.on('update_avatar')
def on_update_avatar(data):
    user = _require_authed_user()
    if not user:
        return
    avatar = (data or {}).get('avatar', '')
    if not avatar:
        return
    cloud_url = upload_to_cloudinary(avatar, "image")
    final_avatar = cloud_url if cloud_url else avatar

    conn, db_type = get_db()
    cur = conn.cursor()
    if db_type == 'postgres':
        cur.execute("UPDATE users SET avatar = %s WHERE username = %s", (final_avatar, user))
    else:
        cur.execute("UPDATE users SET avatar = ? WHERE username = ?", (final_avatar, user))
    conn.commit()
    conn.close()
    _invalidate_caches()
    emit('avatar_updated', {'user': user, 'avatar': final_avatar}, broadcast=True)

@socketio.on('change_password')
def on_change_password(data):
    user = _require_authed_user()
    if not user:
        return
    payload = data or {}
    old_p = payload.get('old_pass', '')
    new_p = payload.get('new_pass', '')
    if not old_p or not new_p:
        return
    conn, db_type = get_db()
    cur = conn.cursor()

    if db_type == 'postgres':
        cur.execute("SELECT password_hash, salt FROM users WHERE username = %s", (user,))
    else:
        cur.execute("SELECT password_hash, salt FROM users WHERE username = ?", (user,))

    row = cur.fetchone()
    if row:
        pwd_hash, salt = row
        check_hash, _ = hash_password(old_p, salt)
        if check_hash == pwd_hash:
            new_hash, new_salt = hash_password(new_p)
            if db_type == 'postgres':
                cur.execute("UPDATE users SET password_hash = %s, salt = %s WHERE username = %s", (new_hash, new_salt, user))
            else:
                cur.execute("UPDATE users SET password_hash = ?, salt = ? WHERE username = ?", (new_hash, new_salt, user))
            conn.commit()
            conn.close()
            emit('pass_response', {'status': 'ok', 'message': 'Пароль успешно изменен!'})
            return
    conn.close()
    emit('pass_response', {'status': 'error', 'message': 'Неверный старый пароль!'})

@socketio.on('get_users')
def on_get_users(broadcast_all=False):
    now = time.time()
    if not broadcast_all and _users_cache['data'] is not None and (now - _users_cache['ts'] < 10):
        users = [{**u, 'online': (u['username'] in online_users)} for u in _users_cache['data']]
        emit('users_list', {'users': users})
        return
    conn, db_type = get_db()
    cur = conn.cursor()
    users = _build_users_list(cur)
    conn.close()
    _users_cache['data'] = users
    _users_cache['ts'] = now
    if broadcast_all:
        emit('users_list', {'users': users}, broadcast=True)
    else:
        emit('users_list', {'users': users})

@socketio.on('user_typing')
def on_user_typing(data):
    sender = _require_authed_user()
    if not sender:
        return
    payload = dict(data or {})
    target = payload.get('target')
    if not target:
        return
    payload['sender'] = sender
    emit('display_typing', payload, room=target, include_self=False)

@socketio.on('pin_msg')
def on_pin_msg(data):
    actor = _require_authed_user()
    if not actor:
        return
    payload = data or {}
    target = payload.get('target', '')
    msg = payload.get('msg', '')
    if not target:
        return
    if target.startswith('#'):
        conn, db_type = get_db()
        cur = conn.cursor()
        if db_type == 'postgres':
            cur.execute("SELECT creator, mods FROM channels WHERE name = %s", (target,))
        else:
            cur.execute("SELECT creator, mods FROM channels WHERE name = ?", (target,))
        ch_row = cur.fetchone()
        if ch_row:
            creator, mods = ch_row[0], _parse_json_list(ch_row[1])
            if creator not in ('system', actor) and actor not in mods and not _is_admin_user(actor):
                conn.close()
                return
        if db_type == 'postgres':
            cur.execute("UPDATE channels SET pinned_msg = %s WHERE name = %s", (msg, target))
        else:
            cur.execute("UPDATE channels SET pinned_msg = ? WHERE name = ?", (msg, target))
        conn.commit()
        conn.close()
        emit('update_pinned', {'target': target, 'msg': msg}, room=target)
    else:
        emit('update_pinned', {'target': target, 'msg': msg}, room=actor)
        if target != actor:
            emit('update_pinned', {'target': target, 'msg': msg}, room=target)

@socketio.on('mark_read')
def on_mark_read(data):
    user = _require_authed_user()
    if not user:
        return
    target = (data or {}).get('target')
    if not target:
        return
    conn, db_type = get_db()
    cur = conn.cursor()
    if db_type == 'postgres':
        cur.execute("UPDATE messages SET is_read = 1 WHERE target = %s AND sender = %s AND is_read = 0", (user, target))
    else:
        cur.execute("UPDATE messages SET is_read = 1 WHERE target = ? AND sender = ? AND is_read = 0", (user, target))
    conn.commit()
    conn.close()
    emit('messages_read', {'user': user, 'target': target}, room=target)

# --- СООБЩЕНИЯ И ИСТОРИЯ ЧАТА ---

@socketio.on('load_history')
def on_load_history(data):
    user = _require_authed_user()
    if not user:
        return
    payload = data or {}
    target = (payload.get('target') or '#general').strip()
    before_id = payload.get('before_id')
    after_id = payload.get('after_id')
    mode = payload.get('mode')
    if target.startswith('#'):
        join_room(target)
    conn, db_type = get_db()
    cur = conn.cursor()
    res = _fetch_history_payload(
        cur, db_type, user, target,
        before_id=before_id, after_id=after_id, mode=mode
    )
    conn.close()
    emit('history_loaded', res)

@socketio.on('load_media_item')
def on_load_media_item(data):
    user = _require_authed_user()
    if not user:
        return
    msg_id = (data or {}).get('msg_id')
    if not msg_id:
        return
    conn, db_type = get_db()
    cur = conn.cursor()
    if db_type == 'postgres':
        cur.execute("SELECT id, message, msg_type FROM messages WHERE id = %s", (msg_id,))
    else:
        cur.execute("SELECT id, message, msg_type FROM messages WHERE id = ?", (msg_id,))
    row = cur.fetchone()
    conn.close()
    if row:
        emit('media_item_loaded', {'msg_id': row[0], 'msg': row[1], 'msg_type': row[2]})

@socketio.on('send_msg')
def on_send_msg(data):
    sender = _require_authed_user()
    if not sender:
        return
    payload = dict(data or {})
    payload['sender'] = sender
    client_msg_id = payload.get('client_msg_id')
    raw_msg = payload.get('msg')
    text_for_rate = raw_msg if isinstance(raw_msg, str) else ''

    if not _check_rate_limit(f"msg:{sender}"):
        emit('rate_limited', {
            'message': 'Слишком много сообщений! Подождите пару секунд.',
            'client_msg_id': client_msg_id,
            'text': text_for_rate
        })
        return

    target = (payload.get('target') or '#general').strip()
    if not target:
        return
    payload['target'] = target

    if isinstance(raw_msg, str) and len(raw_msg) > 4000 and payload.get('msg_type', 'text') == 'text':
        raw_msg = raw_msg[:4000]
        payload['msg'] = raw_msg

    ttl_val = int(payload.get('ttl', 0) or 0)
    expires_at = (int(time.time()) + ttl_val) if ttl_val > 0 else 0

    conn, db_type = get_db()
    cur = conn.cursor()

    if db_type == 'postgres':
        cur.execute("""
            INSERT INTO messages (sender, target, message, msg_type, reply_to, reply_text, ttl, expires_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id
        """, (sender, target, raw_msg, payload.get('msg_type', 'text'), payload.get('reply_to'), payload.get('reply_text', ''), ttl_val, expires_at))
        msg_id = cur.fetchone()[0]
    else:
        cur.execute("""
            INSERT INTO messages (sender, target, message, msg_type, reply_to, reply_text, ttl, expires_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (sender, target, raw_msg, payload.get('msg_type', 'text'), payload.get('reply_to'), payload.get('reply_text', ''), ttl_val, expires_at))
        msg_id = cur.lastrowid

    conn.commit()
    conn.close()

    payload['id'] = msg_id
    payload['is_read'] = 0
    payload['is_edited'] = 0

    emit('msg_ack', {
        'client_msg_id': client_msg_id,
        'id': msg_id,
        'target': target
    })

    if target.startswith('#'):
        emit('new_msg', payload, room=target)
    else:
        emit('new_msg', payload, room=target)
        if sender != target:
            emit('new_msg', payload, room=sender)

        recipient_active_chat = user_active_chats.get(target)
        if recipient_active_chat != sender:
            display_text = payload.get('msg') or ''
            if payload.get('msg_type') == 'voice':
                display_text = '🎤 Голосовое сообщение'
            elif payload.get('msg_type') == 'video_note':
                display_text = '📹 Видео-сообщение'
            elif payload.get('msg_type') == 'sticker':
                display_text = '🎨 Стикер'
            elif payload.get('msg_type') == 'file':
                display_text = '📁 Файл'
            _send_push_async(target, f"Сообщение от {sender}", str(display_text)[:140])

@socketio.on('edit_msg')
def on_edit_msg(data):
    actor = _require_authed_user()
    if not actor:
        return
    payload = data or {}
    msg_id = payload.get('msg_id')
    new_text = payload.get('new_text', '')
    if not msg_id or not new_text:
        return
    conn, db_type = get_db()
    cur = conn.cursor()
    if db_type == 'postgres':
        cur.execute("SELECT sender FROM messages WHERE id = %s", (msg_id,))
    else:
        cur.execute("SELECT sender FROM messages WHERE id = ?", (msg_id,))
    row = cur.fetchone()
    if not row or (row[0] != actor and not _is_admin_user(actor)):
        conn.close()
        return
    if db_type == 'postgres':
        cur.execute("UPDATE messages SET message = %s, is_edited = 1 WHERE id = %s", (new_text, msg_id))
    else:
        cur.execute("UPDATE messages SET message = ?, is_edited = 1 WHERE id = ?", (new_text, msg_id))
    conn.commit()
    conn.close()
    rooms = _get_message_chat_rooms(msg_id)
    for r in rooms:
        emit('msg_edited', {'msg_id': msg_id, 'new_text': new_text}, room=r)

@socketio.on('add_reaction')
def on_add_reaction(data):
    user = _require_authed_user()
    if not user:
        return
    payload = data or {}
    msg_id = payload.get('msg_id')
    emoji = payload.get('emoji')
    if not msg_id or not emoji:
        return
    conn, db_type = get_db()
    cur = conn.cursor()
    if db_type == 'postgres':
        cur.execute("SELECT reactions FROM messages WHERE id = %s", (msg_id,))
    else:
        cur.execute("SELECT reactions FROM messages WHERE id = ?", (msg_id,))
    row = cur.fetchone()

    if row:
        reactions = json.loads(row[0] or '{}')
        if emoji not in reactions:
            reactions[emoji] = []
        if user in reactions[emoji]:
            reactions[emoji].remove(user)
        else:
            reactions[emoji].append(user)

        if db_type == 'postgres':
            cur.execute("UPDATE messages SET reactions = %s WHERE id = %s", (json.dumps(reactions), msg_id))
        else:
            cur.execute("UPDATE messages SET reactions = ? WHERE id = ?", (json.dumps(reactions), msg_id))
        conn.commit()
        conn.close()
        rooms = _get_message_chat_rooms(msg_id)
        for r in rooms:
            emit('update_msg_reactions', {'msg_id': msg_id, 'reactions': reactions}, room=r)
    else:
        conn.close()

@socketio.on('delete_msg')
def on_delete_msg(data):
    actor = _require_authed_user()
    if not actor:
        return
    msg_id = (data or {}).get('msg_id')
    if not msg_id:
        return
    rooms = _get_message_chat_rooms(msg_id)
    conn, db_type = get_db()
    cur = conn.cursor()
    if db_type == 'postgres':
        cur.execute("SELECT sender FROM messages WHERE id = %s", (msg_id,))
    else:
        cur.execute("SELECT sender FROM messages WHERE id = ?", (msg_id,))
    row = cur.fetchone()
    if not row or (row[0] != actor and not _is_admin_user(actor)):
        conn.close()
        return
    if db_type == 'postgres':
        cur.execute("DELETE FROM messages WHERE id = %s", (msg_id,))
    else:
        cur.execute("DELETE FROM messages WHERE id = ?", (msg_id,))
    conn.commit()
    conn.close()
    for r in rooms:
        emit('msg_deleted', {'msg_id': msg_id}, room=r)

# --- СОБЫТИЯ ИГРЫ «МАФИЯ» ---

@socketio.on('webrtc_join')
def on_webrtc_join(data):
    user = _require_authed_user()
    if not user:
        return
    room_id = (data or {}).get('room_id')
    if not room_id:
        return
    join_room(room_id)
    emit('webrtc_user_joined', {'user': user, 'sid': request.sid}, room=room_id, include_self=False)

@socketio.on('webrtc_signal')
def on_webrtc_signal(data):
    user = _require_authed_user()
    if not user:
        return
    payload = dict(data or {})
    target_sid = payload.get('target_sid')
    payload['sender_sid'] = request.sid
    if target_sid:
        emit('webrtc_signal', payload, room=target_sid)

def broadcast_room_state(room_id):
    room = mafia_rooms.get(room_id)
    if not room:
        return
    emit('mafia_room_update', {
        'room_id': room.room_id,
        'name': room.name,
        'state': room.state,
        'players': room.players,
        'logs': room.logs,
        'timer_end': room.timer_end
    }, broadcast=True)

@socketio.on('mafia_get_rooms')
def on_mafia_get_rooms():
    rinfo = {}
    for rid, r in mafia_rooms.items():
        rinfo[rid] = {'name': r.name, 'state': r.state, 'count': len(r.players)}
    emit('mafia_rooms_list', {'rooms': rinfo})

@socketio.on('mafia_get_room_state')
def on_mafia_get_room_state(data):
    user = _require_authed_user()
    if not user:
        return
    room_id = (data or {}).get('room_id')
    if room_id in mafia_rooms:
        broadcast_room_state(room_id)

@socketio.on('mafia_join')
def on_mafia_join(data):
    user = _require_authed_user()
    if not user:
        return
    rid = (data or {}).get('room_id')
    room = mafia_rooms.get(rid)
    if room and room.add_player(user):
        room.logs.append(f"Игрок **{user}** занял место.")
        broadcast_room_state(rid)

@socketio.on('mafia_leave')
def on_mafia_leave(data):
    user = _require_authed_user()
    if not user:
        return
    rid = (data or {}).get('room_id')
    room = mafia_rooms.get(rid)
    if room and room.remove_player(user):
        room.logs.append(f"Игрок **{user}** покинул место.")
        broadcast_room_state(rid)

@socketio.on('mafia_start')
def on_mafia_start(data):
    user = _require_authed_user()
    if not user:
        return
    rid = (data or {}).get('room_id')
    room = mafia_rooms.get(rid)
    if not room or user not in room.players:
        return
    ok, msg = room.start_game()
    if ok:
        broadcast_room_state(rid)

@socketio.on('mafia_action')
def on_mafia_action(data):
    user = _require_authed_user()
    if not user:
        return
    payload = data or {}
    rid = payload.get('room_id')
    room = mafia_rooms.get(rid)
    if not room or user not in room.players or not room.players[user]['alive']:
        return
    target = payload.get('target')
    act = payload.get('action')
    if target not in room.players:
        return

    if room.state == 'night':
        if act == 'kill' and room.players[user]['role'] == 'mafia':
            room.night_actions['mafia'][user] = target
        alive_mafia = [u for u, p in room.players.items() if p['alive'] and p['role'] == 'mafia']
        if alive_mafia and len(room.night_actions['mafia']) >= len(alive_mafia):
            room.process_night()
            broadcast_room_state(rid)

    elif room.state == 'day':
        if act == 'vote':
            room.day_votes[user] = target
            alive_count = sum(1 for p in room.players.values() if p['alive'])
            if alive_count and len(room.day_votes) >= alive_count:
                room.process_day()
                broadcast_room_state(rid)

@socketio.on('vote_poll')
def on_vote_poll(data):
    user = _require_authed_user()
    if not user:
        return
    payload = data or {}
    msg_id = payload.get('msg_id')
    opt_idx = payload.get('option_idx')
    if msg_id is None or opt_idx is None:
        return
    rooms = _get_message_chat_rooms(msg_id)
    conn, db_type = get_db()
    cur = conn.cursor()
    if db_type == 'postgres':
        cur.execute("SELECT message FROM messages WHERE id = %s AND msg_type = 'poll'", (msg_id,))
    else:
        cur.execute("SELECT message FROM messages WHERE id = ? AND msg_type = 'poll'", (msg_id,))
    row = cur.fetchone()
    if row:
        try:
            poll_obj = json.loads(row[0])
            options = poll_obj.get('options', [])
            if not isinstance(opt_idx, int) or opt_idx < 0 or opt_idx >= len(options):
                conn.close()
                return
            votes = poll_obj.get('votes', {})
            for k in list(votes.keys()):
                if user in votes[k]:
                    votes[k].remove(user)
            key = str(opt_idx)
            if key not in votes:
                votes[key] = []
            votes[key].append(user)
            poll_obj['votes'] = votes
            new_json = json.dumps(poll_obj, ensure_ascii=False)
            if db_type == 'postgres':
                cur.execute("UPDATE messages SET message = %s WHERE id = %s", (new_json, msg_id))
            else:
                cur.execute("UPDATE messages SET message = ? WHERE id = ?", (new_json, msg_id))
            conn.commit()
            for r in rooms:
                emit('poll_updated', {'msg_id': msg_id, 'poll': poll_obj}, room=r)
        except Exception as e:
            print("Poll vote error:", e)
    conn.close()

@app.route('/link_preview')
def link_preview_route():
    target_url = (request.args.get('url') or '').strip()
    if not target_url.startswith(('http://', 'https://')):
        return jsonify({'status': 'error'}), 400
    try:
        import re
        req = urllib.request.Request(target_url, headers={'User-Agent': 'Mozilla/5.0 (compatible; SpeczvyazokBot/1.0)'})
        with urllib.request.urlopen(req, timeout=4) as resp:
            html_bytes = resp.read(65536)
            page = html_bytes.decode('utf-8', errors='ignore')
        title_m = re.search(r'<meta[^>]+property=[\'\"]og:title[\'\"][^>]+content=[\'\"]([^\'\"]+)[\'\"]', page, re.I) or re.search(r'<title[^>]*>([^<]+)</title>', page, re.I)
        desc_m = re.search(r'<meta[^>]+property=[\'\"]og:description[\'\"][^>]+content=[\'\"]([^\'\"]+)[\'\"]', page, re.I) or re.search(r'<meta[^>]+name=[\'\"]description[\'\"][^>]+content=[\'\"]([^\'\"]+)[\'\"]', page, re.I)
        img_m = re.search(r'<meta[^>]+property=[\'\"]og:image[\'\"][^>]+content=[\'\"]([^\'\"]+)[\'\"]', page, re.I)
        title = title_m.group(1).strip() if title_m else ''
        desc = desc_m.group(1).strip() if desc_m else ''
        img = img_m.group(1).strip() if img_m else ''
        if not title and not desc:
            return jsonify({'status': 'empty'})
        return jsonify({'status': 'ok', 'title': title[:120], 'description': desc[:200], 'image': img})
    except Exception:
        return jsonify({'status': 'error'})

def _get_runner_top(cur):
    cur.execute("SELECT username, score FROM runner_scores ORDER BY score DESC LIMIT 10")
    return [{'username': r[0], 'score': r[1]} for r in cur.fetchall()]

@socketio.on('runner_get_leaderboard')
def on_runner_get_leaderboard():
    conn, db_type = get_db()
    cur = conn.cursor()
    top = _get_runner_top(cur)
    conn.close()
    emit('runner_leaderboard_data', {'leaderboard': top})

@socketio.on('runner_submit_score')
def on_runner_submit_score(data):
    user = _require_authed_user()
    if not user:
        return
    score = int((data or {}).get('score', 0) or 0)
    if score <= 0:
        return
    now = int(time.time())
    conn, db_type = get_db()
    cur = conn.cursor()
    if db_type == 'postgres':
        cur.execute("""
            INSERT INTO runner_scores (username, score, updated_at)
            VALUES (%s, %s, %s)
            ON CONFLICT (username) DO UPDATE SET
                score = GREATEST(runner_scores.score, EXCLUDED.score),
                updated_at = EXCLUDED.updated_at
        """, (user, score, now))
    else:
        cur.execute("SELECT score FROM runner_scores WHERE username = ?", (user,))
        row = cur.fetchone()
        if not row:
            cur.execute("INSERT INTO runner_scores (username, score, updated_at) VALUES (?, ?, ?)", (user, score, now))
        elif score > row[0]:
            cur.execute("UPDATE runner_scores SET score = ?, updated_at = ? WHERE username = ?", (score, now, user))
    conn.commit()
    top = _get_runner_top(cur)
    conn.close()
    emit('runner_leaderboard_data', {'leaderboard': top}, broadcast=True)

if __name__ == '__main__':
    _start_keepalive_once()
    port = int(os.environ.get('PORT', 5000))
    socketio.run(app, host='0.0.0.0', port=port, allow_unsafe_werkzeug=True)
