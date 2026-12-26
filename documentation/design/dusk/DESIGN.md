# Dusk design system

Design direction: **Dusk**.

raccoon.fm uses deep violet surfaces, lavender-white text, and a lilac accent. Manrope
gives headings their character; DM Sans keeps controls and track information
easy to scan. The landing page introduces an asymmetric hero with a playlist
preview. Every authenticated page must use this exact theme and its shared components.
There is one product design system; page-specific rules describe composition only.

Pages are built with React, TypeScript, Vite and Tailwind; Flask serves the API. Library, Workshop, Routines,
Activity, Settings and every authenticated error page share the authenticated
navigation and task-view infrastructure, and use the full Dusk
presentation, as do their dynamic dialogs and feedback.
Library lists playlists as rows whose artwork and Open playlist link open the
playlist workspace; a labelled Playlist actions disclosure holds quick shuffle,
restore and visibility, and Organize holds the app preferences.
Authenticated review uses the guarded local fake Spotify harness described in
[the testing guide](../../guides/testing-harness.md).

## Tokens

Core utility recipes use the `sh` Tailwind namespace, such as `bg-sh-surface`,
`text-sh-muted`, and `border-sh-control-border`. Components use shared
classes and layout utilities. The sole token source is `assets/design/tokens.json`.
`web/scripts/generate-theme.mjs` derives both the Tailwind theme entries and the
`--sh-*` CSS variables from it into `web/src/design/generated/theme.css`; never
maintain a second set of literal values.

The generator fails on unknown spacing aliases and on font sources that are not
existing self-hosted font files. Shared recipes, scrollbars,
focus and reduced motion belong in `core.css`. Feature component recipes live in
`components/library.css`, `components/workspace.css`, and `components/routines.css`
inside the same core bundle and consume the same tokens. Page files compose recipes.
HTML/JS and generic CSS may use layout utilities but must not define
another palette, font or component recipe, or link a second presentation bundle.
Frontend theme, static-output and browser checks enforce this for public and
authenticated compositions.

Dusk is the default on every page. Public and authenticated layouts
provide their respective navigation; failures preserve the authenticated
workspace. The `sh-document`/`sh-shell` markers scope shared scrollbars, focus
and motion. The common Announcer and feedback components provide text-only
messages without replacing retained operation facts.

| Role | Value | Use |
| --- | --- | --- |
| Ink | `#f3effa` | Headings and primary text |
| Muted | `#b5adca` | Secondary text and captions |
| Base | `#15101f` | Page background |
| Surface | `#1d1729` | Cards and input backgrounds |
| Raised | `#262035` | Hover and disabled surfaces |
| Border | `#3c3452` | Decorative divisions and panel edges |
| Control border | `#8177a2` | Identifiable input and secondary-button boundaries |
| Accent | `#cba3ff` | Primary actions and focus rings |
| Accent ink | `#1e0d3d` | Text on the accent |
| Accent hover | `#dbbfff` | Primary-action hover feedback |
| Success / surface | `#8edcc1` / `#13262a` | Confirmation messages |
| Error / surface | `#ffaea8` / `#341b26` | Error messages and invalid fields |
| Warning / surface | `#f2cf83` / `#2d251b` | Attention required |
| Scrim | `#00000099` | Blocking modal backdrop |

Status colors are distinct from the lilac action color. Include an explicit
status label or icon; color alone does not communicate success, error, or warning.

### Type

`font-sh-display` is Manrope; `font-sh-ui` is DM Sans. Both fall back to Arial and
the system sans-serif font. Headings use weight 700 and modest negative letter
spacing. Interface text uses weights 400–700. Long paragraphs use a line height
of at least 1.5. Metadata may truncate when needed, with its full text available.

| Tailwind token | Size / line height | Typical use |
| --- | --- | --- |
| `text-sh-caption` | 12 / 18 px | Captions and metadata |
| `text-sh-body` | 14 / 22 px | Controls and body text |
| `text-sh-lead` | 18 / 30 px | Introductory text |
| `text-sh-heading` | 32 / 38 px | Page and section headings |
| `text-sh-title` | 48 / 52 px | Mobile landing heading |
| `text-sh-hero` | 76 / 80 px | Desktop landing heading |

Responsive layouts select the appropriate size rather than shrinking interface
text to fit. The public shell uses 15 px default body text.

### Space, shape, and depth

Use Tailwind's 4 px spacing rhythm. The named additions are `sh-gutter` (20 px),
`sh-gutter-wide` (40 px), `sh-panel` (24 px), and `sh-section` (88 px). The public
container is at most 1200 px wide, with 20 px side padding below 768 px and 40 px
above it. Panels use a 12 px radius, controls 8 px, and badges 6 px. Separate
Spotify artwork radii are described below.

The workspace breakpoint is `breakpoints.workspace=1024px`, exposed as
`@screen sh-workspace` and `--sh-breakpoint-workspace`. At or above it,
an open contextual task uses a 360 px `layout.aside`, a 24 px panel gap,
and a primary pane with a 560 px `layout.workspace-min`. Below it, the task takes
the primary content area. Panel padding is 16 px on narrow screens and 24 px on
desktop. Headers and footers wrap with a 12 px gap; footers remain in layout and
include safe-area padding rather than covering the final field.

`shadow-sh-panel` is `0 24px 70px rgb(0 0 0 / 0.33)`;
`shadow-sh-popover` is `0 12px 32px rgb(0 0 0 / 0.25)`. Reserve these for the hero
preview and floating content. Normal cards rely on their surface and border.
Blocking dialogs use `shadow-sh-modal` with the shared scrim token.

## Core module and ownership

`assets/design/` owns the complete visual system:

- `tokens.json`: colors, fonts, type, spacing, radii, shadows, motion, and the
  fictional preview palette. Edit each value once.
- `core.css`: shell, typography, surfaces, controls, navigation, feedback,
  focus, and reduced-motion treatment.
- `pages/`: compositions for individual screens. Reuse core components and
  token variables; do not define a second palette or component recipe here.

React components own the brand, skip link, header and footer markup in the
shared shells, as well as application layout, controls, review panels and
feedback; they use the same semantic tokens and recipes. Shared scrollbars and
interaction states belong in the common components rather than individual pages.

`assets/tailwind.src.css` lists the shared design sources. The frontend's theme
generator composes them into `web/src/design/generated/recipes.css`, and the
React application builds its own bundled stylesheet from the canonical design
inputs, using local fonts and official Spotify attribution assets.

Legal copy lives in `assets/legal/`. The frontend prerenders `/terms` and
`/privacy` from it, and `tests/test_legal_copy_pin.py` fails when the copy
changes without its pinned hash being updated. Preserve the literal legal
content fragments and escape the build-time contact address.

## Shared components

Every public and authenticated screen, including dialogs and dynamic builders,
uses the shared `sh-*` components.

| Class | Purpose |
| --- | --- |
| `sh-shell` | Shared page color, UI font, flex layout, visible focus, dark controls |
| `sh-public-shell`, `sh-app-shell` | Public and authenticated presentation markers |
| `sh-container` | Consistent responsive content width |
| `sh-public-nav`, `sh-nav-inner` | Public header with 68 px mobile / 84 px desktop minimum height |
| `sh-brand`, `sh-brand-mark` | Manrope wordmark with the raccoon face mark |
| `sh-nav-links` | Wrapping links with 44 px minimum target height |
| `sh-footer`, `sh-footer-inner` | Shared public footer, stacked on mobile |
| `sh-skip-link` | Keyboard-visible skip to main content |
| `sh-toast`, `sh-toast-error`, `sh-toast-success` | Escaped flash text and status feedback |
| `sh-surface`, `sh-heading`, `sh-text-muted` | Shared panels and typography |
| `sh-button`, `sh-button-secondary` | Primary and secondary actions with disabled states |
| `sh-input` | Inputs with visible boundaries and invalid state |
| `sh-app-nav`, `sh-app-menu`, `sh-app-links` | Named authenticated destinations and native mobile disclosure |
| `sh-form-field`, `sh-field-label`, `sh-field-help` | Labelled fields |
| `sh-toggle` | Settings switch row: label left, control right, full-row target |
| `sh-check` | Left-aligned native checkbox with its label and a full-row target |
| `sh-consent`, `sh-reconnect-form` | Legal-consent checkbox centred on the first text line, with linked Terms and Privacy Policy as plain inline links that do not stretch the text line; the reconnect form centers the row and button |
| `sh-field-error`, `sh-form-error` | Persistent field and form validation feedback |
| `sh-workspace`, `sh-task-panel`, `sh-panel-*` | Contextual task layout, header/body/footer, and blocking modal |
| `sh-state` | Empty and unavailable-content panels |
| `sh-showcase`, `sh-showcase-*` | Copy-first responsive feature walkthroughs |
| `sh-example`, `sh-example-*` | Fictional panels, labeled flows, and playlist/schedule rows |
| `sh-mini-playlist`, `sh-song-*`, `sh-playlist-*`, `sh-illustration-cover*` | Shared song tiles, cover palette, and role-labeled playlist examples |

Controls are at least 44 px tall. Preserve existing ARIA labels, landmark names,
native form semantics, and keyboard behavior. Never remove a control to make the
mobile composition fit. Public navigation remains available at 360 px and may
wrap rather than hiding links.

### Library rows, Playlist actions and Organize

Library is the visual entry to playlist configuration in Workshop. "Your
playlists" lists Favorites, All playlists and a Hidden disclosure, each an
ordered list of rows named by their playlist, with counts. A row shows intact
64px artwork and the name and track count, an **Open playlist** link (artwork
opens it too), the official Spotify link as a separate destination, and a
labelled **Playlist actions** disclosure. No action appears only on hover.

Playlist actions holds the live Spotify actions: **Shuffle now** with the current
method in a quiet Change disclosure, **Restore previous saved version now** when
session history permits, and **Make private now**/**Make public now**, each
opening the shared live-action review first. While the session has no history for
a playlist, for example after signing in again, the same action restores its
snapshot from before the last saved change. That review says when it was saved and
before what, and names every track that would go. **Organize** holds app preferences
that save immediately, as its note says: Favorite/Unfavorite, Hide/Show, Reset
preferences, and within Favorites and All playlists **Move up**, **Move down**
and **Move to position** (1…N), the keyboard and touch alternative to dragging.
A move keeps focus on the control used and announces the row's new position;
pointer drops take the same path.

Selecting a method or changing its fields never writes to Spotify. Only the
explicit Shuffle now action submits. A row starts from the method saved for its
playlist, then from the user's default, each with its supported saved options.
Without either, the method stays unselected until the user chooses one; the initial
Choose shuffle action opens those fields. **Remember for this playlist** saves the
method and options shown, the row then names the saved method, and **Use my
default** clears it and resets the fields. Reset preferences keeps saved methods.
Show only that method's parameters, including Keep first tracks only where it is
supported. Empty playlists explain that tracks must be added in Workshop first.
During shuffle/undo, disable conflicting controls and guard in-app navigation.
Keep failed choices and inline feedback available. Escape closes a disclosure
and restores its summary focus, while native selects retain their own Escape.

The broader product goal is to configure a playlist and its routines, understand
the next scheduled action, and leave.

### Playlist workspace

Workshop shows the playlist name, working count, total time when all durations are known, **Switch playlist** and a Spotify link.
**Add tracks** and **Preview shuffle** act on the draft. **Playlist tools** groups
arrangement, collection, history and settings. Configure a preview under **Shuffle options**.

Each destination is a task panel beside the playlist at desktop widths and a
full-width task below them; multi-step setup (Source setup, Archive setup) uses
`task_panel(full=true)` at every width. Panels load once, keep their inputs,
results and scroll position, and return focus to their trigger.

Find in playlist highlights one copy in the full draft. A search like #12 addresses a position. Return to matches brings focus back to search. After a move, keep the selected song between the navigation and footer. Focus stays on the action in the footer.

Undo and Redo step through the last 20 draft edits: moves, removals, additions and shuffles, with any Inbox or Archive staging each one changed. A group edit is one step. A new edit after Undo replaces the undone ones. Ctrl+Z or ⌘Z undoes and adding Shift redoes, except while a field or dialog has focus. **Edit history** lists the steps in playlist terms and marks where the draft is now. Saving, discarding the draft, changing a track lock, loading another order or leaving the playlist starts a new history. Neither action writes to Spotify.

The ordered list scrolls with the page. A compact row shows the position, 40 px
artwork (36 px on phones), title, artist, duration, held status, Spotify link, drag grip and **Actions**.
The album gives way to an inline time next to the artist on narrow screens.
Moving and removing act on individual copies. Lock changes take effect immediately in
raccoon.fm. Selecting a song highlights its row. One sticky footer holds the
move, remove and lock controls for that copy alongside **Review changes**.
Escape returns to the selected song. Closing the controls reveals draft status and
**Discard draft** for a changed draft. Keep neighboring rows at their original
height during selection. At 100% zoom, test at least six full short songs at
1320 × 720 and four at 360 × 800 with the controls both closed and open.

Review changes starts with the exact changes and lists any dependent source work before confirmation. Full orders open one at a time. Compare draft with Spotify reads the current playlist. Reload requires confirmation and discards local work. Review save results keeps the original operation and its recovery actions separate.

History keeps three named concepts apart: **Playlist snapshots** (saved
playlist orders, with a read-only **View tracks**, reviewed restore and
delete), **Saved drafts** (named app-only copies of the working order that are
never sent to Spotify or saved automatically; loading one asks before
discarding unsaved changes) and **Activity** (links to the activity log and
the routine overview).

### Authenticated navigation and Settings

The five destinations are Library (`/`), Workshop (`/workshop`), Routines
(`/routines`), Activity and Settings. Route-aware `aria-current="page"`
identifies the current destination. At desktop widths the links appear
alongside the brand. The narrow layout uses a labelled Menu; closed links are
absent from the keyboard sequence.

Settings groups Shuffle defaults, Snapshots & History, Library and Account in
a 72ch column. The React form reads and writes `/api/settings` with session
CSRF verification. It preserves field names, native checkbox behavior and the
1–50 snapshot bounds. Unavailable choices are explanatory text with saved
preferences retained. Account contains the CSRF-protected POST logout.

The settings model freezes submitted values before disabling controls and
prevents duplicate submits. Field errors are associated with their inputs;
unsuccessful requests retain entered values and a focusable local alert.
An explicitly empty default algorithm clears the stored choice; an omitted
algorithm leaves the stored value unchanged.

### Task panels and navigation hooks

The common React `TaskPanel` is a labelled contextual region; only its active
entry is interactive. `useTasks().openTask(task, "replace" | "push")` opens or
nests a task, and `closeTask(reason)` checks its optional `beforeClose` hook
before restoring the original trigger or a logical primary-content fallback.
Each task has an explicit ID, title, content, trigger and fallback. An optional
actor-scoped `scrollKey` retains scroll position across closure and reopening.

Below the shared workspace breakpoint, the primary editor is hidden and inert;
at desktop widths both panes remain available. Resizing preserves inputs and
preferred scroll positions. Blocking confirmations use `ConfirmDialog`, an
inert background and contained keyboard focus. Where a confirmation has more
than one way to go on, `choose` lists them with their effects, the mildest one
first and selected. Nested tasks preserve their
parents, while Escape applies to the active task. Close never cancels a
dispatched business write or clears its recovery state.

Close hooks must not re-enter task transitions while an asynchronous decision
is pending. Consumers retain values, write state and operation receipts outside
panel mounts. The shared `NavigationGuard` covers router changes, same-tab
links, logout submissions and document unload. Modified/new-tab clicks and
ordinary fragment navigation retain their native behavior. Feature controllers
register explicit leave decisions, including Save, Discard and Stay where a
draft requires resolution.

### The raccoon

`web/src/raccoon/` draws the raccoon in the bottom right corner of the app's own
pages: a round button, and above it a card with a conversation. It exists only
while the session's `features.chat` is true, and stays out of sight on public,
legal and setup pages. On a phone the card covers the page. The face is one
picture, used through `RaccoonFace`.

- **An empty card** has the greeting, one line about what the raccoon can do today
  and three examples at the bottom, next to the box. The space above is the
  raccoon's place. On a low screen it goes, and the examples scroll. The line and
  the examples are written for what the server can do, so they change together with
  that. A press on an example only fills the box. With a playlist open in the
  Workshop, the first one is to shuffle it.
- **It is never in the way.** The button rises above the Workshop's bar
  (`place.ts`), the page's footer keeps room below its links, and the whole
  raccoon is gone while a dialog is open. On a phone the card uses the part of the
  screen the keyboard leaves free.
- **One press sends one request** (`conversation.ts`). A message costs money, so
  nothing is ever sent again by itself. The one exception is the API client's own: a
  request whose CSRF token was refused, before anything happened. When no answer
  comes, the text is back in the box. A lock keeps two tabs from asking at the same
  time.
- **Playlists to choose from** stand under the newest answer. A press sends the
  choice's reference, never the playlist's name. A cover appears only with its link
  to Spotify beside it.
- **A change happens only by a press on the review's own button.** The review
  shows everything the server prepared, the raccoon's own words above all, with the
  button below it. The button stays off until it has stood on the screen for a
  moment, again after each new message, never takes the focus by itself, and goes on again only after a 429. When
  nobody knows whether a change went through, the raccoon points to Activity.
- **A link** leads only to one of the app's own pages (`ownPath`). It stands under what
  the raccoon says, after a change or where the person has to do something by hand.
- **The conversation lives in the tab** (`sessionStorage`, by person and
  workspace), and goes with "Start over" and with signing out.
- **Settings** has one switch for it: whether the raccoon can look things up and
  prepare changes. It is no agent connection and stands apart from those.
- **What the server says is text**, never markup.
- Each answer is announced once through the shared Announcer. Escape makes the
  card small and returns the focus to the button.

### Contrast and focus

Calculated WCAG relative-luminance ratios for the token pairs:

| Pair | Contrast |
| --- | --- |
| Ink on base | 16.47:1 |
| Muted on base / surface / raised | 8.70:1 / 8.12:1 / 7.31:1 |
| Accent ink on accent | 8.66:1 |
| Control border on surface | 4.22:1 |
| Focus ring on surface / raised | 8.47:1 / 7.63:1 |
| Success / error / warning on their status surfaces | 9.83:1 / 8.92:1 / 10.08:1 |

These text pairs exceed AA's 4.5:1 threshold; the control border exceeds the
3:1 threshold for identifying controls. The quieter panel border is decorative,
so do not reuse it as the only visible input boundary. The public shell uses a
3 px lilac `:focus-visible` outline with a 4 px offset, including the skip link.

### Motion

Feedback transitions last 180 ms; track-row transitions last 240 ms. Use
`cubic-bezier(0.2, 0, 0, 1)`. Animate a change initiated by the user, with no
perpetual motion. Prefer background, border, and text-color feedback. Reduced
motion disables animations and transitions inside the shared shell; keep each
screen's own reduced-motion guards and reset smooth scrolling when the user
requests reduced motion.

User-triggered reorder demonstrations use the shared 720 ms `reorder` motion
token and standard easing, so the movement of individual tracks is legible.
JavaScript reads these core values; it does not introduce another motion recipe.

## Mark and icons

The mark is a raccoon's face in the ink, base and accent tokens. The header shows
`raccoon/static/images/mark.svg` at 34 px beside the raccoon.fm wordmark, whose
.fm takes the accent. Below 320 px wide, the public header steps the lockup down
to a 28 px mark and the 18 px `brand-narrow` wordmark, so its links still fit
beside it. `favicon.svg` puts the face on a base-colored tile with
rounded corners; `favicon.ico` (16, 32 and 48 px), `icon-192.png` and
`icon-512.png` are exports of that tile, and `apple-touch-icon.png` (180 px)
fills the whole square, since iOS rounds its own corners. Export them again when
the mark or those three tokens change. The theme generator copies them into
`web/public/`, puts `favicon.ico` at the site root and writes `site.webmanifest`
with the 192 and 512 px icons and the base token as its theme and background
color.

## Spotify content and branding

Follow [Spotify's Design & Branding Guidelines](https://developer.spotify.com/documentation/design).
The independent raccoon.fm mark stays separate from Spotify branding and does not
imply endorsement. Use the unmodified official white full logo on dark
surfaces, at least 70 px wide, with clear space of half the icon height. Do not
recolor, stretch, animate, or combine it with the raccoon.fm wordmark.

Spotify artwork remains intact: no cropping, overlays, blurring, or distortion.
Use 4 px corners on small and medium devices and 8 px on large devices. Keep
provided metadata legible and unchanged, link it back to the Spotify service,
and attribute Spotify content with the full logo. Fictional landing-preview
tracks must be clearly identified as illustrative data.

`raccoon/static/images/spotify-logo-white.svg` is the verbatim
`Full_Logo_White_RGB.svg` entry in Spotify's official logo download. Render it
through an image element, maintaining its aspect ratio. Do not inline its SVG
markup into components.

## Self-hosted assets

The fonts are self-hosted: `raccoon/static/fonts/` holds the canonical files and the
frontend build serves them from `/fonts/`, satisfying `font-src 'self'` with no runtime
font-service request and no new package dependency. Both use `font-display: swap`.
The Latin subsets cover the public interface; unsupported glyphs use the fallback.
Original SIL Open Font License notices ship beside each font.

| Asset | Size | Official source |
| --- | --- | --- |
| DM Sans variable, 400–700 | 36,980 bytes | [Google Fonts WOFF2](https://fonts.gstatic.com/s/dmsans/v17/rP2Yp2ywxg089UriI5-g4vlH9VoD8Cmcqbu0-K6z9mXg.woff2) |
| Manrope variable, 400–800 | 24,576 bytes | [Google Fonts WOFF2](https://fonts.gstatic.com/s/manrope/v20/xn7gYHE41ni1AdIRggexSvfedN4.woff2) |
| DM Sans license | 4,388 bytes | [Google Fonts OFL](https://github.com/google/fonts/blob/main/ofl/dmsans/OFL.txt) |
| Manrope license | 4,386 bytes | [Google Fonts OFL](https://github.com/google/fonts/blob/main/ofl/manrope/OFL.txt) |
| Official white Spotify full logo | 4,519 bytes | [Spotify logo ZIP](https://developer.spotify.com/images/guidelines/design/2024-spotify-full-logo.zip) |

The two font files total 61,556 bytes. The variable subset URLs come from the
[Google Fonts CSS API request](https://fonts.googleapis.com/css2?family=DM+Sans:wght@400..700&family=Manrope:wght@400..800&display=swap).

## Review and checks

Public HTML and React markup have no inline style or event-handler attributes.
Scripts and styles use bundled same-origin assets under a strict CSP. Shell components keep accessible names, visible
focus, focus return, inert backgrounds for open panels, and keyboard navigation.
Layouts support a 360 px viewport and desktop widths.

Legal copy lives in `assets/legal/*.html`; `LegalPage` renders it inside the
shared `PublicShell`. The footer's `copyrightYear`, in
`web/src/pages/public/meta.ts`, is an explicit maintenance value, keeping
prerendered output deterministic across calendar years.

## Public pages

### Landing

The illustrative playlist shows five fictional tracks from positions 753–757
of an 800-track example. Its original order is rendered by the page and clearly
labeled. JavaScript reveals Preview Shuffle and Undo Changes, reorders those
same track elements into one illustrative order at positions 1–5, and restores
the exact original order on Undo. The demo makes no Spotify requests and has
no autoplay. Controls keep keyboard focus and state changes are announced.
Reduced motion skips the movement and changes the order immediately; without
JavaScript the original excerpt stays visible and controls stay hidden. Preserve
the GET sign-in form's `legal_consent` field, required checkbox and accessible
label. Consent feedback uses the public page component; native required
validation also works without JavaScript.

The landing continues below the hero with four sample walkthroughs: Raid
collects external discoveries into a review inbox/linked Raid playlist; Drip
moves a small random batch from Raid to the top of main, while archive rotation
separately exchanges eligible main tracks and the oldest archived tracks;
Schedules illustrates recurring Raid + Drip, Shuffle, and Rotation jobs. These
panels are static examples, with no simulated settings or action buttons. Real
jump links reuse the core secondary button and preserve keyboard focus. A short
quotation follows the product examples, and connection/data-use information
sits beside the consent form.

The examples show supported job types, without suggesting a configurable
dependency graph.

The landing leads with "Evolve your collection." under
the "Playlist tools for Spotify" category. It sells discovery, familiar music
in rotation and scheduled updates together. Bringing buried favorites back to
the top is a supporting label on the Shuffle/Undo example, rather than the
whole-product promise.
Public headings, jump links and example rows describe actions first; Raid,
Drip and Rotation are secondary feature labels. The archive is defined as a
second Spotify playlist for music set aside. Manual selection and gradual
additions are choices, so the copy does not imply human review gates automated
Raid + Drip.

The Drip and Rotate figures use independent demonstrations. Drip shows one
everyday playlist: three songs labeled "New" at the top, with its existing songs
below. The context label "From New finds" and a single transfer caption identify the
source and action without repeating the same playlists in a before/after grid.
Rotate shows one exchange in two stacked directional rows: saved songs return
to the everyday playlist, and everyday songs are set aside for another day.
Each row names both endpoints and the two-song example count. A quiet caption
says locked favorites stay in place. It uses the shared playlist-row component
without duplicating playlists or song tiles. The Drip illustration uses the
shared mini-playlist and song-tile components.
An explicit shared cover palette keeps complete palette class names visible
to Tailwind. Both hero artwork tiles and the mini-playlists use this one core
palette recipe; sizing stays with their respective component recipes.
The benefits beside these figures are unnumbered. All shared examples use a
quiet "Sample playlists and songs" caption rather than a prominent disclosure
eyebrow. These are static diagrams.

The operation names are Raid, Drip and Rotate. Sample names describe their roles:
"Everyday mix", "New finds" and "Your archive". Raid explains scheduled collection
into a playlist the user chooses, then listening in Spotify or automatic additions
through Raid + Drip. Its duplicate filtering is a quiet note. Drip can use an
existing playlist of finds, with Raid as an optional way to fill it; songs move
out of the source and into Everyday mix. Rotate leads with bringing old favorites
back, and keeps opening-song protection, individual locks and the size limit in
supporting copy. Scheduling shows personal routines on Everyday mix, plus the
fixed Raid-first order of Raid + Drip and Raid + Shuffle. Clock-time selection
is described for daily and weekly routines; shorter intervals repeat automatically.
The Drip source is a paragraph label and the destination an h4 under the panel's
h3, so the heading outline does not nest the destination under its source.
The story section's introduction states a concrete purpose. Preserve the native
fragment IDs and the underlying application terminology.

### Error pages

The frontend renders route, context and operation failures through shared
components with authored messages, explicit retry controls and retained task
state. The backend returns JSON error envelopes with HTTP status codes and
protocol headers; it does not render an application error page.

### Legal pages

Terms and Privacy are prerendered frontend routes from the canonical legal
copy, which a hash pin keeps from changing unintentionally. The shared design
provides a 72ch reading measure, visible focus and
responsive typography, without inline style or event attributes.
