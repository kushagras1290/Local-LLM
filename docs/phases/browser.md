# Browser (P3-03)

For pages that need JavaScript. Each task gets its own confined, headless Chromium with a new,
empty profile: none of your cookies, logins or history.

## Set up

    .tools/uv sync --extra inference --extra browser   # name both, or sync removes one
    scripts/setup_browser.sh                           # downloads Chromium into .tools/playwright
    suar doctor                                        # see the "browser" row

## How to use it

Grant a scope that has network access and the browser tools. `--capability` replaces the
default tools.

    suar scope grant web --root ~/Downloads --network --host example.com \
      --capability browser.open --capability browser.read --capability browser.find \
      --capability browser.click --capability browser.type --capability browser.screenshot
    suar run "open https://example.com and tell me the headings" --scope web
    suar approvals            # clicks and typing wait here
    suar approve ap-...
    suar browser list         # open sessions
    suar browser close TASK_ID

Without `--host` the scope allows any public host; a named host includes its subdomains.

## What asks you first

| Action | Approval |
|---|---|
| Open, read, find, screenshot | No, inside the scope |
| Click a plain link | No |
| Any other click, all typing | Yes, every time, for that element on that page |

## What it will not do

- Fill password, one-time-code or payment-card fields.
- Get past a login wall, CAPTCHA or second-factor prompt. It stops there.
- Read past a paywall; only the teaser is read.
- Open or run downloads (they are only stored as artifacts).
- Keep popups.
- Read your files: the browser cannot read your home folder or the shared temporary folders.
- Load video, audio or fonts.
- Start at all if macOS `sandbox-exec` is missing.

## Settings (`[features.browser]`)

| Key | Default |
|---|---|
| `browsers_path` | unset (`.tools/playwright`, or `$SUAR_BROWSERS`) |
| `max_sessions` | 2 (1 to 8) |
| `idle_seconds` | 900 |
| `action_bytes` / `max_download_bytes` | 25 MB / 20 MB |
| `max_screenshot_bytes` / `max_requests` | 5 MB / 400 |
| `settle_ms` | 4000 |
| `load_images` | true |

## When something looks wrong

A session closes when its task ends or is cancelled, when idle, after a crash, or when SUAR
stops. Leftover processes are killed the next time it starts.

| You see | Meaning / do |
|---|---|
| `BROWSER_MISSING` | Run `scripts/setup_browser.sh` |
| `BROWSER_BUSY` | Close a session, or wait |
| `BROWSER_FAILED` / `BROWSER_CRASHED` | Run the task again; check `~/Library/Logs/SUAR` |
| `HOST_NOT_ALLOWED` / `DESTINATION_BLOCKED` | The address is outside the scope or not allowed |
| `AUTH_REQUIRED`, `CAPTCHA`, `MFA_REQUIRED` | Do that step yourself in your own browser |
| `ELEMENT_CHANGED` / `ELEMENT_UNKNOWN` | The page moved; the task must read it again |
| `TIMEOUT`, `TLS_FAILURE`, `TOO_LARGE` | The site or a limit above |
| An action is "unknown" | The site was contacted with no answer. Check the site, then `suar resolve a-... performed` or `not-performed` |

## Verified, and not

- Automated tests with a real Chromium against local test pages:
  `tests/integration/test_browser.py`, `tests/security/test_browser.py`.
- Not verified live: real websites. The one live-site test (`test_live_documentation_page`) was
  left out of the run made while writing this page.
