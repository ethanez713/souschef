# SousChef design language: "Market Kitchen"

SousChef sits between two kinds of product people already know how to use: a **cooking site**
(read a recipe, scale it, cook from it) and a **grocery store app** (browse aisles, fill a
basket, check out). The design borrows the conventions of each where the app does that job,
so nothing has to be learned.

Tokens live in `src/souschef/static/ds.css`; components in `src/souschef/static/app.css`.
Templates use only the classes named here.

## 1. Design points collected

### From grocery store apps and sites (Instacart, Walmart, Kroger, Whole Foods, Albertsons)

| # | Pattern | Where SousChef uses it |
|---|---|---|
| G1 | One confident brand green, used for primary actions, the active tab and "in basket" state | `--accent` basil green on every primary button, the active tab pill, ticked rows |
| G2 | White product tiles on a light ground, 12–16 px radius, soft shadow, no heavy borders | `.card`, `.recipe-card`, `.section-card` |
| G3 | Pill-shaped buttons and controls; a full-width, tall checkout bar pinned to the bottom | `.btn` is a pill; `.sticky-bar` is the checkout bar ("Add 3 to pantry") |
| G4 | Add-to-cart turns into a quantity stepper; in-cart items are highlighted in the list (Baymard) | `.stepper` pill on recipe, plan and cook pages; ticked shop rows turn green and move to the basket |
| G5 | Department / aisle sections, each with its own colour and icon | `aisle_style()` gives every aisle and pantry location a hue + icon; `.section-head` shows it |
| G6 | Horizontally scrolling category chips to jump between departments | `.chip-row` on the shopping list, pantry and recipes |
| G7 | Big rounded search field at the top of browse pages | `.search` on recipes and pantry |
| G8 | Basket summary: "4 of 13 items", with a progress bar | `.progress` on the shopping list and on a recipe's ingredients |
| G9 | Price-tag style status labels ("Sale", "Low stock") in saturated soft fills | `.badge` (use soon, missing, needs naming) |
| G10 | A bottom tab bar on phones; a top header nav on desktop | `.tabbar` with an active pill; desktop moves it into the header |
| G11 | Pre-shop review of the few things that need a decision (substitutions, out-of-stock) | "Check first" is a highlighted saffron panel above the aisles |
| G12 | Empty states with an icon in a soft circle, one sentence and one CTA | `.empty` |

### From cooking sites (NYT Cooking, Bon Appétit, Serious Eats, AllRecipes, recipe card plugins)

| # | Pattern | Where SousChef uses it |
|---|---|---|
| C1 | An editorial serif for recipe titles and page headlines, a clean sans for everything else | Fraunces (display, titles) + Figtree (UI) |
| C2 | Recipe cards in a photo-first grid: image, title, then a meta line (time, servings) | `.recipe-grid` of `.recipe-card` with generated cover art (`.cover`) |
| C3 | A full-width hero at the top of a recipe | `.recipe-hero` with a large cover |
| C4 | A stat bar under the title: total time · servings · times cooked | `.stats` |
| C5 | Servings scaler placed directly above the ingredients, amounts shown as fractions | `.stepper` in the Ingredients card |
| C6 | Ingredients as a scannable checklist with clear have / missing state | status dots in `.ing-row`, "You have 6 of 9" progress |
| C7 | Method as numbered steps with large step numbers and generous line height | `ol.steps` with numbered circles |
| C8 | Cook mode: bigger text, distractions stripped, screen kept awake | cook page: large method text, sticky "Done" bar, wake lock |
| C9 | "Jump to recipe" / prominent Cook and Save actions at the top | Cook (primary) + Plan + Edit directly under the hero |
| C10 | Warm, appetising palette: cream paper ground, tomato / saffron accents, charcoal text | `--bg-app` cream, tomato and saffron hues, green-black ink |
| C11 | Week planner as stacked day cards, today highlighted, drag to move | `.day-card` with a calendar date block; drag handle kept |
| C12 | Tags / collections as rounded chips | `.chip` |

Sources consulted: Baymard Institute grocery research summaries (add-to-cart → quantity
stepper, in-cart highlighting, product lists over product pages), recipe-card plugin and
recipe-scaling UX write-ups (scaler above ingredients, fractions, highlighted current
serving), NYT Cooking design critiques (photo first, then ingredients, then steps; cook mode
with larger text), and food-site typography roundups (serif display + sans body, cream ground,
tomato and saffron accents, 8–16 px radii).

## 2. Principles

1. **Store aisles for shopping, cookbook pages for cooking.** Lists that you act on (shop,
   pantry, plan) look like a grocery app; pages you read (recipes) look like a cooking site.
2. **Green means go.** The brand green marks the one primary action on a screen and things
   that are done or in hand. Never decoration.
3. **Colour is a label, not a mood.** Each aisle, pantry location and recipe gets a hue
   pair (soft fill + strong ink). Status uses only the semantic set below.
4. **Thumb first.** Every target is at least 44 px; primary actions are pills; the main
   action of a list page sits in the bottom checkout bar.
5. **Food without photos.** SousChef stores no images, so recipes get generated cover art:
   a hue from the palette and a food glyph picked from the title.

## 3. Tokens

### Colour

| Token | Light | Dark | Use |
|---|---|---|---|
| `--bg-app` | `#F6F4EE` cream | `#111512` | page ground |
| `--surface-card` | `#FFFFFF` | `#1A201C` | cards, sheets, tiles |
| `--bg-sunken` | `#EDEAE2` | `#0B0E0C` | wells, inputs on cards, chip rows |
| `--text-heading` | `#14201A` | `#F1F4F0` | titles |
| `--text-body` | `#2D3832` | `#D2DAD4` | running text |
| `--text-muted` | `#525D56` | `#A8B2AB` | secondary lines |
| `--text-faint` | `#636D66` | `#949F97` | captions (still 4.5:1) |
| `--accent` | `#156B3E` basil | `#1C7A47` | primary fill, white label |
| `--surface-accent-soft` | `#E4F2E8` | `#173525` | selected, in-basket, soft buttons |
| `--danger` | `#B42F18` tomato | `#C23A22` | destructive fill |
| status `good / warn / bad / info` | green / saffron / tomato / blueberry | | `.badge`, `.notice`, dots |

Hue pairs (`--hue-<name>` soft fill, `--hue-<name>-ink` strong) for cover art, aisle and
location icons: **basil, tomato, saffron, blueberry, plum, wheat, teal, paprika, neutral**.
Each ink clears 5:1 on its own fill in both themes.

### Type

| Token | Size (phone / ≥900 px) | Face | Use |
|---|---|---|---|
| `--fs-display` | 34 / 44 | Fraunces 600 | recipe hero title, home greeting |
| `--fs-title-1` | 28 / 32 | Fraunces 600 | page titles |
| `--fs-title-2` | 22 / 24 | Fraunces 600 | section and sheet titles |
| `--fs-title-3` | 18 / 19 | Fraunces 600 | card titles |
| `--fs-body` | 16 | Figtree 400/500 | everything else |
| `--fs-small` | 14 | Figtree | secondary lines |
| `--fs-caption` | 13 | Figtree 700, caps, tracked | eyebrows, tags |

Nothing is smaller than 13 px (pinned by `tests/test_design_tokens.py`).

### Shape, space, depth

- Radius: `--r-sm 8` (inputs inside cards), `--r-md 12` (rows, notices), `--r-lg 16`
  (cards), `--r-xl 24` (sheets, hero), `--r-pill` (buttons, chips, tags, search).
- Space: 4 px base, `--sp-1` … `--sp-10` (4, 8, 12, 16, 20, 24, 32, 40, 48, 64).
- Control height: 44 px everywhere; 52 px for the checkout bar button.
- Shadow: `--shadow-1` resting card, `--shadow-2` hover / raised, `--shadow-3` sheets and toasts.

## 4. Components

| Component | Class | Notes |
|---|---|---|
| App header | `.topbar` | brand lockup (green chef-hat tile + Fraunces wordmark); holds the nav on desktop |
| Tab bar | `.tabbar` | phone: fixed bottom, active item gets a soft-green pill behind its icon |
| Page header | `.page-head` | eyebrow, Fraunces title, optional subtitle and one action |
| Button | `.btn` + `primary / soft / ghost / danger`, `sm / lg / block` | pill, 44 px |
| Icon button | `.iconbtn` | round 44 px |
| Search | `.search` | pill with a leading search glyph |
| Chips | `.chip-row > .chip` | scrolling jump links / filters, optional hue dot and count |
| Card | `.card` | white, 16 px radius, soft shadow |
| Section card | `.section-card` + `.section-head` | grocery department block: hue icon, title, count, rows |
| List row | `.list-row` | 52 px min, inset dividers inside a card |
| Recipe card | `.recipe-card` | cover, readiness tag on the cover, Fraunces title, meta line |
| Cover art | `.cover.hue-<name>` | soft hue fill, large food glyph, subtle dotted texture |
| Badge | `.badge` + `good / warn / bad / info / accent` | price-tag pill for status |
| Status dot | `.dot` + tone | ingredient have / missing |
| Stepper | `.stepper` | pill: − n + |
| Progress | `.progress` | basket and ingredient completion |
| Check circle | `.tick` | shop row checkbox; fills green when in basket |
| Quantity field | `.qty-field` | pill amount box with its unit |
| Notice | `.notice` + tone | soft fill, icon, 12 px radius |
| Bottom sheet | `dialog.sheet` | grab handle, 24 px top radius, centred dialog on desktop |
| Toast | `.toast` | dark pill above the tab bar, Undo in green |
| Checkout bar | `.sticky-bar` | fixed above the tab bar, full-width 52 px primary pill |
| Empty state | `.empty` | icon in a soft circle, one line, one CTA |
| Day card | `.day-card` | plan: calendar date block + meal chips + add slot |
| Segmented control | `.segmented` | settings choices; also unit and day pickers (`.daychips`) |

## 5. Screen recipes

- **Home**: greeting headline with the date; "Tonight" as a hero recipe card with cover,
  readiness tag and Cook; "Did you cook this?" cards; next steps as tappable action tiles.
- **Recipes**: search; readiness chips (Ready / Missing 1–3 / Missing more) jump to grid
  sections; two-column recipe card grid on phones, four on desktop.
- **Recipe**: cover hero, Fraunces title, stat bar, Cook / Plan / Edit; Ingredients card
  with the servings stepper and a have-progress bar; numbered Method.
- **Cook**: cook-mode header, servings stepper, "Leaving your pantry" card, large steps,
  checkout bar "Done — update pantry".
- **Plan**: week of day cards with calendar date blocks; "Shop for this plan" CTA.
- **Shopping list**: basket progress, aisle chips, Check first panel, aisle section cards
  with check circles and quantity pills, In basket, checkout bar.
- **Pantry**: search, location chips with counts, location section cards with quantity
  pills, use-soon tags, confidence marks.
- **Settings**: grouped cards with segmented controls.
