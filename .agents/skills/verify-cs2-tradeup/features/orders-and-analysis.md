# Orders Layout & Collapsible Decision Analysis

## Sub-features
- `采购清单与关注` vertical stack (`#ord-detail-grid.stack-col`) placing `冻结产物与动态推荐出售平台` below `已购单件精确磨损槽位` at full width with `.td-wrap`.
- Shared collapsible `<details class="analysis-drawer">` (`#wb-analysis-details`, `#ord-analysis-details`) backed by `loadAnalysisInto()`.
- Removed standalone `深度决策分析` nav item and `#view-analysis`.

## How to get to it (user POV)
1. In `配方工作台`, expand `▸ 决策分析` at the bottom.
2. In `采购清单与关注`, select any adopted order to inspect stacked detail tables and expand its `▸ 决策分析` drawer.

## Driving it with verify_smoke / browser
- API check: `verify_smoke.py --mode full` asserts `GET /api/planner/recipe-analysis` returns 5 rows in `sourcing.rows`.
- Browser check: verify all 3 tables inside `<details>` populate cleanly (no empty `sourcing` tbody, no literal `¥—`), disclosure arrow sits directly beside `决策分析`, and `scrollWidth <= clientWidth`.

## Gotchas
- Backend field is `sourcing.rows` (`label`, `allocation`), NOT legacy `sourcing.comparison`.
- Fresh/empty `purchase_orders` shows the empty state; adopt a disposable order only in an isolated temp DB copy, never in live `forge.db`.
