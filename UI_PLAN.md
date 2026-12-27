# AgentBox Flight Recorder: frontend plan

This expands section 9 of `PLAN.md`. Put it beside that file. Build the page in
Stage 3 and connect website approvals in Stage 4. Where the two files differ
about the page, follow this one.

## 1. What to match

Keep the look and behaviour of the approved mockup.

| Reference | Shows |
| --- | --- |
| `docs/ui/1-waiting.png` | Whole page, with a website request waiting |
| `docs/ui/2-allowed.png` | After the owner allows the website |
| `docs/ui/3-undo-confirm.png` | The undo confirmation |
| `docs/ui/4-restored.png` | After the undo, with file differences |
| `docs/mockup/Main.dc.html` | Exact styles, wording and logic |

The page is built, so these files are now only in the git history, at the Stage 4 commit.

The mockup file needs its own viewer and won't work if opened directly. Read it
as source. Reuse its diff, bar height and "undone" logic, but not its `x-dc` tags,
`{{ }}` placeholders or sample data.

**The mockup shows a happy path.** Section 6 lists real states it leaves out.

## 2. How to build it

- One file, `agentbox/timeline.html`, with its CSS and JavaScript inside. Plain
  JavaScript, no framework, no build step, nothing loaded from the internet.
- `serve` returns it at `GET /`. Include it as package data in `pyproject.toml`.
- Create elements with `document.createElement` and set text with `textContent`.
  Never use `innerHTML`, `insertAdjacentHTML` or `eval`. Commands, output, file
  names and host names all come from an untrusted sandbox.
- Send a new random nonce on each response, and put it on the one `<style>` and
  one `<script>` tag:

```text
Content-Security-Policy: default-src 'none'; style-src 'nonce-X'; script-src 'nonce-X';
  connect-src 'self'; img-src data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'
Cache-Control: no-store
Referrer-Policy: no-referrer
X-Content-Type-Options: nosniff
```

This policy blocks `style="..."` written in HTML. Use classes, and set bar heights
from JavaScript with `element.style.height`, which it allows.

## 3. Design tokens

```css
:root {
  --ink: #1c1310;        /* text, black bar, command box */
  --paper: #ffffff;      /* page */
  --orange: #ff5b1f;     /* recording strip, main action on black */
  --orange-soft: #ffc3a8;/* chosen step on the strip */
  --peach: #ffe9df;      /* chosen row, undo confirmation */
  --muted: #63534c;      /* secondary text */
  --on-ink: #e6dad4;     /* secondary text on black */
  --prompt: #ff9a70;     /* the $ sign */
  --line: #d9cfca;       /* dividers */
  --control: #8a7a73;    /* button borders */
  --sand: #f6f1ee;       /* file preview */
  --blue: #1557c0;       /* working status, focus on white */
  --add-bg: #e3edfc;  --add-ink: #0d3a80;
  --del-bg: #ffe1d4;  --del-ink: #7d2400;
  --sans: "Schibsted Grotesk", "Segoe UI", system-ui, sans-serif;
  --mono: "JetBrains Mono", Consolas, ui-monospace, monospace;
}
```

| Text | Size and weight |
| --- | --- |
| Step title | 30px, 700 |
| Black bar title | 24px, 600 |
| Run name, brand | 18px |
| Body, section titles | 16px |
| Filters | 15px, 600 |
| Times, notes, code | 14px. Nothing is below 13px |

- The two named fonts are used only if installed, so the page falls back to Segoe
  UI and Consolas on Windows. That is fine.
- Corners: 8px for buttons, 10px for boxes. No shadows or gradients.
- Buttons are at least 44px tall.
- Light theme only in the first version. Set `color-scheme: light`.
- Every text pair above has a contrast of at least 5.9 to 1.
- **Focus ring: 3px, blue on white, ink on orange, white on black.** The mockup
  uses blue everywhere, which is too faint on orange (2.1 to 1) and black (2.7 to 1).

## 4. Layout

```text
Header        brand · run picker · status · connection
Strip         orange, full width: commands, lines changed, websites, step number
Black bar     only when something needs the owner
Main          steps          step details                workspace
              310px          takes the spare width       270px
```

- Side padding is `clamp(16px, 2.5vw, 36px)`. Gap between columns is 36px.
- The columns wrap with flexbox: `1 1 310px`, `999 1 460px`, `1 1 270px`.
- Below about 860px, steps come first, then details, then workspace. Choosing a
  step then scrolls to its details and moves focus to their heading.
- The page never scrolls sideways. Code, output and the strip scroll inside their
  own boxes.

## 5. Parts of the page

### Header

Brand mark, run picker, and status. The picker replaces the mockup's "Restart
sample" button. It lists runs newest first, by name and start time.

| Condition, first match wins | Status |
| --- | --- |
| Can't reach the server | Disconnected |
| A website request is open | Waiting for you |
| A step is running | Running step N |
| The last step is an undo | Files restored |
| The last step failed or timed out | Last command failed |
| Anything else | Ready |

The server can't tell when an agent has finished, so don't show "Agent working"
or "Finished". Put the status in an element with `role="status"`.

### Recording strip

One button per step, with four rows:

1. **Command:** solid bar for success, outlined bar for failed or running.
2. **Lines changed:** black bar above the line for added, white bar below for
   removed. Height in pixels: `0` for no lines, else `min(36, 5 + 7 * sqrt(lines))`.
3. **Website:** filled dot for allowed, outlined dot for blocked or waiting.
4. **Step number.**

- The chosen step has the `--orange-soft` background. Undone steps are 45% visible.
- Show at least 12 columns. When columns would be under 28px wide, scroll the strip
  sideways and keep the newest step in view.
- Keep the one-line key under the strip.
- Each button has a label such as "Step 9: rm -r src tests. 3 files deleted".

### Black bar

Show one item, in this order.

**Website request**

> **The agent wants to reach rates.example.com**
> Step 7 is on hold. It hasn't used this website before in this run. It will be
> blocked in 1:42 if you don't answer.

Buttons: **Allow once** (orange), **Allow for this run**, **Block**.

- Show the port if it isn't 443. Show unusual host names in their `xn--` form, so
  a look-alike name can't fool the owner.
- With several requests, show the oldest and "2 more waiting".
- Disable all three buttons after a click, until the server answers. If someone
  already answered or time ran out, say so.
- Never focus these buttons automatically. The owner could approve by accident
  while typing.

**Deleted files**

> **Step 9 deleted 3 files**
> They are still saved from step 8.

Buttons: **Go back to step 8** (opens the confirmation) and **Dismiss**.

Show it when no step is running and an `exec` step that isn't undone deleted at
least two files and at least half of the workspace. Dismissing it is remembered in
`sessionStorage` for that step.

### Step list

- Newest first. Each row has the number, title, note and local time.
- Filters: **All**, **Files**, **Websites**, **Failed**. An empty filter says
  "No steps match this filter."
- The chosen row is peach. Undone titles are struck through and noted "Undone".
- Follow new steps only while the newest step is chosen. Otherwise keep the
  owner's place and show a "2 new steps" button.

Notes, first match wins: Undone · Waiting for you · Running · Website blocked ·
Timed out · Interrupted · Failed · N files deleted · N files changed · No file changes.

### Step details

- Title, then "Step 8 at 14:03:21. Finished without errors."
- **Command and output**, in a black box. Show errors under their own "Errors"
  label. Say when output was cut short.
- **Files changed**, one box per file: path, Added, Edited or Deleted, and line
  counts. Added lines start with `+` and removed lines with `−`, so colour is
  never the only sign.
- Show at most 400 lines per file, then a "Show all" button. Files that are binary
  or over 200 KB show their size only.
- **Undo to here** appears when no step is running, the snapshot is complete, and
  its files differ from the current ones.

### Undo confirmation

> **Put the files back to how they were after step 8?**
> 3 files will come back. Later steps stay in the history, so you can undo this
> too. Website requests that already went out can't be taken back.

- Get the counts from the server. Mention files that will come back, be removed,
  or return to an earlier version.
- Buttons: **Restore files** and **Cancel**. Escape also cancels.
- While it runs, show "Restoring files…" and disable both buttons.
- On success, choose the new step. On failure, say "Nothing was changed" with the reason.

### Workspace and websites

- "Workspace after step N", with each file's size. Click a file to read it.
- "Websites in this run", with the answer given to each.

## 6. States the mockup leaves out

| State | What to show |
| --- | --- |
| No runs yet | "No runs yet", and the `agentbox start` command with a Copy button |
| Missing or wrong token | "Open the link printed by `agentbox serve`" |
| Server stopped | Keep the last data visible, status "Disconnected", retry by itself |
| Command running | Output appears when it ends. Show elapsed time meanwhile |
| Snapshot incomplete | "Some files couldn't be saved", with the list. No undo to this step |
| `reset` step | "The sandbox was reset. Files restored from step N." Not shown as deletions |
| `resume` step | "Started a new sandbox. Files restored from step N." |
| `write` step | "Wrote src/report.py", with no command box |
| Another session changed the run | Update normally. If an undo target is no longer valid, close the confirmation and say why |

## 7. Data

### Small backend additions

These are not in `PLAN.md`. Add them even if Stage 1 is already built.

1. **Optional step title.** The mockup's titles, such as "Fix the column name",
   must come from the agent. Add a `title` column (up to 120 characters), an
   optional `title` on `POST /runs/{id}/exec`, and `--title` on `agentbox step`.
   Without one, show the command. Always show the real command in the details,
   because an agent can write a misleading title.
2. **Undo preview:** `GET /runs/{id}/diff?from=11&to=8`, owner only.
3. **Website requests in the timeline:** include them in each step's summary.

### Shapes

`GET /runs/{id}/steps?after=6`

```json
{
  "run": {"id": "3f2a…", "name": "Sales report", "running_step": null},
  "steps": [{
    "number": 9, "kind": "exec", "status": "ok",
    "title": "Clean up temporary files", "command": ["rm", "-r", "src", "tests"],
    "exit_code": 0, "started_at": "2026-12-27T14:03:29Z", "duration": 0.21,
    "target_step": null, "snapshot_complete": true,
    "changes": {"added": 0, "edited": 0, "deleted": 3, "lines_added": 0, "lines_removed": 17},
    "file_count": 2,
    "websites": [{"host": "rates.example.com", "port": 443, "decision": "once"}]
  }]
}
```

`GET /runs/{id}/steps/9` adds `stdout`, `stderr`, `truncated`, `skipped`, `files`
(path, type, size) and `diffs`:

```json
{"path": "src/report.py", "change": "edited", "lines_added": 3, "lines_removed": 1,
 "binary": false, "too_large": false,
 "lines": [[" ", "import csv"], ["-", "old"], ["+", "new"]]}
```

`GET /runs/{id}/diff` returns the same `changes` and `diffs`.

`GET /approvals`

```json
[{"id": "a1b2…", "run_id": "3f2a…", "step": 7, "host": "rates.example.com",
  "port": 443, "seconds_left": 102}]
```

`POST /approvals/{id}` takes `{"decision": "once"}`, `"run"` or `"block"`. It returns
409 if the request is already answered or has expired.

Work out diffs on the server with `difflib`, so the CLI and page agree.

### Updating

- Poll steps and approvals every second. Use every 5 seconds while the tab is
  hidden, and back off to 10 seconds while disconnected.
- **Set `after` to the last step before any unfinished one.** Otherwise a running
  step is never fetched again and its result never appears.
- Merge steps by number. Redraw only what changed, so focus, scrolling and text
  selection survive.
- Finished steps don't change, so keep their details in memory (up to 50).
- Work out "undone" in the page from `target_step`, as `PLAN.md` section 7 explains.
  An undo changes how older steps look, but not their data.
- Ignore a late answer for a step that is no longer chosen.

### Token

1. `serve` prints `http://127.0.0.1:8700/#token=…`.
2. The page moves the token to `sessionStorage` and clears it from the address with
   `history.replaceState`.
3. Send it as `Authorization: Bearer …`. Never put it in a query string or a log.
4. `GET /` itself contains no run data, so it needs no token. Everything else does.

## 8. Accessibility

- Use real `<button>`, `<select>` and headings. The strip and list work with only
  a keyboard.
- Mark the chosen step with `aria-current="step"`, and filters with `aria-pressed`.
- Announce a website request once with `role="alert"`. Don't announce the countdown
  every second.
- After an undo, move focus to the new step's heading.
- Respect reduced motion: jump instead of smooth scrolling.

## 9. Build order

**Stage 3**

1. Serve the page with its security headers and token handling.
2. Header, strip, step list and details, with real data.
3. File differences and workspace.
4. Undo, with preview and confirmation.
5. The states in section 6.
6. `examples/demo_agent.py`, which plays the mockup's story and sends step titles.

Hide the website row and panel for runs that have no website requests.

**Stage 4**

7. Website request bar, countdown and results.

Compare with the screenshots at 1440px after steps 2, 4 and 7. Also check 720px and 360px.

## 10. Done when

- [ ] The page looks like the screenshots at 1440px, and nothing overlaps or scrolls
      sideways at 720px and 360px.
- [ ] The demo's delete and undo work from the page alone.
- [ ] A file named `<img src=x onerror=alert(1)>.txt`, and output with a `<script>`
      tag, show as plain text.
- [ ] The browser console shows no errors or blocked content.
- [ ] A running step updates when it finishes, without a reload.
- [ ] An older chosen step stays chosen when new steps arrive.
- [ ] Undoing an undo shows the right steps as undone.
- [ ] Stopping and restarting the server recovers without a reload. A new token
      shows the "open the link" message.
- [ ] A run with 300 steps stays quick to use.
- [ ] Two waiting requests are answered in order, and an expired one says so.
- [ ] Everything works with only a keyboard, with a visible focus ring.

Test the API and headers with `pytest`. Check the page by hand against this list,
so the project doesn't need a browser-testing dependency.
