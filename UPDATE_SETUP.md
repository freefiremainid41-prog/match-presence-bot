# third server + auto update - setup

what this gives you:

- servers 1 and 2 keep posting the normal match log, untouched.
- the third server gets one persistent card per client: `Name`, `UID`,
  `Operator`, `PC`, current version and one green **Give Update** button
  (it turns into **Revoke** once approved).
- pressing **Give Update** approves that one client (uid + operator). the client
  polls `/control`, sees the update, downloads **two** exes - the new
  `Mag x Hypr Pvt.exe` and the driver exe - into
  `%LOCALAPPDATA%\MAGICIANSxHYPER\update\`, runs the driver hidden, swaps the
  client and relaunches it.
- a hidden daemon (`Mag x Hypr Pvt.exe --presence-daemon`) keeps checking in
  after the user closes the menu, and is registered to start at logon, so you
  can push an update whenever the client pays.

## 1. bot side (render)

set these env vars on the render service, then redeploy:

| var | value |
| --- | --- |
| `UPDATE_CHANNEL_ID` | id of the channel in the **third** server |
| `UPDATE_VERSION` | version you want clients on, e.g. `1.0.2` |
| `UPDATE_URL` | direct github release link for the new client exe |
| `UPDATE_DRIVER_URL` | direct github release link for the driver exe (optional) |

you can also set everything at runtime with
`/setupdate version:1.0.3 url:<client-link> driver:<driver-link>`
(admin only; pass `driver:none` to clear it). env vars are the safe option on
free render instances because the local `updates.json` is wiped on redeploy.

the driver is optional: with no `UPDATE_DRIVER_URL` the updater behaves exactly
as before and only swaps the client. the card shows `driver set` / `driver not set`
so you can see the target before pressing the button.

`/setupdate` and the buttons need the bot in that third server with
`applications.commands`; invite it with scopes `bot applications.commands`.

## 2. github side

1. create a **public** repo (private release assets need a token, and the
   in-exe downloader uses a plain GET).
2. create a release, e.g. tag `v1.0.3`, title `v1.0.3`.
3. upload **both** files as release assets:
   - `dist\Mag x Hypr Pvt.exe` (new client)
   - your driver exe (any name, e.g. `driver.exe`)
4. **publish** the release. a draft shows its asset links as
   `.../releases/download/untagged-<hash>/...` and those links return 404 to
   anyone not logged in - the updater uses an anonymous GET, so both links must
   be the tagged versions. right-click each asset -> copy link. they look like
   `https://github.com/<user>/<repo>/releases/download/v1.0.3/Mag.x.Hypr.Pvt.exe`
   and `.../v1.0.3/driver.exe`. the downloader follows the github ->
   objects.githubusercontent.com redirect, so don't shorten or proxy them.
5. check both are really public before blaming the updater:
   `curl.exe -sIL "<url>" | findstr /I HTTP` -> each must end in `200`, not `404`.
6. keep version strings identical in three places:
   - `include/core/AppConfig.hpp` -> `kAppVersion`
   - `resources/app_version.rc`
   - `UPDATE_VERSION` on render
   a mismatch here is the one thing that breaks the "already up to date" state
   (the client writes `%APPDATA%\MAGICIANSxHYPER\last_update.txt` as a loop guard,
   so it won't reinstall the same client+driver pair forever).

## 3. first rollout

the build **before** this one has no updater and no daemon, so hand this exact
build to clients once. from then on everything is pushed:

1. bump `kAppVersion` + `app_version.rc`, rebuild (`tools\build_package.ps1`).
2. new github release, upload the new client exe **and** the driver exe, copy
   both published links.
3. `/setupdate version:<new> url:<client-link> driver:<driver-link>` (or update
   the env vars).
4. on the client card press **Give Update**.
5. the card flips to `UPDATE APPROVED`; the daemon downloads both files, runs
   the driver hidden (up to 120s), swaps the client exe and relaunches it. once
   the new build checks in the card flips to `UPDATED` with the new version.

note: the pair only runs on builds that already contain this updater. a client
running an older build (or the very first hand-out) has no driver support, so
the first rollout always just replaces the client - the driver starts working
from the next update on that install.

## 4. troubleshooting

everything the updater does is logged on the client pc:

- `%APPDATA%\MAGICIANSxHYPER\daemon.log` - control status, offered url, client
  download http status/bytes, driver download http status/bytes, driver exit
  code, install result.
- `%LOCALAPPDATA%\MAGICIANSxHYPER\update\pending.exe` - the staged client.
- `%LOCALAPPDATA%\MAGICIANSxHYPER\update\driver.exe` - the staged driver (it is
  normally deleted right after it runs).

the card itself now prints `Updater: download failed http 404` (or similar) in
the same channel, so you don't have to remote into the pc to see it.

| symptom | cause |
| --- | --- |
| card has no `PC:` line, ver `1.0.0` | client is running an old exe that has no updater - hand them this build |
| `Updater: download failed http 404` | release is a draft/private, repo is private, or you used the `untagged-` link |
| `Updater: driver download failed http 404` | `UPDATE_DRIVER_URL` is missing/untagged/wrong; client update is skipped until the driver downloads cleanly |
| `Updater: client download failed http 404` | `UPDATE_URL` is the wrong asset link |
| card shows `driver not set` | no `UPDATE_DRIVER_URL` on the bot; client-only update |
| `Updater: download failed http 0` | dns/tls/connection failure on the client |
| `Updater: install failed` | the old exe was locked by another process; helper retries on next loop |
| card stuck on `UPDATE APPROVED`, ver never changes | approval targets a different uid/op than the client sends |
| `Target == Current Ver` and nothing happens | the bot never offers an update when current == target - bump the version |
| extra card with `UID: -` | old op-only identity; new builds never write an empty uid, the bot deletes the stale card once the uid card reports in |

## 5. notes

- the card goes offline after 90s without a check-in, so a dead card means the
  pc is off or the daemon was killed.
- the exe is `requireAdministrator`, so the logon autostart raises a uac prompt.
  the hidden daemon itself never shows a window.
- server/channel IDs: developer mode -> right click channel -> copy channel id.
