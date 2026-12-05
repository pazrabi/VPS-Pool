import argparse
import json
import logging
import re
import socket
import sqlite3
import time
from calendar import monthrange
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date, datetime, timezone
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address
from pathlib import Path
from threading import Lock, Thread
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from server_usage import ServerUsage, run_usage


SSH_PORT = 22
SSH_TIMEOUT = 3
STATUS_TTL = 10
SAMARA = ZoneInfo('Europe/Samara')
REMINDER_DAYS = 3
REMINDER_HOUR = 9
logger = logging.getLogger(__name__)


def load_inventory(path):
    raw = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(raw, dict) or not raw:
        raise ValueError('Inventory must be a nonempty object keyed by server ID')
    servers = {}
    for server_id, server in raw.items():
        if not re.fullmatch(r'[a-z0-9][a-z0-9-]*', server_id) or not isinstance(server, dict):
            raise ValueError('Invalid server ID or inventory entry')
        name, address = server.get('name'), server.get('address')
        if not isinstance(name, str) or not name.strip() or not isinstance(address, str):
            raise ValueError('Each server needs a name and IP address')
        cost = server.get('monthlyCostCents')
        if cost is not None and (type(cost) is not int or not 0 <= cost <= 1_000_000_000):
            raise ValueError('Monthly cost must be a nonnegative amount in cents')
        servers[server_id] = {'name': name, 'address': str(ip_address(address)), 'monthlyCostCents': cost}
    return servers


def next_payment(created_on, today):
    months = max(1, (today.year - created_on.year) * 12 + today.month - created_on.month)
    year, month = divmod(created_on.year * 12 + created_on.month - 1 + months, 12)
    month += 1
    due = date(year, month, min(created_on.day, monthrange(year, month)[1]))
    if due >= today:
        return due
    year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return date(year, month, min(created_on.day, monthrange(year, month)[1]))


def ssh_reachable(address):
    try:
        with socket.create_connection((address, SSH_PORT), timeout=SSH_TIMEOUT):
            return True
    except OSError:
        return False


class ServerPool:
    def __init__(self, database, servers):
        self.database = database
        self.servers = servers
        self.status_lock = Lock()
        self.last_status = None
        self.status_expires = 0
        with closing(sqlite3.connect(self.database)) as db:
            db.execute('CREATE TABLE IF NOT EXISTS payments (server_id TEXT PRIMARY KEY, due_date TEXT NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS server_creation (server_id TEXT PRIMARY KEY, created_on TEXT NOT NULL)')
            db.execute('''CREATE TABLE IF NOT EXISTS sent_reminders (
                server_id TEXT NOT NULL, due_date TEXT NOT NULL, PRIMARY KEY (server_id, due_date)
            )''')

    def inventory(self, today):
        with closing(sqlite3.connect(self.database)) as db:
            dates = db.execute('''
                SELECT server_id, created_on, NULL FROM server_creation
                UNION ALL
                SELECT server_id, NULL, due_date FROM payments
                WHERE server_id NOT IN (SELECT server_id FROM server_creation)
            ''')
            dates_by_id = {server_id: (created_on, due_date) for server_id, created_on, due_date in dates}
        servers = []
        for server_id, server in self.servers.items():
            created_on, due_date = dates_by_id.get(server_id, (None, None))
            if created_on:
                due_date = next_payment(date.fromisoformat(created_on), today).isoformat()
            servers.append({**server, 'id': server_id, 'createdOn': created_on, 'dueDate': due_date})
        return servers

    def save_creation(self, server_id, created_on):
        with closing(sqlite3.connect(self.database)) as db, db:
            inserted = db.execute('''
                INSERT INTO server_creation (server_id, created_on) VALUES (?, ?)
                ON CONFLICT(server_id) DO NOTHING
            ''', (server_id, created_on.isoformat())).rowcount == 1
            if inserted:
                db.execute('DELETE FROM payments WHERE server_id = ?', (server_id,))
            return inserted

    def send_due_reminders(self, now, send):
        if now.hour < REMINDER_HOUR:
            return
        today = now.date()
        for server in self.inventory(today):
            if not server['dueDate']:
                continue
            due_date = date.fromisoformat(server['dueDate'])
            if (due_date - today).days != REMINDER_DAYS:
                continue
            key = server['id'], server['dueDate']
            with closing(sqlite3.connect(self.database)) as db:
                if db.execute('SELECT 1 FROM sent_reminders WHERE server_id = ? AND due_date = ?', key).fetchone():
                    continue
                text = (
                    f"Оплата сервера через {REMINDER_DAYS} дня\n"
                    f"{server['name']} · {server['address']}\n"
                    f"Дата оплаты: {due_date:%d.%m.%Y}\n\nhttps://molokohub.site/#servers"
                )
                if send(text):
                    with db:
                        db.execute('INSERT INTO sent_reminders VALUES (?, ?)', key)

    def status(self):
        with self.status_lock:
            if time.monotonic() >= self.status_expires:
                with ThreadPoolExecutor(max_workers=len(self.servers)) as executor:
                    results = executor.map(ssh_reachable, (server['address'] for server in self.servers.values()))
                    statuses = dict(zip(self.servers, results))
                self.last_status = {
                    'statuses': statuses,
                    'checkedAt': datetime.now(timezone.utc).isoformat(timespec='milliseconds'),
                }
                self.status_expires = time.monotonic() + STATUS_TTL
            return self.last_status


def telegram_sender(config):
    url = f"https://api.telegram.org/bot{config['token']}/sendMessage"

    def send(text):
        data = json.dumps({'chat_id': config['chatId'], 'text': text}).encode('utf-8')
        request = Request(url, data, {'Content-Type': 'application/json'})
        try:
            with urlopen(request, timeout=10) as response:
                result = json.load(response)
                if isinstance(result, dict) and result.get('ok') is True:
                    return True
        except (HTTPException, OSError, ValueError):
            pass
        logger.warning('Telegram did not confirm delivery of a server payment reminder')
        return False

    return send


def run_reminders(pool, send):
    while True:
        try:
            pool.send_due_reminders(datetime.now(SAMARA), send)
        except sqlite3.Error:
            logger.exception('Could not process server payment reminders')
        time.sleep(60 - time.time() % 60)


class Handler(BaseHTTPRequestHandler):
    timeout = 10

    def send_json(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == '/inventory':
            today = datetime.now(SAMARA).date()
            servers = self.server.pool.inventory(today)
            self.server.usage.snapshot(servers, today)
            self.send_json(200, {'today': today.isoformat(), 'servers': servers})
        elif self.path == '/status':
            self.send_json(200, self.server.pool.status())
        else:
            scope, _, server_id = self.path.rpartition('/')
            access = self.server.access.get(server_id) if scope == '/access' and server_id in self.server.pool.servers else None
            if access:
                self.send_json(200, {'password': access['password']})
            else:
                self.send_json(404, {'error': 'Not found'})

    def do_PUT(self):
        scope, _, server_id = self.path.rpartition('/')
        if scope not in ('/payments', '/traffic') or server_id not in self.server.pool.servers:
            self.send_json(404, {'error': 'Unknown server'})
            return
        if self.headers.get_content_type() != 'application/json':
            self.send_json(415, {'error': 'Expected application/json'})
            return
        today = datetime.now(SAMARA).date()
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if not 0 < length <= 1024:
                raise ValueError
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                raise ValueError
        except ValueError:
            self.send_json(400, {'error': 'Expected a JSON object'})
            return
        if scope == '/traffic':
            limit = data.get('limitGb')
            if 'limitGb' not in data or (limit is not None and (type(limit) is not int or not 1 <= limit <= 1_000_000_000)):
                self.send_json(400, {'error': 'Invalid traffic limit'})
                return
            usage = self.server.usage
            server = next(item for item in self.server.pool.inventory(today) if item['id'] == server_id)
            usage.save_limit(server, limit)
            usage.snapshot([server], today)
            self.send_json(200, server['traffic'])
            return
        try:
            if not isinstance(data.get('createdOn'), str):
                raise ValueError
            raw_date = data['createdOn']
            created_on = date.fromisoformat(raw_date)
            if created_on.isoformat() != raw_date or created_on > today:
                raise ValueError
        except ValueError:
            self.send_json(400, {'error': 'Expected createdOn as YYYY-MM-DD up to today'})
            return
        pool = self.server.pool
        if not pool.save_creation(server_id, created_on):
            existing = next(server for server in pool.inventory(today) if server['id'] == server_id)
            self.send_json(409, {
                'error': 'Creation date already saved',
                'createdOn': existing['createdOn'],
                'dueDate': existing['dueDate'],
            })
            return
        self.send_json(200, {
            'createdOn': raw_date,
            'dueDate': next_payment(created_on, today).isoformat(),
        })


def main():
    parser = argparse.ArgumentParser(description='Molokohub server pool API')
    parser.add_argument('--port', type=int, default=8075)
    parser.add_argument('--database', required=True)
    parser.add_argument('--inventory', type=Path, required=True)
    parser.add_argument('--telegram-config', type=Path)
    parser.add_argument('--access-config', type=Path)
    parser.add_argument('--probe-key', type=Path)
    parser.add_argument('--probe-hosts', type=Path)
    args = parser.parse_args()
    if bool(args.probe_key) != bool(args.probe_hosts):
        parser.error('--probe-key and --probe-hosts must be supplied together')
    try:
        servers = load_inventory(args.inventory)
    except (OSError, ValueError):
        parser.error('Could not load a valid inventory from --inventory')
    with ThreadingHTTPServer(('127.0.0.1', args.port), Handler) as server:
        server.pool = ServerPool(args.database, servers)
        server.usage = ServerUsage(args.database, SAMARA)
        server.access = json.loads(args.access_config.read_text()) if args.access_config else {}
        if args.probe_key:
            Thread(target=run_usage, args=(server.usage, servers, args.probe_key, args.probe_hosts), daemon=True).start()
        if args.telegram_config is not None:
            send = telegram_sender(json.loads(args.telegram_config.read_text()))
            Thread(target=run_reminders, args=(server.pool, send), daemon=True).start()
        server.serve_forever()


if __name__ == '__main__':
    main()
