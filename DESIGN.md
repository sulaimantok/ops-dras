# ops-dras - Style Reference

Direction: a calm control desk for OpenStack disaster recovery. Keep the interface dark slate and blue, reserve color for status and action, always show full volume names, and name the volume at risk before any destructive action. Dark-only is deliberate because operators use this console during incidents and maintenance windows with no marketing content.

Dial: ENERGY 1 / RHYTHM 1 / MOTION 1

## Tokens - Colors

All ratios are computed with WCAG 2.x luminance against the adjacent surface. Normal text must stay at 4.5:1 or higher; interactive borders and status outlines at 3.0:1 or higher.

| Role | Token | Value | Use | Verified contrast |
| --- | --- | --- | --- | --- |
| Page background | `--bg` | `#0f1420` | Body canvas, form inputs | Base surface |
| Panel surface | `--panel` | `#161d2e` | Topbar, tables, plan panel, cards | Base surface |
| Raised surface | `--raised` | `#1d2540` | Selected row, hover fill, disabled button, neutral badge | Base surface |
| Divider line | `--line` | `#2a3350` | Structural borders and table rules (not input boundaries) | Structural only |
| Control border | `--control` | `#6d789c` | Enabled buttons, inputs, selects, radio/tab focus neighbors | 4.22 on `--bg`, 3.86 on `--panel`, 3.46 on `--raised` |
| Primary text | `--text` | `#e6e9f2` | Headings, body copy, names, values | 15.16 on `--bg`, 13.85 on `--panel`, 12.44 on `--raised` |
| Muted text | `--muted` | `#a3abc2` | Metadata, table headers, placeholders, disabled text | 8.03 on `--bg`, 7.33 on `--panel`, 6.59 on `--raised` |
| Primary action | `--action` | `#3a66e0` | Primary button fill (one main action per surface) | 5.05 with `#ffffff` |
| Primary hover | `--action-hover` | `#3159c9` | Primary button hover fill | 6.17 with `#ffffff` |
| Link and focus | `--link` | `#8fabff` | Links, active tab/nav underline, focus ring | 8.27 on `--bg`, 7.55 on `--panel`, 6.78 on `--raised` |
| Success text/icon | `--ok` | `#3fd39c` | Available, succeeded | 9.65 on `--bg`, 8.81 on `--panel`, 7.81 on `--ok-bg` |
| Success fill | `--ok-bg` | `#152b29` | Success banner and badge background | Paired with `--ok` |
| Success border | `--ok-line` | `#2b8a67` | Success notice border | 4.32 on `--bg`, 3.95 on `--panel` |
| Warning text/icon | `--wait` | `#efb949` | Not checked, in progress, attention | 10.26 on `--bg`, 9.37 on `--panel`, 8.57 on `--wait-bg` |
| Warning fill | `--wait-bg` | `#29241f` | Warning notice and badge background | Paired with `--wait` |
| Warning border | `--wait-line` | `#91743a` | Warning notice border | 4.17 on `--bg`, 3.81 on `--panel`, 3.49 on `--wait-bg` |
| Danger text/icon | `--bad` | `#ff8c9b` | Failed, not found, overwrite heading | 8.30 on `--bg`, 7.59 on `--panel`, 7.24 on `--bad-bg` |
| Danger fill | `--bad-fill` | `#c9354b` | Destructive confirm button fill | 5.13 with `#ffffff` |
| Danger hover | `--bad-fill-hover` | `#b02b3f` | Destructive button hover fill | 6.44 with `#ffffff` |
| Danger surface | `--bad-bg` | `#2d1c29` | Overwrite warning box, error notice, error badge | Paired with `--bad` |
| Danger border | `--bad-line` | `#b84b60` | Overwrite warning box and error notice border | 3.69 on `--bg`, 3.37 on `--panel`, 3.22 on `--bad-bg` |
| Info fill | `--info-bg` | `#18243f` | Info notice, in-use/auth/stage badge background | 6.92 with `--link` |
| Info border | `--info-line` | `#5c7fd6` | Info notice border | 4.79 on `--bg`, 4.37 on `--panel` |

Compatibility aliases `--panel-2`, `--border`, `--accent`, `--accent-2`, `--danger`, and `--warn` point to the canonical tokens above so untouched pages inherit fixed contrast automatically.

## Tokens - Typography

- Sans stack: `-apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif` (system fonts keep the console self-contained on air-gapped networks with zero layout shift).
- Numeric figures: `font-variant-numeric: tabular-nums` on `body` so timestamps, sizes, and counts align vertically.
- Mono stack: `ui-monospace, SFMono-Regular, Menlo, monospace` for volume IDs, backup IDs, URLs, and technical error details (`overflow-wrap: anywhere`).

| Element | Size / Line height | Weight | Color |
| --- | --- | --- | --- |
| `h1` | `26px / 1.2` | `700` | `--text` |
| `h2` | `17px / 1.3` | `600` | `--text` |
| Body | `15px / 1.5` | `400` | `--text` |
| Labels and buttons | `14px / 1.2` | `600` | `--text` (or `#ffffff` on filled buttons) |
| Meta, hints, table headers, code | `13px / 1.4` | `400` (headers `600`) | `--muted` (`--text` for values) |

All timestamps render in UTC through the shared Jinja filter `fmt_utc`: `DD Mon HH:MM UTC` for the current UTC year (for example `21 Dec 23:15 UTC`) and `DD Mon YYYY HH:MM UTC` for any other year (for example `21 Dec 2025 23:15 UTC`). Elapsed durations use `fmt_duration`.

## Tokens - Spacing & Shapes

- Spacing scale: `--s1: 4px`, `--s2: 8px`, `--s3: 12px`, `--s4: 16px`, `--s6: 24px`, `--s8: 32px`.
- Radii: `--r: 6px` (buttons, inputs, selects, notices, overwrite box), `--r-panel: 8px` (panels, tables, cards).
- Borders replace shadows: use `1px solid var(--line)` for structure and `1px solid var(--control)` for interactive boundaries. Do not use backdrop blur or glowing shadows.
- Motion: hover/press feedback only under `@media (prefers-reduced-motion: no-preference)` (`120ms ease` background/border color on `.btn`, `translateY(1px)` on `:active`). No page-load fades, bounces, or looping pulses.

## Components

Reusable Jinja macros live in `app/templates/macros/ui.html`.

- **Button (`ui.button`)**: `variant` is `primary`, `secondary`, or `danger`. Secondary buttons are transparent with a `--control` border. Disabled buttons use `--raised` fill, `--line` border, `--muted` text, and `cursor: not-allowed`. Minimum height is `36px` on desktop and `44px` on viewports `<= 760px`.
- **Status (`ui.status`)**: inline text plus an optional 15px stroke SVG (`check`, `warn`, or `cross`, `aria-hidden="true"`). Tones are `ok`, `wait`, `bad`, and `muted`. Always communicate status in words, never color alone.
- **Fields (`ui.field`, `ui.select_field`)**: visible `<label for="...">` above every input and select. Border is `--control`. Placeholder text uses `--muted` at `opacity: 1`. On `<= 760px`, font size is `16px` and min-height is `44px` to avoid iOS zoom and undersized tap targets.
- **Notice (`ui.notice`)**: bordered message box for cluster warnings, errors, info, and success. Errors default to `role="alert"` and `aria-live="assertive"`; other tones default to `role="status"` and `aria-live="polite"`. Flash messages in `base.html` follow the same live-region rule.
- **Empty state (`ui.empty_state`)**: plain dashed `--control` or `--line` container stating why the view is empty and offering the single next action (for example `Clear filters` or `Go to Back up`).
- **Tabs (`.tabs`)**: real `<a href="...">` links for server-routed views so tabs work without JavaScript; active tab carries `aria-current="page"` and a `2px solid var(--link)` bottom bar.
- **Overwrite warning (`.lose`)**: `--bad-bg` fill and `--bad-line` border. Names the target volume and cluster, lists size, full volume ID, and last backup recorded in ops-dras, and requires typing the volume name (or volume ID when unnamed or duplicated) before enabling the `danger` submit button.
- **Tables (`.protection-table`, `.tasks-table`)**: full volume names wrap via `overflow-wrap: anywhere`. On `<= 760px`, rows collapse into a 2-column CSS grid with no horizontal scroll. Use `.col-action` rather than `:last-child` so read-only roles keep clean alignment.
- **Task rows and progress steps (`.att`, `.task-row`, `.steps`)**: grouped panels for `Needs attention` and `In progress`. Progress uses semantic `<ol class="steps">` rendered only from real worker stages (`aria-current="step"` on the active stage). On `<= 760px`, steps stack vertically with a 3px left rule and action buttons move below the text. Live refresh status sits in `#tasks-live-status` without `role` or `aria-live` so 4-second clock ticks do not spam screen readers; refresh failures and session expiry announce through `role="alert"` without recreating an identical visible notice.

## Layout

- Container max width: `1240px`, centered with `28px` horizontal padding (`16px` on `<= 760px`).
- Header: `56px` min-height bar on `--panel`. Active nav link has `aria-current="page"` and a `2px solid var(--link)` bottom underline. At `<= 760px` with JavaScript enabled, links collapse behind a labeled `Menu` button (`aria-expanded`, `Escape` closes and returns focus).
- Protection Restore tab: two-column grid `minmax(0, 1fr) 400px` with a sticky Restore plan panel. Below `1020px`, an active Restore plan moves first (`order: -1`); an empty Restore plan (`.plan-empty`) stays below the list so it never pushes backups down the screen. Read-only viewers see a single full-width list.
- Protection Back up tab: row `Queue backup` buttons use the `secondary` variant so no row competes as the sole primary action.
- Zero horizontal overflow down to `320px`, including unbroken 60+ character volume names.

## Do's and Don'ts

- **Do** use `DESIGN.md` tokens and `app/templates/macros/ui.html` instead of adding inline styles or duplicate hex colors.
- **Do** pair every color status with text and use inline 15px icons only for key outcomes (`Available`, `Not checked`, `Failed`, `Not found`).
- **Do** keep `:focus-visible` outlines (`2px solid var(--link)`, `offset: 2px`) visible on every interactive element.
- **Do** display full volume names without ellipsis truncation in Protection tables and confirmation panels.
- **Do** use server-validated `POST` forms with CSRF tokens for mutations and `GET` links/forms for tabs, filters, and No-JS lookups (never put `csrf_token` in a `GET` form).
- **Don't** add React, Tailwind, charting libraries, external fonts, external icon packs, light theme toggles, or decorative animations.
- **Don't** add pill-badge clutter, eyebrow labels like `01 / Create`, or placeholder columns that repeat the same string on every row.
- **Don't** hide destructive confirmation failures silently or leave a blank volume picker when a destination cluster fails to respond.

## Agent Prompt Guide

Read `DESIGN.md` before changing any template or stylesheet. Reuse tokens from `:root` in `app/static/css/style.css` and macros from `app/templates/macros/ui.html`. Keep layouts calm and content-driven, verify every new color pairing meets 4.5:1 (text) or 3.0:1 (non-text boundary), keep timestamps in `fmt_utc`, and confirm zero horizontal overflow at `1440px`, `390px`, and `320px`.

## Open questions

- Dashboard (`dashboard.html`), Volumes (`volumes.html`), Clusters (`clusters.html`), Admin (`admin.html`), and Login (`login.html`) currently inherit the updated tokens, UTC timestamps, active nav marker, and live flash regions while keeping their earlier layouts. Protection and Tasks now follow `DESIGN.md` and `app/templates/macros/ui.html`.
- Legacy `.badge-*` classes remain in `style.css` mapped to the verified token palette until Volumes and Dashboard transition to `ui.status`.
- Cluster form label wiring (`for`/`id`) and Login button/username polish remain tracked from the UI evaluation for a subsequent wave.
