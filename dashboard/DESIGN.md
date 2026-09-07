# merona porcelain design system (2026-08 redesign)

The canonical implementation is `dashboard/index.html` (the homepage). Every
other page in `dashboard/` follows this system. When in doubt, open the
homepage and copy what it does.

## Tokens

```css
:root{--bg:#f8faf9;--ink:#0d1b18;--muted:#505f58;--line:rgba(13,27,24,.13);
--accent:#0f9f7a;--accent2:#34d399;--accent3:#6554e8;--coral:#b8544a;
--card:rgba(255,255,255,.84)}
```

Body background (never plain white):
```css
background:radial-gradient(circle at 72% 8%,rgba(52,211,153,.16),transparent 32%),
radial-gradient(circle at 18% 82%,rgba(101,84,232,.10),transparent 30%),var(--bg);
```

## Type

```html
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;800;900&family=JetBrains+Mono:wght@400;600;700&display=swap">
```
- Display/headers: Inter 900, tight tracking (−.05em on big headlines).
- Body: Inter 500 (medium — never 400 for paragraphs), colors `#46564d`,
  line-height ~1.5. Section captions 13px `#4b5b53`.
- Data/labels/endpoints: JetBrains Mono. Small-caps mono labels get
  `letter-spacing:.08em;text-transform:uppercase`.
- Numbers: `font-variant-numeric:tabular-nums`.

## Page chrome (every page)

Header (compact variant for non-home pages):
```html
<header class="nav"><div class="wrap nav-inner">
  <a class="brand" href="/">
    <span class="mark">m<i>.</i></span>
    <span class="brand-text">
      <span class="brand-row"><b>merona</b><span>x402 settlement index</span></span>
    </span>
  </a>
  <nav class="links"><a href="/">Home</a><a href="/dashboard">Dashboard</a><a href="/findings">Findings</a><a href="/delivery">Delivery audit</a><a href="/mismatches">Mismatches</a><a href="https://api.merona.io" rel="noopener">API</a></nav>
</div></header>
```
Copy `.nav/.brand/.mark/.brand-row/.links` CSS from the homepage. The mark is
a solid `#14161c` rounded square, white 900 "m" + `#5eead4` dot (the dot is
in an `<i>`; the mark uses flex centering, NOT grid). The coral suffix
`x402 settlement index` is JetBrains Mono 700, 11px, letter-spacing .34em,
uppercase, color `var(--coral)`.

Footer: copy the homepage's `.footer` + `.footlinks` block verbatim
(Methodology · On-chain anchors · Findings · Paid delivery audit ·
payTo mismatch feed — free · MCP on Smithery · Editorial · Privacy · Contact,
plus the relayer line, plus "measured, not claimed · verify before acting").

## Components

- Cards: `background:var(--card);border:1px solid var(--line);
  border-radius:22-26px;padding:16-22px;` soft iris shadow
  `0 14px 40px rgba(101,84,232,.07)`; hover lifts
  `translateY(-4px)` + deeper shadow, transition .22s.
- Every dated figure wears an as-of chip: mono 9-10px pill, e.g.
  `snapshot #44 · 08-19` (`.asof` on the homepage).
- Status pills: mono 8-10px uppercase, tinted (`mint` for live/attributed,
  grey for watched, coral for negative).
- Data tables → prefer the homepage's `.chainrow` pattern (glassy rows,
  bold ink numerals, mono small-caps labels) over flat `<table>`s where
  practical; if a table must stay a table, wrap in `overflow-x:auto`,
  white rows, hairline borders, hover highlight.
- Semantic colors: mint `#12cf8b` = good/pass, coral `#d0452f` = bad/fail,
  grey `#b9c6bf` = unknown/watched, iris `var(--accent3)` = neutral accent.

## Voice rules (enforced in copy)

- measured, not claimed; every number carries its date.
- **verified, never certified.**
- Limits stated plainly, never buried.
- lowercase "merona". No hype words, no rocket emojis.
- Recorded facts, not accusations (payTo/mismatch surfaces keep their
  disclaimers).

## Hard rules for reskins

- KEEP all data logic, fetches, endpoints, IDs the JS depends on, and
  fallback-seed behavior exactly as they are. Reskin the shell, not the
  plumbing.
- Full HTML documents (`<!doctype html>` … favicon links `/favicon.png`,
  `/apple-touch-icon.png`).
- No new external dependencies beyond the Google Fonts link above.
- No model identifiers anywhere.
