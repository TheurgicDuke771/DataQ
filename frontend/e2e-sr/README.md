# Real screen readers

`screen-readers.spec.ts` drives a real screen reader through a few DataQ screens with
[Guidepup](https://www.guidepup.dev/): NVDA on Windows, VoiceOver on macOS and Orca on Linux,
whichever the machine has. It records what each reader says to
`test-results/screen-readers/spoken/<reader>-<case>.json`, the evidence behind the conformance
report's screen-reader rows. Its assertions are only the few that hold in all three readers'
wording: the main landmark, a reachable heading, a dialog's name when it opens, and a field's
error when focus reaches it.

The model of a screen reader that runs on every PR is `e2e/screen-reader.spec.ts` (the Virtual
Screen Reader). This lane is the real thing, so it runs weekly and on a manual CI run, not in
`pnpm e2e`.

| Where              | Reader    | Browsers                                              | App                    | Specs                    |
| ------------------ | --------- | ----------------------------------------------------- | ---------------------- | ------------------------ |
| CI, `windows-2025` | NVDA      | Chrome for Testing, Firefox                           | this run's built demo  | `screen-readers.spec.ts` |
| CI, `macos-15`     | VoiceOver | WebKit (Safari's engine), Chrome for Testing, Firefox | this run's built demo  | `screen-readers.spec.ts` |
| CI, `ubuntu-26.04` | Orca      | Chrome for Testing, Firefox                           | the full stack, seeded | both                     |
| Your machine       | Orca      | Chrome for Testing, Firefox                           | a local full stack     | both, via `orca/run.sh`  |

`full-stack.spec.ts` covers what the demo cannot: a run starting, a delete confirmation, search,
notifications, a run's results and saving a check. It runs only with `SR_FULL_STACK=1`.
Guidepup's fixture finds the browser window by engine, so branded Chrome, Edge and Safari itself
are out of reach; the engines are the same.

Each CI job uploads its transcripts as the `screen-reader-<reader>[-<browser>]` artifact.

## Orca locally

Orca runs in an Ubuntu 26.04 container, so nothing on the host changes:

```bash
scripts/docs/capture-stack.sh start   # dev-bypass stack on :3001
frontend/e2e-sr/orca/run.sh           # extra arguments go to `playwright test`
```

The container forwards its own `127.0.0.1:3001` to the host, so the browser loads the app as
localhost. `SR_PORT` picks another port. Running NVDA or VoiceOver on your own machine needs the
setup Guidepup documents, which changes the OS's accessibility and automation permissions;
CI's runners have it built in.

## What the readers need

- The reader presses keys through the OS (`screenReader.press`): Orca follows real key events,
  not focus moved by a script.
- `navigateToWebContent()` after each page load puts the reader in the page.
- Chromium starts with `--force-renderer-accessibility`: it builds its accessibility tree only
  if a reader is running when it starts, and the browser starts before the first test's reader.
