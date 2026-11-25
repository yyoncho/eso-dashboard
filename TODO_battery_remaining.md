# Planned feature: battery "remaining to charge/discharge" status

Not implemented yet. Notes below so this can be picked up later without
re-deriving the design.

## What was asked

Add a battery status indicator showing how much charging/discharging
capacity remains for the day, with a `?` info button (same pattern as the
existing `.info-btn` / `.info-dropdown` elsewhere on the page) explaining
that this is a **calculated estimate**, not a measured state-of-charge.

## Why it's not a simple SoC gauge

There's no real state-of-charge (SoC) reading anywhere in the data — only
instantaneous charge/discharge power (`ССЕЕ_mw`, `batt_charge_mw`,
`batt_discharge_mw`). Showing "remaining %" would require assuming a total
installed energy capacity (GWh) for the whole BESS fleet, which isn't
recorded anywhere in this codebase. Fabricating that number for a
dashboard that's cited by officials (see `feedback` memory
`project_dashboard_production.md`) was ruled out.

## Chosen approach: behavior-based, not nameplate-based

User's direction: derive "how much is left" from **observed historical
daily behavior**, not an assumed nameplate capacity.

`records.json` already tracks the highest observed single-day charge and
discharge energy as ongoing records:

```json
"chg_gwh_day": { "val": 15.4, "date": "2026-08-12", "unit": "GWh" },
"dis_gwh_day": { "val": 14.9, "date": "2026-08-03", "unit": "GWh" }
```

These are genuinely observed maxima (computed by `compute_records.py` on
the VPS from real SCADA data), so using them as the reference "full day"
amount is defensible — it's explicitly "the most this fleet has ever
charged/discharged in one day," not a guessed nameplate figure.

**Remaining to charge today** = `max(0, chg_gwh_day.val − chgGwh_today)`
**Remaining to discharge today** = `max(0, dis_gwh_day.val − disGwh_today)`

Where `chgGwh_today` / `disGwh_today` are today's cumulative charge/
discharge energy so far — already computed in `updateRecordAlerts()`
(`index.html`, search for `chgGwh` / `disGwh` accumulators over `binned`).

## Implementation plan

1. **JS**: in `updateRecordAlerts(allRecords, binned, dateStr)` (already
   has both `chgGwh`/`disGwh` for today AND `_rec` — the loaded
   `records.json` — in scope, after `loadRecords()` resolves), compute:
   ```js
   const remChg = _rec.chg_gwh_day ? Math.max(0, _rec.chg_gwh_day.val - chgGwh) : null;
   const remDis = _rec.dis_gwh_day ? Math.max(0, _rec.dis_gwh_day.val - disGwh) : null;
   ```
   Write into two new DOM elements (see below). Guard for `_rec` not yet
   loaded on the very first `refresh()` call (function already returns
   early if `!_rec`).

2. **HTML**: add a new row inside the existing `#batt-daily-box` section
   (`index.html`, right after the "Разр./Зар." / "Δ Арбитраж" row, before
   its closing `</div>`), styled like the existing `.balance-item` pairs:
   ```html
   <div style="display:grid;grid-template-columns:1fr 1fr;gap:6px;margin-top:6px;">
     <div class="balance-item">
       <div class="balance-label">Остава за зареждане <button class="info-btn" onclick="document.getElementById('batt-rem-info').classList.toggle('open')" title="Информация">?</button></div>
       <div class="balance-val neutral" id="b-batt-rem-chg">—</div>
       <div class="stat-unit">GWh</div>
     </div>
     <div class="balance-item">
       <div class="balance-label">Остава за разреждане</div>
       <div class="balance-val neutral" id="b-batt-rem-dis">—</div>
       <div class="stat-unit">GWh</div>
     </div>
   </div>
   <div id="batt-rem-info" class="info-dropdown">
     Изчислено спрямо най-високия наблюдаван дневен рекорд за зареждане/
     разреждане на батерийната система (не е директно измерено ниво на
     заряд). Остатък = рекорд за деня − заредено/разредено до момента.
     Реалният оставащ капацитет може да варира според поведението на
     оператора и мрежовите условия.
   </div>
   ```

3. **i18n**: add English strings for the two new labels and the tooltip
   text to `i18n.js`, following the existing substring-matching convention
   (see other entries near `Разр./Зар.` / `Δ Арбитраж`).

4. **Test**: verify on localhost with both languages, a day with partial
   charge/discharge (remaining > 0) and a day that already exceeded the
   prior record (remaining should clamp to 0, not go negative).

5. **Deploy**: staging only per current standing instruction (see memory
   `feedback_staging_only_deploy.md`) — do not push to production until
   told to resume normal deploys.

## Open question for later

Records reset/update over time (a new record day replaces the reference
value), so "remaining" will shrink over time as new records are set — this
is expected and consistent with "based on the highest observed behavior,"
but worth calling out again when this is actually built in case the
behavior feels surprising in practice.
