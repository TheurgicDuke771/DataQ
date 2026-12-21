# DataQ Accessibility Conformance Report — WCAG 2.1 edition (draft)

> **Internal draft, not published and not a conformance claim.** It follows the VPAT® 2.5
> (WCAG edition) layout. Every row records what automated scans and browser-driven tests
> established. The screen-reader pass (NVDA on Windows, VoiceOver on macOS) has not been
> done: until it is, no row may be read as a claim, and the marketing and docs copy keep
> claiming no conformance level. When the pass is recorded and the open failures are fixed or
> stated as exceptions, the report moves to `docs/site/security/compliance/` without the
> ticket references, which published docs never carry.

## Product information

| | |
|---|---|
| **Product** | DataQ web application (the React single-page app behind the frontend service) |
| **Version evaluated** | `main` at `25c9936ec`, after the `v1.4.0` release |
| **Report date** | 2026-12-21 (draft) |
| **Scope** | Every route of the signed-in app: the dashboard, connections, suites, checks, results, runs and run comparison, assets, contracts, the seven admin pages, profile, 403 and 404. The email-code sign-in screen is covered by the axe scan only. The public docs site and the marketing page are out of scope. |
| **Contact** | The project's issue tracker |

## Evaluation methods used

| Method | What it establishes | Where |
|---|---|---|
| **axe-core 4.14 scan, every route, light and dark themes, desktop and a 390 px phone** | No `serious` or `critical` violation on any route; the baseline is empty. CI fails a PR that adds one. | `frontend/e2e/a11y.spec.ts`, `frontend/e2e-otp/a11y.spec.ts`, `frontend/tests/a11y/` |
| **axe-core, every rule at every impact** (incl. `label-content-name-mismatch`), every route | The moderate and minor findings below. | the evidence pass for this report |
| **Keyboard-only traversal, every route** (Chromium via Playwright 1.66) | Tab and Shift+Tab reach every control and get back round with no loop or trap; focus alone never navigates. | `frontend/e2e/wcag.spec.ts` |
| **Focus visibility by screenshot** | On each Tab stop, the control's pixels differ focused vs blurred. Checked on 13 routes during the evidence pass; four (one per kind of control) in CI. | `frontend/e2e/wcag.spec.ts` |
| **Resize, reflow, orientation, text spacing** | At 640 px (200 % of 1280) no route scrolls sideways; 320 px and the SC 1.4.12 spacing were measured per route; a phone in landscape works. | `frontend/e2e/wcag.spec.ts`, `frontend/e2e/narrow-layout.spec.ts` |
| **Focus management and announcements** | Dialogs open on their first field and return focus; saves announce through `role="alert"`; run progress through `role="status"`; the command palette works by keys. | `frontend/e2e/keyboard.spec.ts` |
| **Computed-colour measurement** | Control-border contrast, both themes. | the evidence pass for this report |
| **Not yet done: screen readers** | What NVDA and VoiceOver announce for landmarks, headings, tables, dialogs, live regions and charts. A browser's accessibility tree is what a screen reader is given, but only a screen reader shows what it says. | to be recorded per row |

**Terms.** *Supports*: the functionality meets the criterion without known defects. *Partially
Supports*: some functionality does not. *Does Not Support*: most does not. *Not Applicable*:
the criterion does not apply. In this draft, a level written **(pending SR)** is what the
browser evidence shows, waiting on the screen-reader pass; **Needs review** marks a row nobody
has evaluated yet.

## Table 1: Success Criteria, Level A

| Criteria | Conformance Level | Remarks and Explanations |
|---|---|---|
| 1.1.1 Non-text Content | Supports (pending SR) | axe `image-alt`, `svg-img-alt`, `role-img-alt` pass on every route. Charts carry an SVG title and description, and the Quality Trends chart has a table view. Decorative background art is hidden from assistive technology. |
| 1.2.1 Audio-only and Video-only (Prerecorded) | Not Applicable | The app has no audio or video. |
| 1.2.2 Captions (Prerecorded) | Not Applicable | No video. |
| 1.2.3 Audio Description or Media Alternative (Prerecorded) | Not Applicable | No video. |
| 1.3.1 Info and Relationships | Partially Supports | Form fields have labels and tables have headers (axe passes). Exceptions (#3181): page titles are `h3` with no `h1` on 25 of 26 routes, and some pages put `h2` below that `h3`; the 404 page has no heading; the side navigation is two `role="menu"` lists in an `<aside>`, not a navigation landmark; three tables have an empty header cell (expand and actions columns). |
| 1.3.2 Meaningful Sequence | Supports (pending SR) | The reading and Tab order is skip link, header, side navigation, then the page, top to bottom (recorded per route). |
| 1.3.3 Sensory Characteristics | Needs review | No instruction found that relies on shape, size or position alone, but the copy has not been reviewed for this. |
| 1.4.1 Use of Color | Supports | Status and severity carry an icon and text as well as colour; links in running text are underlined (`tests/a11y/tokens.test.ts`). |
| 1.4.2 Audio Control | Not Applicable | No audio. |
| 2.1.1 Keyboard | Supports (pending SR) | Every control on every route is reached by Tab, and the flows in `keyboard.spec.ts` (open runs, assets and suites, compare runs, dialogs, menus, the command palette, saves) complete without a mouse. The lineage graph's nodes open by Enter or Space. |
| 2.1.2 No Keyboard Trap | Supports | On every route, Tab gets back round to the start and Shift+Tab walks back; dialogs and the command palette close on Escape and return focus. A focus loop makes `wcag.spec.ts` fail. |
| 2.1.4 Character Key Shortcuts | Supports | The only shortcut is Ctrl/⌘+K (command palette), which needs a modifier. |
| 2.2.1 Timing Adjustable | Supports | A session lasts 24 hours by default (the 20-hour exception). The emailed sign-in code expires after 10 minutes; another can be sent at once, and no data is lost. Review the code expiry against the criterion in the final pass. |
| 2.2.2 Pause, Stop, Hide | Needs review | Nothing moves or blinks for more than five seconds. A running run's progress updates on its own; whether that is "auto-updating" content needing a pause control has not been judged. |
| 2.3.1 Three Flashes or Below Threshold | Supports | Nothing flashes. |
| 2.4.1 Bypass Blocks | Supports | The first Tab stop is a skip link to the page content (`keyboard.spec.ts`). The missing navigation landmark (1.3.1) does not affect this criterion. |
| 2.4.2 Page Titled | Supports | Every route sets a distinct, descriptive title, e.g. "Orders quality · Suite · DataQ", "Not found · DataQ" (`keyboard.spec.ts`). |
| 2.4.3 Focus Order | Supports (pending SR) | Tab order follows the visual order; dialogs open on their first field and return focus to the control that opened them. |
| 2.4.4 Link Purpose (In Context) | Supports (pending SR) | axe `link-name` passes; row links carry the row's name; row actions name their row ("Edit order_id not null"). |
| 2.5.1 Pointer Gestures | Needs review | No multipoint or path gesture is known to be required; the lineage graph's pan and zoom have not been checked for a single-pointer alternative. |
| 2.5.2 Pointer Cancellation | Supports | Controls act on click, the up event; the app source has no pointer-down action (one `mousedown` handler only keeps focus in the command palette). |
| 2.5.3 Label in Name | Supports | axe `label-content-name-mismatch`, enabled for this pass, finds nothing on any route. |
| 2.5.4 Motion Actuation | Not Applicable | Nothing responds to device motion. |
| 3.1.1 Language of Page | Supports | `<html lang="en">` on every route. |
| 3.2.1 On Focus | Supports | Moving focus never navigates or opens anything unasked on any route (`wcag.spec.ts`). Tooltips that appear on focus are not a change of context. |
| 3.2.2 On Input | Needs review | Filters update the list in place, which is not a change of context. Every select and switch has not been checked. |
| 3.3.1 Error Identification | Supports (pending SR) | A form submitted with missing fields marks each `aria-invalid` and describes it with the error text ("Please enter Name") (`wcag.spec.ts`). |
| 3.3.2 Labels or Instructions | Supports | Every field has a visible label (axe `label` passes); required fields are marked. |
| 4.1.1 Parsing | Supports | For content in HTML this is always met (WCAG 2.1 errata; removed in WCAG 2.2). |
| 4.1.2 Name, Role, Value | Partially Supports | axe passes for names, roles and states on every route. Exception (#3181): the side navigation is exposed as `role="menu"` (an application menu) instead of a list of links in a navigation landmark. |

## Table 2: Success Criteria, Level AA

| Criteria | Conformance Level | Remarks and Explanations |
|---|---|---|
| 1.2.4 Captions (Live) | Not Applicable | No live media. |
| 1.2.5 Audio Description (Prerecorded) | Not Applicable | No video. |
| 1.3.4 Orientation | Supports | Nothing locks the orientation; a phone held sideways (844 × 390) gets the app (`wcag.spec.ts`). |
| 1.3.5 Identify Input Purpose | Supports | The sign-in fields declare `autocomplete="email"` and `"one-time-code"`. Nothing else collects information about the user. |
| 1.4.3 Contrast (Minimum) | Supports | axe `color-contrast` passes on every route in both themes. |
| 1.4.4 Resize Text | Supports | At 200 % (640 CSS px), no route scrolls sideways and no text is cut (`wcag.spec.ts`). |
| 1.4.5 Images of Text | Supports | The only image of text is the DataQ logo. |
| 1.4.10 Reflow | Partially Supports | At 320 px the page never scrolls sideways, but inside it (#3180): the Admin → Integrations card header clips its tags and overlaps its button (content lost); the Connections and Suites cards end 5–25 px past the edge; the check editor's button row needs a sideways scroll; long asset names in the tree run past the edge. |
| 1.4.11 Non-text Contrast | Does Not Support | Text-field, select and date-picker borders are 1.41 : 1 (light) and 1.83 : 1 (dark) against their background, below 3 : 1 (#3179). The focus ring and other control states were not measured. |
| 1.4.12 Text Spacing | Partially Supports | With the criterion's spacing applied, no text overlaps or is cut except on the Suites cards: the connection line and description end in an ellipsis with no way to read the rest on the card (#3180). Measured by what clips once the spacing is applied, per route. |
| 1.4.13 Content on Hover or Focus | Supports | A tooltip stays while the pointer moves onto it and while its trigger has focus, and closes on Escape with focus left in place (`wcag.spec.ts`). Every tooltip is the same component. |
| 2.4.5 Multiple Ways | Supports | The side navigation, the command palette (search by name), and links between related pages (asset ↔ suite ↔ run). |
| 2.4.6 Headings and Labels | Partially Supports | Labels describe their fields. Heading levels do not match the page outline, and the 404 page has no heading (#3181). |
| 2.4.7 Focus Visible | Supports | Every Tab stop on 13 routes looked different focused than blurred, including checkboxes and selects whose ring is drawn on a wrapper (`wcag.spec.ts`). |
| 3.1.2 Language of Parts | Supports | All text is English; user data (table and column names) is shown as entered. |
| 3.2.3 Consistent Navigation | Supports | One shell on every route: the same header, side navigation and order. |
| 3.2.4 Consistent Identification | Needs review | The shared actions (Run, Edit, Delete, Share, Export) look consistent, but no systematic comparison has been made. |
| 3.3.3 Error Suggestion | Supports (pending SR) | Field errors say what is needed; API refusals name the field and the reason (a 422 names it). |
| 3.3.4 Error Prevention (Legal, Financial, Data) | Supports (pending review) | Deleting a connection, suite, check, schedule, member, notification channel or API key asks for confirmation first; other deletes have not each been checked. Nothing legal or financial is transacted. |
| 4.1.3 Status Messages | Supports (pending SR) | Saves and errors are announced through `role="alert"` without moving focus; run progress through a polite `role="status"` region present from the first render. |

## Open items before publication

1. **Screen-reader pass**: NVDA + Firefox or Chrome on Windows, and VoiceOver + Safari on
   macOS, over every route. Record what is announced for the shell and landmarks, headings,
   each table, each dialog and drawer, the run-progress region, toasts, and the charts. Turn
   each "(pending SR)" into a level, and note anything new.
2. **Needs review rows**: 1.3.3, 2.2.2, 2.5.1, 3.2.2, 3.2.4.
3. **Failures to fix or state as exceptions**: #3179 (1.4.11), #3180 (1.4.10, 1.4.12),
   #3181 (1.3.1, 2.4.6, 4.1.2).
4. **Then publish**: under `docs/site/security/compliance/`, add it to the nav, drop the
   ticket references, and update the marketing card and docs-landing row to state exactly
   the level the report supports.

## Legal disclaimer

This report describes the product as evaluated on the date above. It is provided for
information and is not a warranty.
