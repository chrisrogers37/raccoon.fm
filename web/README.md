# raccoon.fm web frontend

The React/Vite application uses the Dusk design system. It provides public landing and legal pages, shared app controls, session and API clients, an authenticated Settings form, Activity run and event views, the playlist Library, and Routines with guided and playlist setup.

Node 24 is required. Install and verify from `web/`:

```sh
npm ci
npm run theme:check
npm run public:check
npm run schemas:check
npm run typecheck
npm test
npm run build
npm run test:static
npm run test:public-browser
npm run test:browser
```

The build emits static HTML, JavaScript, CSS, local fonts and images to `dist/`. `typecheck` checks the application, wire contracts and build/browser configuration separately. Playwright builds the fixture app, starts a static preview with the production CSP, and exercises Chromium at 360×800 and 1440×1000. Install its matching browser once with `npx playwright install chromium` if necessary. Screenshots are written to `evidence/`.

## Fixture mode

```sh
npm run dev -- --mode fixture
```

Open `/__foundation/app`. The signed-in review renders from the same recorded JSON used by the Python and TypeScript contract checks. `/__foundation/public` and `/__foundation/errors/404`, `/500`, `/503` exercise the other shells. Select a scenario in the review or use `?scenario=empty`, `error`, `partial`, `recovery`, `rollback`, `busy`, `rate-limit`, `signed-out`, `signed-out-notice`, or `session-error`.

To compare future runs, open `/routines?scenario=routines-weekly&routine_id=1`. Choose **Edit this routine**, change Friday from 09:00 to 10:00 and keep the first three unlocked songs instead of one. **Review routine** shows both rules. Cancel to keep the saved rule, or save to change future runs without starting a shuffle. The sample next run is January 8, 2027. Once it passes, the app stops showing it as upcoming.

Open any page of the app with `?scenario=raccoon` for the raccoon with invented answers. Send it `choose`, `link`, `review`, `changed`, `unclear`, `old`, `nothing`, `busy`, `month`, `off`, `slow` or `markup` for the other outcomes.

The fixture transport fails closed for unknown endpoints and scenarios; it never falls through to a live API. The fixture build flag is a build-time constant. `npm run build` excludes the fixture router, transport and recorded data; `npm run build:fixtures` includes them for review and browser tests. No runtime flag or query parameter enables fixtures in a production build.

## Design source

`assets/design/tokens.json` in the repository root is authoritative. `npm run theme:generate` creates `src/design/generated/theme.css`, the Tailwind 4 theme, and a compatibility composition of the existing shared design recipes. It also copies local fonts, licenses, the raccoon.fm mark and its icons and the official Spotify logo from `raccoon/static/` into `public/` (`favicon.ico` at its root), and writes `public/site.webmanifest` from the tokens. `theme:check` rejects stale, missing and obsolete CSS output, a stale manifest and stale copied assets. Do not edit generated CSS, the manifest or copied assets by hand.

The foundation adds `radii.artwork-wide` and explicit existing legacy breakpoints to the shared token source. Artwork uses the two artwork tokens: 4px below the workspace breakpoint and 8px from that breakpoint. The component displays intact artwork with the official Spotify logo and a direct Spotify link. Layout, palette, type, spacing, radii, shadows and motion remain token driven.

An integration normally reads sources from the parent of `web/`. Standalone review can set `RACCOON_SOURCE_ROOT` and `RACCOON_TOKENS_FILE`; the scratch-only `.foundation-source.json` is not part of the deliverable.

## Shared component contracts

`AppShell` and `PublicShell` provide the skip link, main landmark, responsive navigation, legal footer, route title and heading focus. A newly revealed auth heading receives focus once; background data updates do not refocus an unchanged heading. Product routes compose these shared shells and providers.

`Providers` must be inside a React Router data router. It installs the session store, stable live regions, confirmation provider, navigation guard and task stack. `AuthGuard` starts with session loading, offers consent and a normal GET `/login` form when signed out, and keeps existing protected children mounted but hidden/inert during reauthentication so their drafts survive.

Render one `Workspace` for a route using context tasks. `openTask(task, 'push')` suspends and preserves the parent; the default `replace` mode closes the current context only after its guard allows it. Every task supplies a title, original `trigger` and route-heading `fallback`; focus returns to the surviving trigger or the fallback. `beforeClose(reason)` may be asynchronous and receives `close`, `escape`, `replace` or `suspend`. It is responsible for rendering any relevant validation error and returning false when transition is refused. Transitions reject reentry while a guard is pending. Context tasks permit desktop focus outside the panel; narrow layouts hide/inert primary content. A native modal confirmation suspends the underlying context and traps Tab/Shift+Tab. Opening/closing a panel never cancels an accepted operation.

`useNavigationBlocker(id, active, message)` protects route changes, normal document links, marked native `form[data-navigation]` submissions and browser unload. Approved native navigation bypasses a second unload confirmation. Navigation forms should put required submission data in actual controls; JavaScript-driven submissions should resolve the guard explicitly instead of bypassing it. Give each independently editable draft a stable blocker ID.

`Field` supplies native label/help/error associations to its child control. `Button` defaults to `type="button"`; its busy state remains focusable, announces disabled state and blocks duplicate clicks. `Announcer` has one polite and one assertive region. Pass a stable unique event ID for each announcement so Strict Mode replay does not repeat it. Callers should generate a new ID for a new notification, even when its text repeats.

## API contracts and requests

`src/api/contracts.ts` defines the snake_case wire format. Checked-in Draft 7 schemas are generated with `npm run schemas:generate`. `schemas:check` rejects missing, stale and obsolete schemas. The recorded valid/invalid cases in `fixtures/contract-cases.json` contain synthetic users, playlists, tracks, URLs and tokens. AJV is test-only, with coercion, default insertion and property removal disabled.

`createApiClient` accepts only root-relative `/api/` paths, uses same-origin cookies, rejects redirects and attaches `X-CSRFToken` from the current in-memory signed-in session for unsafe methods. The envelope is checked before returning data. Essential session/operation fields and operation identity are validated at runtime; page DTOs remain typed and covered by shared contract fixtures.

`request<T>` returns a discriminated result: `{status: 'completed', data: T}` for ordinary successful responses, or `{status: 'accepted', operation}` for HTTP 202. DB-only settings/preferences writes remain completed responses. A queued Spotify write is accepted, then separately observed to its real terminal state. Callers own each user intent's idempotency key; the client does not invent keys or automatically replay writes. A network/body failure on an unsafe request marks admission unknown. Preserve that intent and reconcile it using the server's operation/idempotency workflow before offering another write.

401 invalidates the shared session without replaying the request. 409 exposes the server's conflict and optional busy operation ID. 429 preserves the largest authoritative numeric/date header or JSON retry hint. `pollOperation` shares one sequential read loop per client and ID; it observes queued, running and compensating states until succeeded, failed, rolled_back or needs_attention. Transient read retries are bounded, 429 waits honor the complete hint, and aborting an observer stops only observation. No abort/retry path issues a Spotify write. Terminal failures retain their rich result and recovery facts.

Session notices are consumed once. A signed-out session omits `csrf_token`. Settings GET/POST share `SettingsContext`. `triggered_by` is `manual`, `scheduler` or null when origin was not recorded. Activity execution detail preserves typed resources, bookkeeping and counts, with explicit unavailable detail. Library/picker projections share `PlaylistSummary`; `ReturnTarget` is an enum, not an arbitrary navigation URL.

## Static hosting boundary

The Vite development proxy forwards `/api`, `/login`, `/auth/google/callback`, `/spotify/connect`, `/spotify/callback`, `/logout` and `/health` to the local Flask API. The preview server enforces CSP with same-origin scripts, styles, fetches and fonts, Spotify image hosts, denied frames, nosniff, referrer policy and HSTS. There is no inline bootstrap, style attribute, CSS-in-JS runtime or CDN dependency. `security-headers.ts` is shared by preview and the Vercel output builder, so both emit the same policy. Dynamic API/authentication/health responses also carry browser and CDN `no-store` headers.

## Public pages and prerendering

`/`, `/terms` and `/privacy` are real production routes. The build renders their complete semantic HTML using the same React route tree as hydration, with `StaticRouterProvider` hydration data disabled. Scripts, CSS and fonts stay external. Known static documents hydrate; a SPA fallback received at a different route mounts the matching client page instead of trying to hydrate the landing HTML as another page.

`npm run build` now runs public-source generation, the theme generator, all TypeScript checks, a client bundle, a temporary server build, and `scripts/prerender.mjs`. Output includes `index.html`, `terms.html`, `privacy.html`, and equivalent `terms/index.html`/`privacy/index.html` aliases. This supports direct extensionless and trailing-slash public requests on the tested static preview. Host configuration must serve these public documents before its SPA fallback. `.prerender/` is temporary build tooling, never a deployed server. No runtime SSR service is needed.

`assets/legal/{terms,privacy}.html` remain authoritative. `npm run public:generate` preserves those literal fragments while escaping build-time `CONTACT_ADDRESS` in link/text contexts. The default is the owner’s published support address, defined in `scripts/public-contact.mjs`; an environment override remains supported. Unresolved contact placeholders fail generation. `public:check` rejects missing, stale and obsolete generated source. Browser fixtures use `support@example.invalid`.

Landing copy, five fictional sample tracks and the Raid/Drip/Rotate/Schedules walkthroughs are ported from the original Flask landing templates, using their existing recipes. No Spotify data or requests power the demonstration. It begins in the readable original order without JavaScript. Hydration reveals Preview Shuffle/Undo; those same occurrences reorder into the existing illustrative order and restore exactly. Animation reads shared motion tokens and reduced motion applies immediately. The native required consent checkbox and GET `/login` form work without JavaScript; enhancement disables Connect until consent is checked. Only `legal_consent` is submitted. An authoritative signed-in session at `/` navigates to the fixed local `/library`; query parameters cannot choose an arbitrary return destination.

`npm run test:public-browser` tests the production build on port 4174 in Chromium at 360/1440px, with a synthetic signed-out session supplied by the test runner. It checks actual raw HTML, no-JavaScript reading/navigation/native validation, hydration, legal copy, consent keyboard submission, exact login fields, route heading/title/current links, preview/undo, reduced motion, branding, artwork tokens, 44px targets and strict CSP. It writes public screenshots to `evidence/`. The separate foundation browser matrix still exercises its fixture build at 4173. Run them sequentially because both build the same `dist/` directory.

## Workshop

Find in playlist matches song, artist or album. Use #555 for a position and Return to matches after a jump.

In **Playlist tools → Playlist overview**, compare repeated songs by saved position, added date and neighbors. A run uses the first listed artist name. **Ignore suggestion** keeps that group as it is for this visit. **Show suggestion** brings the option back. Playback availability isn’t part of the Workshop data.

Preview removing just the displayed copy or moving one track past a different artist. Other checked tracks stay checked. A preview can refuse a change that would shift a held track or depend on uncertain copy identity. Removing one saved copy while keeping another can require replacing the playlist and resetting added dates. Check the consequences before applying. Undo and Redo include any associated Inbox or Archive staging. **Review changes** still comes before any Spotify save. Try the 555-track fixture at `/workshop/target?scenario=workshop-overview`.

Choose **Select tracks** or open one song’s Actions and choose **Select more**. Check the copies to move. Shift-click or Shift-Space adds a range. On touch, choose **Select through**, tap the other end and confirm the count. Find keeps all rows in playlist order and leaves the checks alone. Choose the count to see names, positions and copy numbers.

Choose **Move** and enter the first position in the finished playlist. Twelve songs moved to 251 occupy 251–262 in their previous playlist order. Check the neighboring songs before applying. Held copies cannot be checked, and the destination cannot include a currently held position. A manual move can cross a held song and change its number. The preview flags this before you apply.

The moved copies stay checked. Use **Show end** to inspect the other edge, or **Clear** to return to single-song controls and drag. Escape cancels a range or placement first. Undo restores the previous checks along with the song order. Try the two identical copies at positions 5 and 24 in fixture mode at `/workshop/target?scenario=workshop-section`.

Undo and Redo in the shared editing bar remember the last 20 moves, applied shuffles, Inbox groups and released Inbox links while this Workshop stays open. Redo uses the exact same copies, pending links and shuffle order without requesting another preview. An applied edit after Undo replaces the remaining Redo steps. Opening Review keeps history. Submitting a playlist save clears it immediately, even if the request fails.

Other additions, removals, Archive staging, lock changes, replacing or discarding the draft, losing access or leaving Workshop end that sequence. Refreshing an unchanged Inbox keeps edit history. Source-dependent history ends when a collection or Archive link changes, a staged find disappears, changes songs, or returns, or a released find changes songs or returns. A removal still has its own single Undo, including any associated local Archive staging. These controls make no Spotify writes and do not restore saved versions.

In the destination Workshop, open Inbox and choose Select finds. Check songs, then review the destination, any linked collection, and which songs will be added. Cancel keeps the checks. Done clears them. Confirming checks the pending IDs and collection again, then stages one local group in Inbox order. Seven reviewed finds can add six songs or even none. Undo returns all seven to the available list and removes only the added copies. Dismissal is a separate action.

Review changes checks the staged IDs again before saving. If a find is gone or changed, return to Inbox to release just that unsent link and keep its song. The release is undoable. Saving the playlist and completing any required cleanup resolves the reviewed finds. Checks and the local edit history stay in memory. Try `/workshop/target?scenario=workshop-sources-selection&tool=inbox` in fixture mode with pending IDs 1, 3, 5, 7, 9, 11 and 13.

The Workshop picker searches names locally. Switching reuses summaries for this account and workspace. The hub rechecks on entry and Refresh playlists requests a fresh list. A failed refresh labels the previous list.

The Workshop hub and playlist workspace share one occurrence draft, reviewed save pipeline and retained operation receipt. Named drafts, current-state inspection, snapshot restoration and visibility use the same task and navigation controls.

Select a song or choose Actions to use the shared editing bar. Move by one or enter a destination. Escape returns to that song. A lock takes effect immediately in raccoon.fm. The count and total time reflect the draft, with the total hidden if a duration is unavailable.

Use Add tracks and Preview shuffle directly in Workshop. Playlist tools groups shuffle options, track locks, imports, Inbox, Archive, routines, saved drafts, comparison, snapshots and playlist details. All draft changes return through the shared reviewed save pipeline.

Spotify requests reserve shared actor and playlist claims before admission. Uncertain replies retain their exact request body and key across page navigation. For a Workshop save, Check save status reads the original request using its key and digest. Neither this check nor an inspection of a linked playlist can resend an uncertain update.

Review changes shows exact draft edits before saving. Compare draft with Spotify makes a fresh read and never submits a request. Review save results opens the original operation, even when another draft is in progress. A matching order alone cannot resolve an uncertain save. With the synthetic fixture at `/workshop/target?scenario=workshop-sources-append-unknown`, remove one track, choose Remove and archive, then review and save. Move a remaining track and reopen Review save results to see the earlier Archive update alongside your newer draft.

Saved drafts store a versioned occurrence map alongside the URI list. The map binds positions to an ordered baseline and the intended order. Ambiguous dates require a snapshot observed with the same tracks. Added songs keep their stored titles and artist names. Updates and deletions require the displayed draft revision. A write receipt lets the browser check or retry the same request after a lost reply, including after reload in the same tab. Older drafts remain viewable. Loading an older order requires confirmation and refuses ambiguous copies. Drafts exclude locks and pending source changes.

For rollout, apply both additive migrations through `c85ca8307c16`, then roll out the API and drain older writers before deploying the web client. Older clients omit the required revision on update and delete. Keep a compatible client and API together. The previous API refuses to start against a newer Alembic head. Prefer a forward fix that retains both migrations, since downgrading would discard occurrence maps and draft write receipts.

Workshop Save freezes its target order and source continuations in one review. Verified target completion permits the first cleanup attempt. The queued target retains each reviewed Archive or Inbox request and its original key. Reopening the same playlist on the same account shows any unfinished steps under Review save results. Reopening never sends a write. Run reviewed cleanup continues the original request, and a fresh review after a confirmed failure links its new key to the same save. A source whose selection became ambiguous or changed version cannot be cleaned up automatically. When a replacement save is necessary, review explains that Spotify will reset added dates.

Owned operations with known unresolved effects can open a fresh restoration comparison. Confirmation queues the exact server-issued review and retains the same request key until admission is known; original receipts and drafts remain available throughout.

The Workshop inbox, archive, source configuration and routine panels share the occurrence draft and retained reviews. Source cleanup follows verified target saves, retains exact source bindings and IDs, and keeps uncertain outcomes visible without automatic write retries.

## Vercel build output

Use `web/` as the project root with Node 24. `vercel.json` installs the exact lockfile with `npm ci` and runs `npm run build:vercel`. Set `RAILWAY_API_URL` to the API’s HTTPS origin, without credentials, a path, query or fragment. The build rejects an absent or invalid origin. `CONTACT_ADDRESS` optionally overrides the published support address and is escaped before entering legal content.

The builder emits Build Output API v3 under `.vercel/output/` and copies only `dist/` into its `static/` directory. API, login, callback, logout and health rewrites run before public documents, filesystem lookup and SPA fallback. Terms and privacy remain prerendered documents. Missing asset and file paths return 404 instead of the application shell. No environment file, source tree, dependency directory or server bundle is copied.

Workshop preview uploads go directly to Railway so a 10,000-track JSON body can use Flask’s full 8 MiB limit. The rewrite removes reserved request and response headers. The other API rewrites run the Routing Middleware in `edge/visitor.ts` first. The build bundles it with Vite into one Edge Runtime module, `functions/visitor.func`. It sends the API the visitor's address in `X-Raccoon-Visitor-Authorization`, with `X-Raccoon-Origin-Authorization` set to `EDGE_ORIGIN_SECRET`, which it reads when it runs; a deployment without that variable sends neither. [Visitor address](../documentation/guides/production.md#visitor-address)

`Cache-Control`, `CDN-Cache-Control` and `Vercel-CDN-Cache-Control` are `no-store` on rewritten dynamic routes. Every response receives the shared strict CSP, denied framing, nosniff, referrer policy and HSTS. Scripts, styles and fonts are same origin; Spotify image hosts are allowed for images and image fetches. Release output refuses unresolved legal-contact placeholders, inline HTML behavior and fixture bundle markers.

```sh
RAILWAY_API_URL=https://api.example.invalid npm run build:vercel
npm run test:readiness-browser
```

The readiness browser matrix runs the production application at 360×800 and 1440×1000. Its test runner supplies fictional API responses; fixture code is excluded from the production bundle. It verifies actual HTTP preview headers against generated Vercel configuration, route landmarks, accessible control names, Chromium accessibility-tree output, keyboard focus, 44px targets, artwork attribution/radii, reduced motion, and absence of inline behavior or CSP violations. Screenshots and accessibility snapshots are written to `evidence/readiness/`. Accessibility-tree and live-region checks supplement a manual screen-reader review; they do not establish manual VoiceOver coverage.

Generated routing is checked locally against the documented Build Output API. Hosting verification must also exercise the real same-origin session, OAuth, CSRF and API forwarding after the projects are connected.
