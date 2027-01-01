# ops-dras - Style Reference

Direction: Cobalt & Steel Slate operations console for OpenStack disaster recovery. A dark Steel Slate navigation rail (`#0f172a`) anchors a calm light workspace (`#f4f6f9` / `#ffffff`) with Cobalt (`#1d4ed8`) for primary actions, Sky Blue (`#38bdf8` / `#60a5fa`) for dark route and topology accents, amber (`#f59e0b` / `#ffc571`) for `Result unknown` and attention counts, and thin emerald (`#047857`) reserved strictly for final passing states (`Succeeded`, `Available`, passing preflight or connection tests). Always show full volume names and name the volume at risk before any destructive action.

Dial: ENERGY 1 / RHYTHM 1 / MOTION 1

## Brand Mark - Twin-Node Relay

The Twin-Node Relay mark represents two OpenStack volume/cluster nodes linked by a directional bridge arrow.

- **On dark backgrounds** (sidebar header, login header, favicon badge): `#60a5fa` left node, `#38bdf8` right node, `#f8fafc` bridge arrow.
- **On light backgrounds** (mobile topbar brand): `#1d4ed8` left node, `#0284c7` right node, `#0f172a` bridge arrow.
- **Assets**: `app/static/images/favicon.svg` (linked in `base.html`) and `docs/images/logo.svg` (single-file adaptive SVG using `@media (prefers-color-scheme: dark)` so light mode shows `#1d4ed8` / `#0284c7` with `#334155` badge outline and dark mode switches to `#f8fafc` / `#38bdf8` with `#64748b` badge outline).

## Tokens - Colors

All ratios are computed with WCAG 2.x luminance against the adjacent surface. Normal text must stay at 4.5:1 or higher; interactive borders and status outlines at 3.0:1 or higher.

### Light Workspace Surfaces

| Role | Token | Value | Use | Verified contrast |
| --- | --- | --- | --- | --- |
| Workspace canvas | `--bg` | `#f4f6f9` | Body background | Base surface |
| Panel surface | `--panel` | `#ffffff` | Cards, tables, topbar, inputs, plan panel | Base surface |
| Raised surface | `--raised` | `#eef2f6` | Table headers, hover fills, disabled buttons, neutral chips | Base surface |
| Divider line | `--line` | `#dbe2ea` | Structural borders and table rules | Structural only |
| Control border | `--control` | `#64748b` | Enabled buttons, inputs, selects, dashed empty states | 4.40 on `--bg`, 4.76 on `--panel` |
| Primary text | `--text` | `#0f172a` | Headings, body copy, names, values | 16.49 on `--bg` |
| Muted text | `--muted` | `#475569` | Metadata, table headers, placeholders, disabled text | 7.00 on `--bg`, 7.58 on `--panel` |
| Primary action | `--action` | `#1d4ed8` | Primary button fill (one main action per surface) | 6.70 with `#ffffff` |
| Primary hover | `--action-hover` | `#1e40af` | Primary button hover fill | 8.72 with `#ffffff` |
| Soft cobalt tint | `--action-soft` / `--action-soft-2` | `#eff6ff` / `#dbeafe` | Selected row tint and info background | 8.01 with `--info` |
| Link | `--link` | `#1d4ed8` | Inline links | 6.19 on `--bg` |
| Focus ring | `--focus` | `#2563eb` | `:focus-visible` outline on light surfaces | 5.17 on `#ffffff` |

### Steel Slate Sidebar

| Role | Token | Value | Use | Verified contrast |
| --- | --- | --- | --- | --- |
| Sidebar surface | `--navy` | `#0f172a` | Fixed left navigation rail, login card header | Base surface |
| Hover surface | `--navy-hover` | `#162238` | Nav item hover fill | Paired with `#cbd5e1` / `#ffffff` |
| Active surface | `--navy-active` | `#1e3a5f` | Current nav item fill | 10.02 with `--navy-accent` |
| Default text | `--navy-text` | `#cbd5e1` | Nav item text and icons | 12.02 on `--navy` |
| Muted text | `--navy-muted` | `#94a3b8` | Group labels, subtitle, user role | 6.96 on `--navy`, 6.20 on `--navy-hover` |
| Active text | `--navy-accent` | `#e0f2fe` | Active nav item text and icon | 10.02 on `--navy-active` |
| Active bar | `--navy-bar` | `#38bdf8` | 3px left indicator bar on active nav item | Focus/accent signal |
| Attention badge | `--badge-amber-bg` / `--badge-amber-ink` | `#f59e0b` / `#0b1220` | Sidebar `attention_count` badge when > 0 | 8.72 |
| Dark focus ring | `--focus-dark` | `#7dd3fc` | `:focus-visible` outline inside sidebar and dark cards | High contrast on `#0f172a` |

### Semantic Status Colors

| Role | Token | Value | Use | Verified contrast |
| --- | --- | --- | --- | --- |
| Success text/icon | `--ok` | `#047857` | `Succeeded`, `Available`, passing checks only | 5.21 on `--ok-bg`, 5.48 on `--panel` |
| Success fill/line | `--ok-bg` / `--ok-line` | `#ecfdf5` / `#059669` | Success notices, pills, passing connection tests | 3.77 border on `--panel` |
| Warning text/icon | `--wait` | `#92400e` | `Result unknown`, `Not checked`, attention | 6.84 on `--wait-bg`, 7.09 on `--panel` |
| Warning fill/line | `--wait-bg` / `--wait-line` | `#fffbeb` / `#d97706` | Warning notices and badges | 3.07 border on `--wait-bg` |
| Danger text/icon | `--bad` | `#b91c1c` | `Failed`, `Not found`, overwrite warning | 5.91 on `--bad-bg`, 6.47 on `--panel` |
| Danger fill/hover | `--bad-fill` / `--bad-fill-hover` | `#b91c1c` / `#991b1b` | Destructive confirm buttons | 6.47 with `#ffffff` |
| Danger fill/line | `--bad-bg` / `--bad-line` | `#fef2f2` / `#dc2626` | Overwrite box, error notices | 4.41 border on `--bad-bg` |
| Info text/fill/line | `--info` / `--info-bg` / `--info-line` | `#1e40af` / `#eff6ff` / `#2563eb` | `Importing`, `in-use`, roles, auth pills | 8.01 text on `--info-bg` |

### Dark Card & Topology Tokens (Reserved for Phases 2-3)

| Token | Value | Use |
| --- | --- | --- |
| `--topo-bg` | `#0b1220` | Dark topology canvas |
| `--topo-panel` | `#111b2e` | Dark route/incident card panel |
| `--topo-grid` | `#1e293b` | Dark diagram grid lines |
| `--topo-line` | `#243247` | Dark card dividers |
| `--topo-ink` / `--topo-muted` | `#f1f5f9` / `#94a3b8` | Dark card primary/secondary text |
| `--topo-accent` / `--topo-blue` / `--topo-tab-ink` | `#38bdf8` / `#60a5fa` / `#7dd3fc` | Sky blue CTA (`#0b1220` text), active links, focus |
| `--topo-amber` / `--topo-amber-line` | `#ffc571` / `#f59e0b` | `Result unknown` on dark surfaces |

Compatibility aliases (`--panel-2`, `--border`, `--accent`, `--accent-2`, `--danger`, `--warn`, `--paper`, `--ink`) map to the canonical tokens above.

## Tokens - Typography

- **Sans stack**: self-hosted unmodified **IBM Plex Sans Var** (`@ibm/plex-sans-variable@0.2.0`, Version 3.000, `app/static/fonts/ibm-plex-sans.woff2`, `wght 100..700`, `wdth 85..100`, 891 glyphs, SIL OFL 1.1 in `third_party_licenses/ibm-plex-sans-OFL.txt`, SHA-256 and provenance in `THIRD_PARTY_NOTICES`) with system fallback `-apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif`. Zero external CDN requests; safe for air-gapped networks.
- **Numeric figures**: `font-variant-numeric: tabular-nums` on `body` so timestamps, sizes, and counts align vertically.
- **Mono stack**: `ui-monospace, SFMono-Regular, Menlo, monospace` for UUIDs, volume/backup IDs, URLs, and UTC readouts (`overflow-wrap: anywhere`).

| Element | Size / Line height | Weight | Color |
| --- | --- | --- | --- |
| `h1` | `26px / 1.2` | `700` | `--text` |
| `h2` | `17px / 1.3` | `600` | `--text` |
| Body | `15px / 1.5` | `400` | `--text` |
| Labels and buttons | `14px / 1.2` | `600` | `--text` (or `#ffffff` on filled buttons) |
| Meta, hints, table headers, code | `13px / 1.4` | `400` (headers `600`) | `--muted` (`--text` for values) |

All timestamps render in UTC through the shared Jinja filter `fmt_utc`. Elapsed durations use `fmt_duration`.

## Tokens - Spacing & Shapes

- Spacing scale: `--s1: 4px`, `--s2: 8px`, `--s3: 12px`, `--s4: 16px`, `--s5: 20px`, `--s6: 24px`, `--s8: 32px`.
- Radii: `--r: 6px` (buttons, inputs, selects, notices, overwrite box), `--r-panel: 10px` (panels, cards, tables).
- Borders replace shadows: use `1px solid var(--line)` for structure and `1px solid var(--control)` for interactive boundaries. Only the mobile slide-out drawer carries an elevation shadow.
- Motion: hover/press feedback and drawer slide only under `@media (prefers-reduced-motion: no-preference)`. All transitions disable under `prefers-reduced-motion: reduce`.

## Components

Reusable Jinja macros live in `app/templates/macros/ui.html`:

- **Button (`ui.button`)**: `primary` (Cobalt), `secondary` (white with `--control` border), `danger` (`#b91c1c`). Min height `36px` desktop, `44px` on `<= 760px`.
- **Status (`ui.status`)**: inline text + optional 15px stroke SVG (`check`, `warn`, `cross`). Tones: `ok`, `wait`, `bad`, `info`, `muted`. Pass `pill=True` for compact bordered status/role/auth pills.
- **Fields (`ui.field`, `ui.select_field`)**: visible `<label for="...">` above every input and select. On `<= 760px`, font size is `16px` and min-height is `44px`.
- **Notice (`ui.notice`)**: bordered alert/status box. Errors default to `role="alert"` / `aria-live="assertive"`; other tones default to `role="status"` / `aria-live="polite"`.
- **Empty state (`ui.empty_state`)**: dashed `--control` box explaining why the view is empty with one next action.
- **Tabs (`.tabs`)**: real `<a href="...">` links with `aria-current="page"` and `2px solid var(--action)` bottom bar.
- **Overwrite warning (`.lose`)**: `--bad-bg` fill and `--bad-line` border, requiring exact volume name/ID confirmation.

## Layout & Navigation Shell

- Desktop (`>= 1080px`): two-column grid `248px minmax(0, 1fr)` with sticky `#0f172a` sidebar and `#f4f6f9` workspace (`max-width: 1220px` inner container).
- Sidebar navigation groups (existing live routes only):
  - **Overview**: Dashboard (`/dashboard`), Volume Inventory (`/volumes`)
  - **Protection**: Backup & Recovery (`/protection`), Backup Policies (`/backup-policies`)
  - **Disaster Recovery**: DR Topology (`/topology`), Tasks (`/backups`) with amber `attention_count` badge when `> 0`
  - **System**: Clusters (`/clusters`), Administration (`/admin`, admin only)
  - Footer: signed-in user summary + role + Log out (`/logout`)
- Tablet and Mobile (`<= 1079px`): compact top bar with `Menu` button (`aria-expanded`, `aria-controls="sidebar-nav"`) and light-background Twin-Node Relay brand link. Slide-out drawer closes via `Close` button, backdrop click, or `Escape` (returning focus to `Menu`). Without JavaScript (`html:not(.js)`), the sidebar remains accessible stacked above content.
- Keep `href="/..." aria-current="page"` with no intervening attributes between `href` and `aria-current="page"`.
- Unauthenticated pages (`/login`) render without the sidebar using a centered card with a `#0f172a` Twin-Node Relay header.
- Zero horizontal overflow down to `320px`.

## Migration Status

- **Phase 1 (complete)**: Self-hosted IBM Plex Sans + OFL license, Twin-Node Relay logo & favicon, Cobalt & Steel Slate shell/sidebar/drawer, global `attention_count` badge, `DESIGN.md`, `macros/ui.html`, `login.html`, `admin.html` (responsive stacked cards), `clusters.html` (zero inline styles, full `label`/`id` wiring, `ui.status` pills).
- **Phase 2 (complete, PR #25)**: Dashboard (`/dashboard`), Volume Inventory (`/volumes`), and Backup & Recovery UTC Calendar (`/protection?tab=restore`).
- **Phase 3 (complete)**: All 6 Preview 506 views migrated. Restore Workflow (`/protection?tab=restore&select=...`) with two-column layout, preflight cards, visible blocked target rows (`in-use`, too-small, `Size unknown`), server+client hard block on unknown-size overwrites, and Copy Target ID fallback; DR Topology (`/topology`) dark `#0b1220` isometric route canvas with real DB routes; Incident Monitoring (`/backups`) split master-detail layout for `Needs attention` and `In progress` (keeping `Finished` tab intact), live sidebar `attention_count` badge sync during fragment polling, clipboard error feedback, and browser-local verification checklist.
- **Honest persistence limits (zero schema migrations)**:
  - Stage timestamps are not stored separately: DR Topology and Incident Monitoring show only recorded `tasks` timestamps (`created_at`, `started_at`, `restore_requested_at`, `finished_at`, `updated_at`).
  - Connection tests (`cluster_test_results`) live in Flask cookie session only and are labeled `"Session test"` with a link to `/clusters`.
  - The 3-item `unverified` restore verification checklist is stored in browser `localStorage` only and is not persisted to the server.
- **Optional post-merge refresh**: `docs/images/demo.gif` and README screenshots are left unchanged in Phase 3.
- **Backup Policies (`v0.3.0`)**: uses the light workspace for schedule controls,
  retention limits, and notification history. Notification forms mask destination
  credentials. Viewers see schedules, operators can create and pause them, and
  admins can configure retention and delivery channels.
