#!/usr/bin/env python3
"""
Local backup poller — runs on dev machine, pushes only when the VPS is stale.

Acts as a hot standby: fetches ESO data every 5 min via a headless browser
(bypasses TLS/WAF — a real browser connection is required, confirmed by
testing: matching cookies/headers/TLS fingerprint through curl_cffi alone
still gets 403'd), but commits and pushes only when the latest remote
timestamp is older than BACKUP_THRESHOLD seconds (default 15 min = 3 missed
VPS cycles).  When the VPS recovers it will push again and local silently
steps back — no coordination needed.

Uses Lightpanda (github.com/lightpanda-io/browser) instead of Chromium: same
WAF pass (it runs a real JS engine), ~50MB RSS instead of Chromium's ~700MB.
Install: curl -L -o ~/.local/bin/lightpanda \
  https://github.com/lightpanda-io/browser/releases/download/1.0.5/lightpanda-x86_64-linux
  && chmod +x ~/.local/bin/lightpanda

Start: python3 local_poller.py
Stop:  kill $(cat /tmp/local_poller.pid)
"""

import fcntl
import json
import os
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

SCRIPT_DIR    = Path(__file__).parent
DATA_WORKTREE = SCRIPT_DIR.parent / 'eso-data'
DATA_DIR      = DATA_WORKTREE / 'data'
LOCK_FILE     = Path('/tmp/local_poller.lock')
PID_FILE      = Path('/tmp/local_poller.pid')
LOG_FILE      = Path('/tmp/poller.log')
INTERVAL          = 300   # seconds between polls
BACKUP_THRESHOLD  = int(os.environ.get('BACKUP_THRESHOLD', 900))  # 0 = always push (primary)

LIGHTPANDA_BIN  = Path.home() / '.local' / 'bin' / 'lightpanda'
LIGHTPANDA_PORT = 9222
LIGHTPANDA_LOG  = Path('/tmp/lightpanda.log')

os.environ['DATA_DIR'] = str(DATA_DIR)
# fetch.py lives in eso-private/ (skip-worktree on VPS, not committed to repo).
# Try sibling of the repo root first, then same dir as this script.
_PRIVATE_DIR = next(
    (d for d in [
        SCRIPT_DIR.parent.parent / 'eso-private',   # local: claude/eso-private/
        SCRIPT_DIR.parent / 'eso-private',           # VPS layout fallback
        SCRIPT_DIR,                                  # same dir (VPS /opt/eso-dashboard/)
    ] if (d / 'fetch.py').exists()),
    SCRIPT_DIR,
)
sys.path.insert(0, str(_PRIVATE_DIR))

from playwright.sync_api import sync_playwright

ESO_MAIN = 'https://www.eso.bg/index.php?lang=bg'
GEN_URL  = 'https://www.eso.bg/api/rabota_na_EEC_json.php?tovar'
FLOW_URL = 'https://www.eso.bg/api/scada_live_json_pure.php'


def log(msg):
    line = f"[{datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}] {msg}"
    print(line, flush=True)
    with open(LOG_FILE, 'a') as f:
        f.write(line + '\n')


def remote_lag_seconds() -> float:
    """Return how many seconds ago the latest remote data point was recorded."""
    try:
        r = subprocess.run(
            ['git', 'fetch', 'origin', 'data'],
            cwd=DATA_WORKTREE, capture_output=True, timeout=15,
        )
        r2 = subprocess.run(
            ['git', 'show', 'origin/data:data/latest.json'],
            cwd=DATA_WORKTREE, capture_output=True, text=True, timeout=10,
        )
        ts = json.loads(r2.stdout).get('timestamp_utc', '')
        dt = datetime.strptime(ts, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - dt).total_seconds()
    except Exception:
        return float('inf')   # treat as stale if anything fails


def fetch_via_browser(page):
    page.goto(ESO_MAIN, wait_until='load', timeout=30000)
    time.sleep(2)  # let ESO's JS execute and set session cookies
    gen_raw  = page.evaluate(f"""async () => (await fetch('{GEN_URL}')).text()""")
    flow_raw = page.evaluate(f"""async () => (await fetch('{FLOW_URL}')).text()""")
    if not gen_raw or not flow_raw:
        raise RuntimeError(f'Empty response from ESO API (gen={len(gen_raw or "")}, flow={len(flow_raw or "")})')
    return json.loads(gen_raw), json.loads(flow_raw)


def _merge_jsonl(path_a, text_b):
    """Return merged, deduped, sorted JSONL from file path_a and string text_b."""
    seen = {}
    for src in [path_a.read_text() if path_a.exists() else '', text_b]:
        for line in src.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
                seen[r['timestamp_utc']] = line
            except Exception:
                pass
    return '\n'.join(v for _, v in sorted(seen.items())) + '\n'


def _git_commit_and_push(worktree: Path, log_fn):
    """Commit staged data, rebase onto origin, push. On conflict: merge today's
    JSONL from both sides, reset to origin, re-apply, then push cleanly."""
    subprocess.run(['git', 'rebase', '--abort'], cwd=worktree, capture_output=True)
    subprocess.run(['git', 'add', 'data/'], cwd=worktree)
    if subprocess.run(['git', 'diff', '--cached', '--quiet'], cwd=worktree).returncode != 0:
        ts = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        subprocess.run(['git', 'commit', '-m', f'data: {ts}'], cwd=worktree, check=True)

    subprocess.run(['git', 'fetch', 'origin', 'data'], cwd=worktree, capture_output=True)

    # Check if we're ahead/behind origin
    behind = subprocess.run(
        ['git', 'rev-list', '--count', 'HEAD..origin/data'],
        cwd=worktree, capture_output=True, text=True,
    ).stdout.strip()
    ahead = subprocess.run(
        ['git', 'rev-list', '--count', 'origin/data..HEAD'],
        cwd=worktree, capture_output=True, text=True,
    ).stdout.strip()

    if behind == '0':
        # Clean fast-forward push
        push = subprocess.run(['git', 'push', 'origin', 'data'],
                              cwd=worktree, capture_output=True, text=True)
        if push.returncode == 0:
            log_fn(f'→ pushed {ts}')
        else:
            log_fn(f'push failed: {push.stderr[:200]}')
        return

    # Diverged: save our unique data, reset to origin, re-apply
    log_fn(f'diverged (ahead {ahead}, behind {behind}) — merging and resetting')
    data_dir = worktree / 'data'
    today = datetime.now(timezone.utc).strftime('%Y-%m-%d')

    # Save unique files from our side: today's JSONL + latest.json
    saved = {}
    for fname in [f'{today}.jsonl', 'today.jsonl', 'latest.json']:
        p = data_dir / fname
        if p.exists():
            saved[fname] = p.read_text()

    # Get today's JSONL from origin (may not exist yet)
    origin_today = subprocess.run(
        ['git', 'show', f'origin/data:data/{today}.jsonl'],
        cwd=worktree, capture_output=True, text=True,
    ).stdout

    subprocess.run(['git', 'reset', '--hard', 'origin/data'], cwd=worktree, check=True)

    # Re-apply merged today's data
    if today + '.jsonl' in saved:
        merged = _merge_jsonl(data_dir / f'{today}.jsonl', saved[today + '.jsonl'])
        (data_dir / f'{today}.jsonl').write_text(merged)
        (data_dir / 'today.jsonl').write_text(merged)
    if 'latest.json' in saved:
        # Keep whichever latest.json is newer
        try:
            our_ts = json.loads(saved['latest.json']).get('timestamp_utc', '')
            cur_ts = json.loads((data_dir / 'latest.json').read_text()).get('timestamp_utc', '') if (data_dir / 'latest.json').exists() else ''
            if our_ts > cur_ts:
                (data_dir / 'latest.json').write_text(saved['latest.json'])
        except Exception:
            pass

    subprocess.run(['git', 'add', 'data/'], cwd=worktree)
    if subprocess.run(['git', 'diff', '--cached', '--quiet'], cwd=worktree).returncode == 0:
        log_fn(f'→ pushed {ts} (no new data after merge)')
        subprocess.run(['git', 'push', 'origin', 'data'], cwd=worktree, capture_output=True)
        return

    subprocess.run(['git', 'commit', '-m', f'data: {ts}'], cwd=worktree, check=True)
    push = subprocess.run(['git', 'push', 'origin', 'data'],
                          cwd=worktree, capture_output=True, text=True)
    if push.returncode == 0:
        log_fn(f'→ pushed {ts}')
    else:
        log_fn(f'push failed after merge: {push.stderr[:200]}')


def run_once(page):
    import fetch as f

    # Always fetch and store locally — every 5-min snapshot is captured
    # regardless of whether the VPS is handling pushes.
    gen_data, flows = fetch_via_browser(page)

    def mock_fetch_json(url):
        if 'rabota_na_EEC' in url: return gen_data
        if 'scada_live'    in url: return flows
        raise RuntimeError(f'Unexpected URL in mock: {url}')

    orig_fetch = f.fetch_json
    f.fetch_json = mock_fetch_json
    try:
        record = f.build_record()
    finally:
        f.fetch_json = orig_fetch

    f.append_day_file(record)
    (DATA_DIR / 'latest.json').write_text(
        json.dumps(record, ensure_ascii=False, indent=2)
    )
    f.write_today_alias(record['date_bg'])
    f.write_index()

    now = datetime.now(timezone.utc)
    f.update_prices(now.year, now.month)

    months = sorted({p.stem[:7] for p in DATA_DIR.glob('20??-??-??.jsonl')})
    for ym in months:
        y, m = int(ym[:4]), int(ym[5:7])
        for cc in ('ro', 'gr'):
            f.update_neighbor_prices(cc, y, m)

    log(f"load {record['load_mw']} MW  gen {record['gen_total_mw']} MW  "
        f"net_import {record['net_import_mw']} MW")

    # Only push when the VPS is stale (backup mode).
    lag = remote_lag_seconds()
    if lag < BACKUP_THRESHOLD:
        log(f'VPS current (lag {int(lag)}s) — stored locally, skipping push')
        return

    log(f'VPS stale (lag {int(lag)}s) — pushing')

    for script in ['compute_records.py', 'update_records_history_jsonl.py', 'generate_battery_spread.py']:
        r = subprocess.run([sys.executable, str(SCRIPT_DIR / script)],
                           env=os.environ.copy(), capture_output=True, text=True)
        if r.returncode != 0:
            log(f'{script} stderr: {r.stderr[:300]}')

    _git_commit_and_push(DATA_WORKTREE, log)


def start_lightpanda():
    """Launch the Lightpanda CDP server and wait until it accepts connections."""
    log_fh = open(LIGHTPANDA_LOG, 'a')
    proc = subprocess.Popen(
        [str(LIGHTPANDA_BIN), 'serve', '--host', '127.0.0.1', '--port', str(LIGHTPANDA_PORT)],
        stdout=log_fh, stderr=log_fh,
    )
    for _ in range(50):
        if proc.poll() is not None:
            raise RuntimeError(f'lightpanda exited early (code {proc.returncode}), see {LIGHTPANDA_LOG}')
        try:
            with sync_playwright() as p:
                p.chromium.connect_over_cdp(f'http://127.0.0.1:{LIGHTPANDA_PORT}').close()
            break
        except Exception:
            time.sleep(0.2)
    else:
        proc.terminate()
        raise RuntimeError('lightpanda did not come up in time')
    return proc


def main():
    # Single-instance lock
    lock_fd = open(LOCK_FILE, 'w')
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print('Already running, exiting.')
        sys.exit(0)

    PID_FILE.write_text(str(os.getpid()))
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))

    log(f'Local poller starting (pid={os.getpid()}, interval={INTERVAL}s)')

    lp_proc = None
    try:
        while True:
            try:
                if lp_proc is None or lp_proc.poll() is not None:
                    log('starting lightpanda')
                    lp_proc = start_lightpanda()

                with sync_playwright() as p:
                    browser = p.chromium.connect_over_cdp(f'http://127.0.0.1:{LIGHTPANDA_PORT}')
                    page = browser.new_page()
                    page.goto(ESO_MAIN, wait_until='domcontentloaded', timeout=30000)

                    while lp_proc.poll() is None:
                        try:
                            run_once(page)
                        except Exception as e:
                            log(f'ERROR: {e}')
                            # On page-level errors, reload to recover session
                            try:
                                page.goto(ESO_MAIN, wait_until='domcontentloaded', timeout=30000)
                            except Exception as e2:
                                log(f'reload failed, restarting lightpanda: {e2}')
                                break
                        time.sleep(INTERVAL)
                    browser.close()
            except Exception as e:
                log(f'lightpanda session failed, restarting: {e}')
                if lp_proc is not None:
                    lp_proc.terminate()
                    lp_proc = None
                time.sleep(5)
    finally:
        if lp_proc is not None:
            lp_proc.terminate()


if __name__ == '__main__':
    main()
