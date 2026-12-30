# Desktop control (P6-01)

A task can open apps, read their windows, press controls, fill fields, use menus and take a
screenshot. It only does so when a task asks. Nothing watches your screen in the background.

## Set up

    scripts/build_helper.sh desktop
    suar desktop status                      # looks only; never prompts
    suar desktop grant accessibility         # shows the macOS prompt
    suar desktop grant screen-recording

macOS may list the permission under the app that runs SUAR (your terminal, or SUAR.app) rather
than the helper. The prompt is raised at most once a day; `--again` forces it.

## How to use it

    suar scope grant desk --root ~/Documents \
      --capability desktop.apps --capability desktop.open --capability desktop.observe \
      --capability desktop.press --capability desktop.set_value --capability desktop.menu \
      --capability desktop.screenshot
    suar run "what does the front Notes window say?" --scope desk
    suar approvals
    suar approve ap-...
    suar desktop captures                    # record of screen captures

Opening a web address also needs `--network` on the scope.

## What asks you first

| Action | Approval |
|---|---|
| List apps, read a window, screenshot one window | No, inside the scope |
| Screenshot the whole display | Yes |
| Open, press, set a value, menu | Yes, every time |

## What it will not do

- Read or type in password fields.
- Touch password managers, Keychain Access, Passwords, login and security windows, or screen
  sharing. System Settings can be read, not changed.
- Hand files or web addresses to terminals, Finder, Script Editor, Automator, Shortcuts or
  installers.
- Type, press or use menus in terminals, Script Editor, Automator or Shortcuts. Terminals built
  into other apps (code editors) are **not** recognised.
- Act on SUAR's own app or helper, or open SUAR's own files.
- Use a menu in a different window or app process than the one you approved.
- Use the Apple menu, quit apps, or undo anything.
- Work while the screen is locked.

**Note on the `apps` setting.** When it is set, SUAR is limited to those apps for reading,
acting, opening and window screenshots. A **whole-display screenshot still shows other apps**
(only protected apps are left out). It does ask first, so decline it if that matters.

Screenshots are kept for one day with the text read from them. Secrets are masked in the text,
**not in the picture**.

## Settings (`[features.desktop]`)

| Key | Default |
|---|---|
| `apps` | empty (any app not protected) |
| `protected_apps` | empty (added to the built-in list) |
| `match` | `window` (or `element`) |
| `handle_ttl_seconds` / `frame_ttl_seconds` | 900 / 86400 |
| `elements_shown` / `text_chars` | 60 / 120 |
| `ocr_blocks` / `ocr_min_confidence` | 80 / 0.3 |
| `helper_timeout_seconds` / `prompt_cooldown_seconds` | 20 / 86400 |

## When something looks wrong

| You see | Meaning / do |
|---|---|
| `HELPER_MISSING` | `scripts/build_helper.sh desktop` |
| `PERMISSION_REQUIRED` | `suar desktop status`, then System Settings > Privacy & Security |
| `SESSION_LOCKED` | Unlock the Mac |
| `PROTECTED_APP` / `APP_NOT_ALLOWED` | Blocked by the list above or your `apps` setting |
| `STALE_REFERENCE`, `WINDOW_CHANGED`, `APP_CHANGED` | The screen moved; run the task again |
| `AMBIGUOUS_ELEMENT` | Two controls look alike; do it by hand or be more specific |
| An action is "unknown" | Look at the app, then `suar resolve a-... performed` or `not-performed` |

After rebuilding the helper, check `suar desktop status` again.

## Verified, and not

- Automated tests run the real helper program against a pretend desktop:
  `tests/integration/test_desktop.py`, `tests/security/test_desktop.py`.
- `tests/hardware/test_desktop.py` checks real permissions; it was not run for this page.
- **Not verified live:** Accessibility, screen recording, the permission prompts, and behaviour
  with real apps.
