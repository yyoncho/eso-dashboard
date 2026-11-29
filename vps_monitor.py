#!/usr/bin/env python3
"""
Monitor whether the VPS is pushing ESO data and alert via Telegram.

Usage:
  python3 vps_monitor.py               # run once (for cron)
  python3 vps_monitor.py --loop        # run continuously every 5 min
  python3 vps_monitor.py --test        # send a test message

State is stored in /tmp/vps_monitor_state.json.
Alerts are sent when lag exceeds ALERT_THRESHOLD seconds (default: 20 min).
Recovery is sent when lag returns below OK_THRESHOLD (default: 10 min).
"""

import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

# ── config ────────────────────────────────────────────────────────────────────
import os
BOT_TOKEN   = os.environ.get('TG_BOT_TOKEN') or os.environ.get('TELEGRAM_BOT_TOKEN', '')
CHAT_ID     = os.environ.get('TG_CHAT_ID')   or os.environ.get('TELEGRAM_CHAT_ID',   '')

LATEST_URL       = 'https://raw.githubusercontent.com/yyoncho/eso-dashboard/data/data/latest.json'
ALERT_THRESHOLD  = 20 * 60   # 20 min → stale
OK_THRESHOLD     = 10 * 60   # 10 min → recovered
STATE_FILE       = Path('/tmp/vps_monitor_state.json')
LOOP_INTERVAL    = 300        # seconds between checks in --loop mode


def fetch_latest_ts() -> float:
    """Return Unix timestamp of the latest ESO data point, or raise."""
    import urllib.request
    with urllib.request.urlopen(LATEST_URL, timeout=15) as r:
        data = json.loads(r.read())
    ts_str = data.get('timestamp_utc', '')
    dt = datetime.strptime(ts_str, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc)
    return dt.timestamp()


def send_telegram(msg: str):
    if not BOT_TOKEN or not CHAT_ID:
        print(f'[TG not configured] {msg}')
        return
    import urllib.request, urllib.parse
    url = f'https://api.telegram.org/bot{BOT_TOKEN}/sendMessage'
    payload = json.dumps({'chat_id': CHAT_ID, 'text': msg, 'parse_mode': 'HTML'}).encode()
    req = urllib.request.Request(url, data=payload, headers={'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=10) as r:
        resp = json.loads(r.read())
    if not resp.get('ok'):
        print(f'TG error: {resp}')


def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text())
    except Exception:
        return {'alerted': False, 'last_ok_ts': 0.0}


def save_state(s: dict):
    STATE_FILE.write_text(json.dumps(s))


def check():
    state = load_state()
    now = datetime.now(timezone.utc)
    now_ts = now.timestamp()

    try:
        data_ts = fetch_latest_ts()
        lag = now_ts - data_ts
        lag_min = lag / 60
        data_time = datetime.fromtimestamp(data_ts, timezone.utc).strftime('%H:%M UTC')
        print(f'[{now.strftime("%H:%M:%S")}] lag={lag_min:.1f} min, last data: {data_time}')

        if lag > ALERT_THRESHOLD and not state['alerted']:
            # First alert
            msg = (
                f'⚠️ <b>ESO poller stale</b>\n'
                f'Last data: {data_time}\n'
                f'Lag: {lag_min:.0f} min\n'
                f'VPS may be down — local backup poller should take over.'
            )
            send_telegram(msg)
            state['alerted'] = True
            print('→ Alert sent')

        elif lag <= OK_THRESHOLD and state['alerted']:
            # Recovery
            msg = (
                f'✅ <b>ESO poller recovered</b>\n'
                f'Last data: {data_time}\n'
                f'Lag back to {lag_min:.0f} min'
            )
            send_telegram(msg)
            state['alerted'] = False
            state['last_ok_ts'] = now_ts
            print('→ Recovery sent')

    except Exception as e:
        print(f'Error fetching latest: {e}')
        if not state['alerted']:
            send_telegram(f'⚠️ <b>ESO monitor error</b>\n{e}')
            state['alerted'] = True

    save_state(state)


def main():
    if '--test' in sys.argv:
        send_telegram('🔔 ESO monitor test — bot works!')
        print('Test message sent.')
        return

    if '--loop' in sys.argv:
        print(f'Starting monitor loop (interval={LOOP_INTERVAL}s)')
        while True:
            check()
            time.sleep(LOOP_INTERVAL)
    else:
        check()


if __name__ == '__main__':
    main()
