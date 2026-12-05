import json
import logging
import sqlite3
import subprocess
import time
from calendar import monthrange
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date, datetime, time as wall_time, timedelta, timezone


logger = logging.getLogger(__name__)
GIGABYTE = 1_000_000_000


def cycle_start(today, reset_day):
    start = today.replace(day=min(reset_day, monthrange(today.year, today.month)[1]))
    if start <= today:
        return start
    previous = today.replace(day=1) - timedelta(days=1)
    return previous.replace(day=min(reset_day, previous.day))


def billing_day(server):
    billing_date = server['createdOn'] or server['dueDate']
    return date.fromisoformat(billing_date).day if billing_date else 1


def traffic_delta(previous, sample):
    delta = 0
    for name, counters in sample['network'].items():
        if sample['boot'] != previous['boot']:
            delta += sum(counters)
        elif name in previous['network']:
            delta += sum(new - old if new >= old else new for old, new in zip(previous['network'][name], counters))
    return delta


class ServerUsage:
    def __init__(self, database, zone):
        self.database = database
        self.zone = zone
        with closing(sqlite3.connect(database)) as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS resource_samples (
                    server_id TEXT PRIMARY KEY, sampled_at INTEGER NOT NULL, data TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS traffic_daily (
                    server_id TEXT NOT NULL, day TEXT NOT NULL, bytes INTEGER NOT NULL,
                    PRIMARY KEY (server_id, day)
                );
                CREATE TABLE IF NOT EXISTS traffic_limits (
                    server_id TEXT PRIMARY KEY, limit_gb INTEGER, reset_day INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS traffic_started (
                    server_id TEXT PRIMARY KEY, day TEXT NOT NULL
                );
            ''')

    def record(self, server_id, sampled_at, sample):
        day = datetime.fromtimestamp(sampled_at, self.zone).date()
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            last = db.execute('SELECT sampled_at, data FROM resource_samples WHERE server_id = ?', (server_id,)).fetchone()
            if sample['network']:
                db.execute('INSERT OR IGNORE INTO traffic_started VALUES (?, ?)', (server_id, day.isoformat()))
            if last:
                last_at, last_data = last
                if last_at >= sampled_at:
                    return
                delta = traffic_delta(json.loads(last_data), sample)
                # Attribute a sample that straddles midnight to both calendar days.
                cursor = last_at
                while delta and cursor < sampled_at:
                    sample_day = datetime.fromtimestamp(cursor, self.zone).date()
                    midnight = int(datetime.combine(sample_day + timedelta(days=1), wall_time(), self.zone).timestamp())
                    end = min(midnight, sampled_at)
                    part = delta * (end - cursor) // (sampled_at - cursor)
                    db.execute('''
                        INSERT INTO traffic_daily VALUES (?, ?, ?)
                        ON CONFLICT(server_id, day) DO UPDATE SET bytes = bytes + excluded.bytes
                    ''', (server_id, sample_day.isoformat(), part))
                    delta -= part
                    cursor = end
            db.execute('INSERT OR REPLACE INTO resource_samples VALUES (?, ?, ?)', (server_id, sampled_at, json.dumps(sample)))

    def snapshot(self, servers, today):
        with closing(sqlite3.connect(self.database)) as db:
            db.execute('BEGIN')
            for server in servers:
                key = (server['id'],)
                row = db.execute('SELECT sampled_at, data FROM resource_samples WHERE server_id = ?', key).fetchone()
                if row:
                    sampled_at, raw = row
                    data = json.loads(raw)
                    server['resources'] = {field: data[field] for field in ('memory', 'disk')}
                    server['resources']['sampledAt'] = datetime.fromtimestamp(sampled_at, timezone.utc).isoformat()
                limit = db.execute('SELECT limit_gb FROM traffic_limits WHERE server_id = ?', key).fetchone()
                limit_gb = limit[0] if limit else None
                reset_day = billing_day(server)
                start = cycle_start(today, reset_day).isoformat()
                if server['createdOn']:
                    start = max(start, server['createdOn'])
                first = db.execute('SELECT day FROM traffic_started WHERE server_id = ?', key).fetchone()
                used = None
                if first:
                    used = db.execute('''
                        SELECT COALESCE(SUM(bytes), 0) FROM traffic_daily
                        WHERE server_id = ? AND day BETWEEN ? AND ?
                    ''', (*key, start, today.isoformat())).fetchone()[0]
                server['traffic'] = {
                    'used': used, 'limitGb': limit_gb, 'limit': limit_gb * GIGABYTE if limit_gb else None,
                    'resetDay': reset_day, 'periodStart': start, 'since': max(first[0], start) if first else None,
                }

    def save_limit(self, server, limit_gb):
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute('INSERT OR REPLACE INTO traffic_limits VALUES (?, ?, ?)', (server['id'], limit_gb, billing_day(server)))


def poll_server(address, identity, known_hosts):
    command = [
        '/usr/bin/ssh', '-F', '/dev/null', '-i', str(identity), '-o', 'IdentitiesOnly=yes',
        '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=6', '-o', 'StrictHostKeyChecking=yes',
        '-o', f'UserKnownHostsFile={known_hosts}', '-o', 'GlobalKnownHostsFile=/dev/null',
        f'molokohub-metrics@{address}',
    ]
    result = subprocess.run(command, capture_output=True, timeout=12, check=True)
    sample = json.loads(result.stdout)
    for field in ('memory', 'disk'):
        used, total = sample[field]
        if type(used) is not int or type(total) is not int or not 0 <= used <= total or total == 0:
            raise ValueError(f'Invalid {field} sample')
    if not isinstance(sample['boot'], str) or not isinstance(sample['network'], dict):
        raise ValueError('Invalid network sample')
    for counters in sample['network'].values():
        if len(counters) != 2 or not all(type(counter) is int and counter >= 0 for counter in counters):
            raise ValueError('Invalid network counters')
    return sample


def run_usage(usage, servers, identity, known_hosts):
    def poll(server_id, address):
        try:
            sample = poll_server(address, identity, known_hosts)
            usage.record(server_id, int(time.time()), sample)
        except (OSError, sqlite3.Error, subprocess.SubprocessError, KeyError, TypeError, ValueError):
            logger.warning('Could not collect resource metrics for %s', server_id)

    with ThreadPoolExecutor(max_workers=len(servers)) as executor:
        while True:
            started_at = time.monotonic()
            jobs = [executor.submit(poll, server_id, server['address']) for server_id, server in servers.items()]
            for job in jobs:
                job.result()
            time.sleep(max(0, 60 - (time.monotonic() - started_at)))
