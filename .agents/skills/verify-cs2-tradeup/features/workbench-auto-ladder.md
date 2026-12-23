# Workbench Auto-Ladder & Reverse Slot Ceilings

## Sub-features
- Target autocomplete & auto-ladder generation (`#lad-target-input`, `#lad-target-ext`, `#btn-lad-generate`).
- Decision-first card with Buy-vs-Craft badge (`建议直接买` vs `建议从上层自合`), exterior comparison pills, and one-click load (`#btn-lad-apply`).
- Reverse per-slot safe wear ceilings (`安全 ≤...`, `压线 ≤...`, `超标 ≤...`, `单槽难达标`) with live updates on wear edits and `#wb-outcomes-list` `.btn-lock-ext`.
- Outcomes sorted descending by `net_payout` (unpriced last).

## How to get to it (user POV)
1. Open `http://127.0.0.1:<port>/`.
2. Click sidebar `配方工作台`.
3. Type a target (e.g. `水栽竹` or `M4A1 消音版 | 紧迫危机`), optionally pick an exterior, click `生成最优方案`, then click `一键载入此方案 →`.

## Driving it with verify_smoke / browser
- API check: `verify_smoke.py --mode full` verifies `auto-ladder` (`水栽竹`, `紧迫危机`), `reverse-ceilings` (2-layer Vertigo `0.07008`, `0.0629`, safe `0.06289`), and `evaluate` descending sort.
- Browser check: verify `#lad-result-box` shows plain Chinese verdict with no jargon (`帕累托/仿射/贝尔曼/τ/下凸包络`), switching `.lad-alt-btn` updates active KPIs, `#btn-lad-apply` populates `#wb-slots-list` with `.wear-cap-tag`, and editing a slot wear triggers live re-evaluation.

## Gotchas
- Aggregate floor quotes set `needs_float_lock=True`; exact listing floats are locked later inside `采购清单`.
- `is_carried=true` on Layer 2+ slot #1 forces backend to recompute exact `Fraction` wear from Layer 1 rather than trusting stale UI text.
- Never display `¥-` double negative signs in `decision_headline`.
- Keep shared color maps (`EXT_HEX_MAP`) declared near top of `app.js` — `node --check` does not catch `const` TDZ errors on initial load.
