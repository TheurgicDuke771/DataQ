# DataQ Accessibility Conformance Report — WCAG 2.1 edition (draft)

> **Internal draft, not published and not a conformance claim.** It follows the VPAT® 2.5
> (WCAG edition) layout. Each level below is the level the product reaches **once the fix pull
> requests listed under *Findings* are merged**; where `main` today falls short, the row says so.
> Until those merge, the marketing and docs copy keep claiming no conformance level. On publication the report moves to `docs/site/security/compliance/` without
> the ticket and pull-request references, which published docs never carry.

## Product information

| | |
|---|---|
| **Product** | DataQ web application (the React single-page app behind the frontend service) |
| **Version evaluated** | `main` at `25c9936ec` (after `v1.4.0`), and the same with the fix pull requests below merged together (branch `test/2520-sr-after`) |
| **Report date** | 2026-12-22 (draft) |
| **Scope** | Every route of the signed-in app: the dashboard, connections, suites, checks, results, runs and run comparison, assets, contracts, the seven admin pages, profile, 403 and 404, and the email-code sign-in screen. The public docs site and the marketing page are out of scope. |
| **Contact** | The project's issue tracker |

## Evaluation methods used

| Method | What it establishes | Where |
|---|---|---|
| **axe-core 4.14.1, every route, light and dark themes, desktop and a 390 px phone** | No `serious` or `critical` violation on any route; the baseline is empty and CI fails a PR that adds one. The sign-in screen is scanned in the email-code stack. | `frontend/e2e/a11y.spec.ts`, `frontend/e2e-otp/a11y.spec.ts`, `frontend/tests/a11y/` |
| **axe-core, every rule at every impact** (including `label-content-name-mismatch`) | The moderate and minor findings, and states the seeded CI data never reaches (unread notifications, a table filtered to no rows). | the evidence pass for this report |
| **Keyboard only**, Playwright 1.66 in Chromium, Firefox and WebKit | Tab and Shift+Tab reach every control on 26 routes and get back round with no loop or trap; focus alone never navigates; the flows in *Keyboard access* complete without a mouse. CI runs Chromium; all three engines were run for this report. | `frontend/e2e/wcag.spec.ts`, `frontend/e2e/keyboard.spec.ts` |
| **Focus visibility by screenshot** | Each Tab stop's pixels differ focused vs blurred: 13 routes in the evidence pass, one route per kind of control in CI. | `frontend/e2e/wcag.spec.ts` |
| **Resize, reflow, orientation, text spacing** | 200 % zoom (640 CSS px) and 320 px with no lost content and no sideways scroll; the SC 1.4.12 spacing at 1280 and 320 px; a phone in landscape. | `frontend/e2e/wcag.spec.ts`, `frontend/e2e/narrow-layout.spec.ts` |
| **Computed-colour measurement** | Control borders, the focus ring and small text, both themes. | `frontend/tests/a11y/tokens.test.ts` and the evidence pass |
| **Virtual Screen Reader** (`@guidepup/virtual-screen-reader` 0.33) in Chromium | What a reader is given for landmarks, headings, dialogs, field errors and saves, on every pull request. | `frontend/e2e/screen-reader.spec.ts` |
| **Real screen readers**, driven by Guidepup 0.41 (`@guidepup/playwright` 0.22), weekly in CI | What each reader actually says. NVDA and VoiceOver read the static demo build (those runners have no API); Orca reads the full stack, so it also covers what only a running API shows: starting a run, deleting, search, notifications, saving a check. Every transcript is kept as a CI artifact. | `frontend/e2e-sr/` |

Reader and browser combinations:

| Reader | Platform | Browsers | Notes |
|---|---|---|---|
| NVDA 2026.3.2 | Windows Server 2025 | Chrome for Testing 160, Firefox 162 (Playwright) | static demo |
| VoiceOver | macOS 15 | WebKit (Playwright's Safari engine), Chrome for Testing 160, Firefox 162 | static demo; WebKit stands in for Safari, which Guidepup cannot drive |
| Orca 50.3 | Ubuntu 26.04 | Chromium, Firefox 162 (Playwright) | full stack |

Not covered, because nothing automates them: Safari.app itself, branded Google Chrome and
Microsoft Edge, JAWS (commercial), and the mobile readers (TalkBack, iOS VoiceOver). Chrome for
Testing shares its engine and accessibility code with branded Chrome; Playwright's WebKit shares
Safari's engine but not the whole browser.

**Terms.** *Supports*: the functionality meets the criterion without known defects. *Partially
Supports*: some functionality does not. *Does Not Support*: most does not. *Not Applicable*: the
criterion does not apply.

## Findings

Every defect this pass found, and what fixes it. Each fix is an open pull request, reviewed and
green, not yet merged.

| Issue | Criteria | Found by | What was wrong | Fix |
|---|---|---|---|---|
| #3179 | 1.4.11 | colour measurement | Text-field, select and date-picker borders were 1.41 : 1 (light) and 1.83 : 1 (dark). | #3188: borders now 3.59 / 3.29 : 1 light and 3.65 / 3.99 : 1 dark (on surface / canvas) |
| #3180 | 1.4.10, 1.4.12 | Playwright at 320 px and with text spacing | Card headers clipped tags and overlapped buttons; cards ran 5–25 px past the edge; the check editor's buttons scrolled sideways; long asset names overflowed; suite cards cut their text to an ellipsis. | #3201: grids shrink to the viewport, long names wrap, card headers and button rows wrap |
| #3181 | 1.1.1, 1.3.1, 2.4.6, 4.1.2 | axe (all rules), accessibility tree, Virtual Screen Reader | Page titles were `h3` with no `h1` on 25 of 26 routes; the 404 had no heading; decorative icons were announced as images ("arrow-left, graphic"); the side navigation was not a navigation landmark; three tables had an unnamed header cell. | #3191 icons (156 image nodes → 40, each named); #3192 navigation landmark; #3193 one `h1` per page, `h2` sections; #3197 column header names |
| #3185 | 1.4.3 | the owner, in the dark theme | On the sign-in screen in dark mode, the email label, field and button lost contrast on the fixed light card. | #3186 |
| #3187 | 2.4.4, 4.1.2 | accessibility tree | Every run-result row's expand control was named "Expand row". | #3198: "Details for ‹check›" |
| #3189 | 1.4.3 | axe, with unread notifications | The unread count was white on #fa541c, below 4.5 : 1. | #3199: #d4380d, 4.8 : 1 |
| #3190 | 1.4.3 | axe, on a comparison filtered to no rows | A table's plain "no rows" text was drawn in the disabled-text colour. | #3200: the muted text colour |
| #3194 | 2.4.3, 4.1.2 | Orca | A drawer opened with focus outside its dialog, so no reader announced it. | #3196: focus moves into the drawer's dialog |
| #3202 | 4.1.3 | Orca | Save and error toasts were not announced: Orca does not read an alert inserted into the page. | #3204: toasts are said through live regions present from the first render; success politely, warnings and errors assertively, each once |
| #3203 | 2.4.3 | Orca | After a page change focus moved to `main`, so the reader did not say which page it was. | #3205: focus moves on to the new page's `h1` |
| #3206 | 4.1.2 | Orca, keyboard | The side navigation was an ARIA menu that ignored arrow keys. | #3207: a list of links, the current page marked `aria-current` |
| #3210 | 2.2.2 | a review of everything that updates on its own | The Results page reloads both runs tables every 30 seconds once Pipeline runs has been opened, with no way to pause. | #3211: a "Refresh every 30 s" switch |
| #3212 | 2.4.6, 3.2.4 | a comparison of every button and link name across the 26 routes | Buttons repeated on every row had one name each (Test, Transfer, Delete, Offboard, Run now, Copy), so a reader's button list could not tell the rows apart. | #3213: each names its row, with the environment where two connections share a name, and an e2e guard against repeats |
| #3195 | — | Virtual Screen Reader | Raised against the charts, then closed: each chart is named from its title, has a Table view, and is one Tab stop. | none needed |

## Keyboard access

Everything below is checked by a test that drives the keyboard alone (`keyboard.spec.ts`,
`wcag.spec.ts`), in Chromium in CI and in Chromium, Firefox and WebKit for this report.

- **Skip link.** The first Tab stop on every route is "Skip to content", and it lands focus on
  the page.
- **Every control is reachable.** On all 26 routes, Tab reaches every control and comes back
  round to the start; Shift+Tab walks back. No route traps focus, and moving focus never navigates
  or opens anything.
- **Focus is always visible.** Each Tab stop looks different focused than blurred, including
  checkboxes and selects whose ring is drawn on a wrapper. The ring is 6.29 : 1 (light) and
  5.8 : 1 (dark) against the surface, and 5.76 and 6.34 : 1 against the canvas. A truncated
  asset name keeps a whole ring.
- **Page changes.** After a link or a navigation item, focus moves to the new page's `h1`
  (#3205), so a reader says the page's name. A run opens at its top, and Back returns to where
  the list was left. Every page sets its own document title.
- **Side navigation.** A list of links in a navigation landmark named "Main": Tab steps through
  it, Enter follows a link, and the current page is marked (#3207).
- **Tables and lists.** A run or asset opens from its table row by keyboard; a click on the row
  opens it once. Each row's expand control names its row (#3198). A suite opens from the master
  list and focus stays in the list.
- **Dialogs and drawers.** A dialog opens on its first field and gives focus back to the control
  that opened it; Escape closes it. A drawer opens with focus inside it (#3196) and keeps it
  there: past its last control, Tab goes to the browser's own toolbar and then back into the
  drawer, never to the page behind.
- **Menus and tabs.** "Compare with…" and the row menus open and pick by keyboard; picking from
  a menu whose button sits in a tooltip leaves focus on the button; a menu opened by hover does
  not move focus. Tab bars follow the ARIA tabs pattern: arrow keys move between tabs and focus
  stays on the bar.
- **Saves keep focus.** A switch that saves at once keeps focus through each save; dismissing a
  detection moves focus to the "Restore" button that replaces it; a multi-step panel starts on
  its first field and ends inside the panel.
- **Command palette.** Ctrl+K or ⌘K opens it, arrow keys move through the results, Enter opens
  one, and Escape closes it and returns focus to the button that opened it.
- **Tooltips.** A tooltip shows on focus as well as hover, stays while the pointer moves onto it,
  and closes on Escape with focus left in place.
- **Charts and lineage.** A chart is one Tab stop; its arrow keys step through the data points'
  tooltips, and its Chart/Table switch shows every value as a table. Lineage graph nodes are
  buttons that open on Enter or Space.
- **Pausing updates.** The Results page's 30-second refresh has a switch, reached by Tab and
  toggled by Space (#3211).
- **Shortcuts.** The only shortcut is Ctrl/⌘+K, which needs a modifier (2.1.4).

## What the screen readers said

Quoted from the CI transcripts. "Before" is `main`; "after" is `main` with every fix merged.

| | NVDA (Chrome, Firefox) | VoiceOver (Chrome, Firefox, WebKit) | Orca (Chromium, Firefox) |
|---|---|---|---|
| **Navigation, before** | "complementary landmark, menu, dashboard, graphic, menu item" | "complementary" | "complementary content. menu. dashboard Dashboard" |
| **Navigation, after** | "Main, navigation landmark, list, with 7 items, Dashboard, link" | "Main navigation" | "navigation Main. List with 7 items. Dashboard. link. (Current page)" |
| **Headings, before** | "Admin, heading, level 3", then "no next heading" | "heading level 3 Admin", then "Last heading" | "Admin. heading 3", then "Wrapping to top" |
| **Headings, after** | "Admin, heading, level 1", then "General, heading, level 2", "Notification channels…", "LLM provider…" | "heading level 1 Admin", then "heading level 2 General", "Notification channels"… | "Admin. heading 1", then "General. heading 2"… |
| **An icon button, before → after** | "arrow-left, graphic, button" → "Assets, button" | | "plus New channel. button" → "New channel. button" |
| **Dialog** | "New channel, dialog. Close, button… Channel name, edit" | WebKit: "New channel web dialog with 4 items Close button. Channel name edit text"; Chrome and Firefox: "Channel name edit text" | "New channel… Close. button. form. Channel name. entry" |
| **Field in error** | "Name, edit, required, invalid entry, Please enter Name" | "Name Please enter Name required invalid data edit text" | "Name. entry… required. invalid entry. Please enter Name" |
| **Starting a run** (full stack) | | | "Run queued." |
| **Saving a check, before → after** (full stack) | | | "Save. button. loading Save", then nothing → "Suites. heading 1. order_id not null: saved" |
| **Opening a page, after** (full stack) | | | "Edit check. heading 1. Edit “order_id not null”" |
| **Delete** (full stack) | | | "Delete “Orders quality”? Deletes 4 checks, … This cannot be undone. Cancel. button"; Escape returns to "Delete. button" |
| **Search** (full stack) | | | "Search DataQ. editable combo box… opens listbox", then the results as they arrive |
| **Notifications drawer, before → after** (full stack) | | | Firefox: nothing on open → the drawer's heading and contents |

All seven reader and browser jobs passed on both the before and the after run. VoiceOver in
WebKit read the same outline as in Chrome and Firefox ("Main navigation", "heading level 1
Admin", then "heading level 2 General"…).

Reader behaviour that is not a product defect:

- Orca in Firefox does not move between landmarks with its landmark key in this setup; it stays
  on the banner. Orca in Chromium, and NVDA and VoiceOver in Firefox, do move between them. The
  landmark test is marked as a known failure for that one combination.
- VoiceOver in Chrome and Firefox announces a dialog by its first field, not by the dialog's
  name; in WebKit, and in NVDA and Orca, the name is said. On the macOS runner, a system Quick
  Note window also interrupts in Chrome.
- Guidepup moves a reader into the page by clicking its middle, which on the dashboard and the
  suites catalogue opened a card. The tests now swallow that one click, so each transcript reads
  the page it names.

## Table 1: Success Criteria, Level A

| Criteria | Conformance Level | Remarks and Explanations |
|---|---|---|
| 1.1.1 Non-text Content | Supports | Decorative icons are hidden from assistive technology; an icon that is the only content of a control is named. Charts are named from their title, describe themselves and offer a Table view; decorative background art is hidden. axe `image-alt`, `svg-img-alt`, `role-img-alt` pass. *Main today: Partially Supports — decorative icons are announced as images (#3181).* |
| 1.2.1 Audio-only and Video-only (Prerecorded) | Not Applicable | The app has no audio or video. |
| 1.2.2 Captions (Prerecorded) | Not Applicable | No video. |
| 1.2.3 Audio Description or Media Alternative (Prerecorded) | Not Applicable | No video. |
| 1.3.1 Info and Relationships | Supports | Every page has one `h1` and its sections are `h2`; the side navigation is a navigation landmark holding a list of links; every table column header is named; fields have labels. NVDA, VoiceOver and Orca all read this outline. *Main today: Partially Supports — page titles are `h3` with no `h1`, the 404 has no heading, the navigation is not a landmark, and three tables have an unnamed header (#3181).* |
| 1.3.2 Meaningful Sequence | Supports | Reading and Tab order is skip link, banner, navigation, then the page top to bottom, in every reader's landmark walk. |
| 1.3.3 Sensory Characteristics | Supports | The interface copy was reviewed: no instruction depends on shape, size, position or colour. "Above" and "below" in check settings refer to numeric thresholds. |
| 1.4.1 Use of Color | Supports | Status and severity carry an icon and text as well as colour; failed bars in charts are hatched; links in running text are underlined (`tests/a11y/tokens.test.ts`). |
| 1.4.2 Audio Control | Not Applicable | No audio. |
| 2.1.1 Keyboard | Supports | See *Keyboard access*: every control on every route by Tab, and every flow tested completes without a mouse. |
| 2.1.2 No Keyboard Trap | Supports | On every route Tab gets back round to the start and Shift+Tab walks back; dialogs, drawers and the command palette close on Escape and return focus. A chart is one Tab stop. A focus loop fails `wcag.spec.ts`. |
| 2.1.4 Character Key Shortcuts | Supports | The only shortcut is Ctrl/⌘+K, which needs a modifier. |
| 2.2.1 Timing Adjustable | Supports | A session lasts 24 hours by default (the 20-hour exception). The emailed sign-in code expires after 10 minutes; another can be sent at once and nothing is lost. |
| 2.2.2 Pause, Stop, Hide | Supports | Nothing moves or blinks. The only content that updates on its own beside other content, the Results page's runs tables, can be paused with "Refresh every 30 s". Not counted: the run-progress dialog (the user starts it, and watching the run is the activity), the sign-in "Resend code in N s" countdown (user-started, on a disabled button, not announced), the unread count (a status, once a minute) and the suite snooze labels. *Main today: Partially Supports — the refresh cannot be paused (#3210).* |
| 2.3.1 Three Flashes or Below Threshold | Supports | Nothing flashes. |
| 2.4.1 Bypass Blocks | Supports | The first Tab stop is a skip link to the page content, and the page has banner, navigation and main landmarks. |
| 2.4.2 Page Titled | Supports | Every route sets a distinct, descriptive title, e.g. "Orders quality · Suite · DataQ", "Not found · DataQ". |
| 2.4.3 Focus Order | Supports | Tab order follows the visual order. Dialogs open on their first field and return focus to their opener; drawers open with focus inside them; a page change moves focus to the new page's `h1`. *Main today: Partially Supports — drawers open with focus outside their dialog (#3194), and a page change leaves focus on `main` (#3203).* |
| 2.4.4 Link Purpose (In Context) | Supports | axe `link-name` passes; row links carry the row's name; row actions and expand controls name their row ("Edit order_id not null", "Details for order_id not null"). *Main today: every expand control is "Expand row" (#3187).* |
| 2.5.1 Pointer Gestures | Supports | Nothing needs a path or multipoint gesture: the lineage graph has no pan or zoom, and the file drop area also opens a file chooser on click. |
| 2.5.2 Pointer Cancellation | Supports | Controls act on the up event (click); the app has no pointer-down action (one `mousedown` handler only keeps focus in the command palette). |
| 2.5.3 Label in Name | Supports | axe `label-content-name-mismatch` finds nothing on any route. |
| 2.5.4 Motion Actuation | Not Applicable | Nothing responds to device motion. |
| 3.1.1 Language of Page | Supports | `<html lang="en">` on every route. |
| 3.2.1 On Focus | Supports | Moving focus never navigates or opens anything unasked on any route (`wcag.spec.ts`). A tooltip on focus is not a change of context. |
| 3.2.2 On Input | Supports | No select, radio, switch or field navigates or opens anything when its value changes. Filters narrow the list in place; tab bars change the panel under them and keep focus on the bar. |
| 3.3.1 Error Identification | Supports | A form submitted with missing fields marks each one invalid and describes it with its error, and all three readers say it ("Name, edit, required, invalid entry, Please enter Name"). |
| 3.3.2 Labels or Instructions | Supports | Every field has a visible label (axe `label` passes); required fields are marked. |
| 4.1.1 Parsing | Supports | For content in HTML this is always met (WCAG 2.1 errata; removed in WCAG 2.2). |
| 4.1.2 Name, Role, Value | Supports | axe passes for names, roles and states on every route. The side navigation is a list of links with the current page marked; each expand control names its row; a drawer exposes a named dialog with focus in it. *Main today: Partially Supports — the navigation is an ARIA menu that ignores arrow keys (#3206), and every expand control has the same name (#3187).* |

## Table 2: Success Criteria, Level AA

| Criteria | Conformance Level | Remarks and Explanations |
|---|---|---|
| 1.2.4 Captions (Live) | Not Applicable | No live media. |
| 1.2.5 Audio Description (Prerecorded) | Not Applicable | No video. |
| 1.3.4 Orientation | Supports | Nothing locks the orientation; a phone held sideways (844 × 390) gets the app. |
| 1.3.5 Identify Input Purpose | Supports | The sign-in fields declare `autocomplete="email"` and `"one-time-code"`. Nothing else collects information about the user. |
| 1.4.3 Contrast (Minimum) | Supports | axe `color-contrast` passes on every route in both themes, including with unread notifications and with a table filtered to no rows. *Main today: Partially Supports — the sign-in form in dark mode (#3185), the unread count (#3189) and a table's no-rows text (#3190) fall short.* |
| 1.4.4 Resize Text | Supports | At 200 % (640 CSS px) no route scrolls sideways and no text is cut. |
| 1.4.5 Images of Text | Supports | The only image of text is the DataQ logo. |
| 1.4.10 Reflow | Supports | At 320 px no route scrolls sideways, and on the nine routes with the widest content nothing that holds text or can be operated runs past the edge (`narrow-layout.spec.ts`). *Main today: Partially Supports — see #3180.* |
| 1.4.11 Non-text Contrast | Supports | Field borders are at least 3.29 : 1 in both themes; the focus ring is at least 5.76 : 1. *Main today: Does Not Support — field borders are 1.41 : 1 (light) and 1.83 : 1 (dark) (#3179).* |
| 1.4.12 Text Spacing | Supports | With the criterion's spacing applied, no text is clipped or overlaps at 1280 or 320 px; suite cards wrap instead of cutting their text. *Main today: Partially Supports — suite cards end in an ellipsis (#3180).* |
| 1.4.13 Content on Hover or Focus | Supports | A tooltip stays while the pointer moves onto it and while its trigger has focus, and closes on Escape with focus left in place. Every tooltip is the same component. |
| 2.4.5 Multiple Ways | Supports | The side navigation, the command palette (search by name), and links between related pages (asset ↔ suite ↔ run). |
| 2.4.6 Headings and Labels | Supports | Each page's `h1` names it and its `h2`s name its sections; labels describe their fields; a button repeated on each row names its row. *Main today: Partially Supports — heading levels do not follow the outline, the 404 has no heading (#3181), and row buttons share one name (#3212).* |
| 2.4.7 Focus Visible | Supports | Every Tab stop looks different focused than blurred, on 13 routes, and in CI on one route per kind of control. |
| 3.1.2 Language of Parts | Supports | All text is English; user data (table and column names) is shown as entered. |
| 3.2.3 Consistent Navigation | Supports | One shell on every route: the same header, side navigation and order. |
| 3.2.4 Consistent Identification | Supports | Every button and link name on the 26 routes was compared. The shared actions have one name, icon and style wherever they appear: Delete (danger, always confirmed), Edit (a pencil on inline field edits), Run on a suite and Run now on Results (primary, play icon), Share (the suite page only), Download (a download icon, for a run report or a contract file). Export is a different function from Download and named apart: it writes the suite as a document Import reads back. Buttons repeated per row name their row (#3212). |
| 3.3.3 Error Suggestion | Supports | Field errors say what is needed; API refusals name the field and the reason. |
| 3.3.4 Error Prevention (Legal, Financial, Data) | Supports | Deleting a connection, suite, check, schedule, member, notification channel or API key asks first, and the confirmation says what goes with it ("Deletes 4 checks, 4 runs and 8 results. This cannot be undone."). Nothing legal or financial is transacted. |
| 4.1.3 Status Messages | Supports | Saves, warnings and errors are announced without moving focus, through live regions present from the first render: success politely, warnings and errors assertively. Run progress is a polite status region; Orca says "Run queued.". *Main today: Partially Supports — Orca does not announce toasts (#3202).* |

## Open items before publication

1. **Merge the fixes.** In this order; the conflicts between them are mechanical (import lines,
   the shared stylesheet, the Results header): #3186, #3188, #3199, #3200, #3191, #3192 → #3207,
   #3193 → #3205, #3196, #3197 → #3198, #3201, #3204, #3211, #3209 (a test-timing fix), #3213. Then the test pull requests #3183
   (Virtual Screen Reader) and #3184 (real readers), with their known-failure marks removed now
   that the fixes are in.
2. **Re-run the reader lane on `main`** after the merges, and check the transcripts match the
   "after" column.
3. **Publish**: under `docs/site/security/compliance/`, add it to the nav, drop the ticket and
   pull-request references, and change the marketing card and docs-landing row to the level the
   report supports.

## Legal disclaimer

This report describes the product as evaluated on the date above. It is provided for
information and is not a warranty.
