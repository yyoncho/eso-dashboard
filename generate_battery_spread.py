"""Generate battery_spread_daily.json for the battery_spread_4h.html page.

For every calendar day (BG local time), finds the best contiguous 4-hour
charge window (lowest-average price) and discharge window (highest-average
price) and reports the spread between them.

Data sources (SDAC takes priority over Ember when both exist):
  - SDAC local prices: eso-data/data/prices-YYYY-MM.json  (15-min, BG DA)
  - Ember hourly:      data/ember/european_wholesale_electricity_price_data_hourly.zip

Run standalone: python3 generate_battery_spread.py
"""

import csv
import glob
import io
import json
import os
import zipfile
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

# DATA_DIR is set by local_poller.py; fall back to sibling eso-data/ directory
_DATA_DIR  = Path(os.environ.get('DATA_DIR') or Path(__file__).parent.parent / 'eso-data' / 'data')
_REPO_ROOT = Path(__file__).parent.parent  # entso-e/ on dev, /opt on VPS (unused on VPS)

SDAC_GLOB  = str(_DATA_DIR / 'prices-20[0-9][0-9]-[0-9][0-9].json')
EMBER_ZIP  = str(_REPO_ROOT / 'data' / 'ember' / 'european_wholesale_electricity_price_data_hourly.zip')
OUT_PATH   = str(_DATA_DIR / 'battery_spread_daily.json')

BG_TZ    = ZoneInfo('Europe/Sofia')
WINDOW_H = 4


def best_window(prices, window, pick_max):
    best = None
    for i in range(len(prices) - window + 1):
        avg = sum(prices[i:i + window]) / window
        if best is None or (avg > best if pick_max else avg < best):
            best = avg
    return best


def load_sdac():
    """Return {date -> [hourly prices sorted 00..23]} from SDAC 15-min files.

    Groups 15-min slots by Sofia calendar date, then averages within each
    hour to produce one price per hour (consistent with Ember hourly data).
    """
    # slot_sums[date][hour] = (sum, count)
    slot_sums = defaultdict(lambda: defaultdict(lambda: [0.0, 0]))

    for path in glob.glob(SDAC_GLOB):
        d = json.load(open(path))
        for ts, pr in zip(d['unix_seconds'], d['price']):
            if pr is None:
                continue
            dt_local = datetime.fromtimestamp(ts, tz=BG_TZ)
            date = dt_local.strftime('%Y-%m-%d')
            h = dt_local.hour
            slot_sums[date][h][0] += pr
            slot_sums[date][h][1] += 1

    day_hours = {}
    for date, hours in slot_sums.items():
        hourly = []
        for h in range(24):
            if h in hours and hours[h][1]:
                hourly.append(hours[h][0] / hours[h][1])
        if hourly:
            day_hours[date] = hourly
    return day_hours


def load_ember():
    """Return {date -> [prices in local-time order]} from Ember hourly CSV."""
    day_hours = {}
    try:
        z = zipfile.ZipFile(EMBER_ZIP)
    except FileNotFoundError:
        return day_hours
    with z.open('Bulgaria.csv') as f:
        for row in csv.DictReader(io.TextIOWrapper(f, encoding='utf-8')):
            p = row['Price (EUR/MWhe)'].strip()
            if not p:
                continue
            dt_utc = datetime.strptime(row['Datetime (UTC)'], '%Y-%m-%d %H:%M:%S').replace(tzinfo=timezone.utc)
            dt_local = dt_utc.astimezone(BG_TZ)
            date = dt_local.strftime('%Y-%m-%d')
            day_hours.setdefault(date, []).append((dt_local, float(p)))
    return {d: [p for _, p in sorted(v)] for d, v in day_hours.items()}


def main():
    sdac  = load_sdac()
    ember = load_ember()

    # Merge: SDAC wins when available
    all_days = {**ember, **sdac}

    days, charge_arr, discharge_arr, spread_arr, source_arr = [], [], [], [], []
    skipped = 0

    for date in sorted(all_days.keys()):
        prices = all_days[date]
        if len(prices) < WINDOW_H:
            skipped += 1
            continue

        charge    = best_window(prices, WINDOW_H, pick_max=False)
        discharge = best_window(prices, WINDOW_H, pick_max=True)

        days.append(date)
        charge_arr.append(round(charge, 2))
        discharge_arr.append(round(discharge, 2))
        spread_arr.append(round(discharge - charge, 2))
        source_arr.append('sdac' if date in sdac else 'ember')

    sdac_days  = sum(1 for s in source_arr if s == 'sdac')
    ember_days = sum(1 for s in source_arr if s == 'ember')

    out = {
        'days':         days,
        'charge':       charge_arr,
        'discharge':    discharge_arr,
        'spread':       spread_arr,
        'source':       source_arr,
        'window_hours': WINDOW_H,
    }
    with open(OUT_PATH, 'w') as fh:
        json.dump(out, fh, ensure_ascii=False, separators=(',', ':'))

    print(f'Days: {len(days)} ({days[0]} .. {days[-1]}), skipped {skipped}')
    print(f'  SDAC: {sdac_days} days, Ember: {ember_days} days')
    print(f'Avg spread: {sum(spread_arr) / len(spread_arr):.2f} EUR/MWh')
    print(f'Latest 7 days: {list(zip(days[-7:], spread_arr[-7:], source_arr[-7:]))}')
    print(f'Saved to {OUT_PATH}')


if __name__ == '__main__':
    main()
