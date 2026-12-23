# Opportunity Scanner & Dark Mode

## Sub-features
- Dark theme toggle (`#btn-toggle-theme` -> `body.theme-dark`, `color-scheme: dark`, `#2563eb` primary buttons).
- Exterior filter dropdown (`#bs-target-ext`) synced with swatch colors (`#347439` / `#3e8b48` / `#f1ad48` / `#b76254` / `#99363c`).
- Full-catalog scan (`#btn-run-backward`) and full-inventory diagnosis (`#btn-run-forward`).

## How to get to it (user POV)
1. Click `◐ 暗黑` in the bottom-left sidebar.
2. Click `机会榜与诊断`.
3. Select an exterior and click `⚡ 扫描全库机会`.

## Driving it with verify_smoke / browser
- Verify `0` glaring white `.primary-btn` buttons in dark mode (`#2563eb` blue background).
- Verify `#bs-target-ext` text color matches selected exterior hex.
- Verify `#bs-target-input` placeholder is unclipped and table causes `0` horizontal overflow at `1440x900`.

## Gotchas
- Dark mode `--primary` must not revert to `#fafafa`, which turns every `采纳` row button into a white glare block.
