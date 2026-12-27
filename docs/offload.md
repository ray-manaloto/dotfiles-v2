# Cold-Data Offload to Google Drive

`unix/home/.config/mise/assets/offload-policy.json` declares automated cold archive transfers from
the Mac host and `pc` to Google Drive (`My Drive/Offload/`) using pinned `rclone` (`1.76.0`) and
`age` (`1.3.2`). The schemas are `schemas/offload_policy.schema.json` and
`schemas/offload_report.schema.json`.

## Policy and Host Scope

- **Hosts:** `offload:run`, `offload:verify`, and `offload:quota` act only when <!-- env-policy: ok offload runs where the fleet registry lists a host, a mechanism -->
  `fleet.core.detect_local_host` proves the machine is the bare-metal Mac host or `pc`. Dev
  containers, the Tart VM, and unmanaged machines skip with exit `0` under `--scheduled` or
  `--check` (and exit `2` interactively).
- **Rules (`offload-policy.json`):**
  - `mac-backups` (`mac`): watches `~/dev/github/ray-manaloto/_backups` (`*.tar.zst`,
    `*.tar.zst.age`, `*.bundle`, `*.tar.gz`, `*.zip`), uploads to `Offload/mac/backups/`, `age`
    encrypted by default (`mode: "offload"`, `min_age_days: 14`).
  - `pc-backups` (`pc`): watches `~/backups`, uploads to `Offload/pc/backups/`, `age` encrypted
    by default, and deletes a local file only after its remote checksum is verified
    (`mode: "offload"`, same three-stage rule as the Mac; owner-approved 2026-12-11).
- **Limits:** `max_transfer = "700G"` (`--cutoff-mode=soft`), `tps_limit = 10`,
  `drive_chunk_size = "64M"`, `quota_warn_percent = 80`, `quota_fail_percent = 92`.
  The first archive of a run is always attempted even if it alone exceeds `max_transfer` (soft cutoff: an
  in-flight file completes), so an oversized archive can never wedge the queue; later archives obey the budget.

## 3-Stage Pipeline and Safety Invariants

Never rely on single-shot `rclone move`. `offload:run` is **dry-run by default** and under `--apply`
enforces three strict stages per candidate file:

1. **Stage A (Stage & Upload):** When `encryption == "age"` and the filename does not already end
   in `.age`, encrypt with `age -r <age_recipient>` into `$XDG_STATE_HOME/dotfiles-v2/offload/stage/`
   (`0700`) and compute SHA-256 of both plaintext and ciphertext. Upload via `rclone copyto` with
   `--checksum`, `--drive-stop-on-upload-limit`, `--max-transfer`, `--cutoff-mode=soft`,
   `--tpslimit`, `--tpslimit-burst`, `--drive-chunk-size`, and `--drive-scope drive.file`.
2. **Stage B (Mandatory Verification):** Verify the uploaded object via `rclone lsjson --hash`
   against the expected local SHA-256 (falling back to `rclone hashsum sha256 --download` only if
   Drive omits `sha256`). Any missing file or checksum mismatch marks the file `failed` and **never
   deletes** the local copy.
3. **Stage C (TOCTOU-Guarded Delete):** Delete occurs **only** when `--apply` is
   set, `mode == "offload"`, Stage B verified the remote hash, and `mtime` age is at least
   `min_age_days`:
   - Re-`lstat` the source file and confirm `(size, mtime_ns, inode)` matches Stage A.
   - Append and `fsync` an `OffloadManifestRecord` entry to
     `$XDG_STATE_HOME/dotfiles-v2/offload/manifest.jsonl` (`0600`) **before** unlinking.
   - Remove the staging file in `finally` regardless of outcome.

Credentials (`RCLONE_GDRIVE_CLIENT_ID`, `RCLONE_GDRIVE_CLIENT_SECRET`, `RCLONE_GDRIVE_TOKEN`) are
injected into child processes via `fnox --non-interactive -c <cfg> -P gdrive --no-defaults exec` and
written into an ephemeral `0700` temp directory (`0600` `rclone.conf`) that is deleted in `finally`.
Empty or placeholder `client_id` values are refused; `rclone`'s shared `client_id` is never used.
An exclusive `fcntl.flock` lock (`$XDG_STATE_HOME/dotfiles-v2/offload/run.lock`) prevents
overlapping runs.

## Accepted Risks (D28)

- A Mac or `pc` `offload` delete relies on one verified Google Drive copy; no second copy is required.
  The Drive copy then depends on the Google account and, for `.age` archives, on the age key.
- The age private key is backed up in Doppler and the macOS Keychain only. There is no offline-backup
  gate, so losing both makes every `.age` archive unrecoverable.
- `restic` snapshots and `rclone-crypt` are deferred follow-ups; this tier is `rclone` copy plus verify.
- A remote path recorded in `uploads.jsonl` as holding a different verified archive is never
  overwritten: the run fails that file (`ERR_INVALID_INPUT`) and keeps the local copy. Rename the
  local archive to proceed; the check is deliberately permanent because a transient verify failure
  must not permit overwriting the earlier copy. The check applies to all uploads and depends on the
  receipt log. Plain uploads additionally pass `rclone copyto --immutable`; age uploads cannot,
  because ciphertext differs every run. Copy-mode archives are expected to have unique names.
- A scheduled run where `fnox` itself fails (rather than being absent or unconfigured) exits non-zero
  instead of reporting a skip.

## Commands

| Command | Purpose |
|---|---|
| `mise run offload:run` | Dry-run preview of matching local archives and target Drive paths |
| `mise run offload:run --apply` | Execute 3-stage upload, checksum verify, and aged `offload` deletes |
| `mise run offload:verify` | Read-only remote checksum verification against Google Drive |
| `mise run offload:quota --refresh` | Query Google One pooled quota (`drive_used + other`), bypassing the 15-min cache |

## Scheduling and Doctor

| Host | Declaration | Schedule |
|---|---|---|
| Mac host | `unix/home/.config/pitchfork/config.toml` (`[daemons.drive-offload]`) | Daily at 05:11 (`mise -C ~ run offload:run --apply --scheduled`) |
| `pc` | `unix/home/.config/mise/config.pc.toml` (`drive-offload`, `drive-offload-timer`, applied via `mise run pc:apply-system --apply`) | 45 min after boot, then daily |

- **`drive-quota` doctor check (`mise/conf.d/doctor-host.toml`):** runs `sh tasks/py/host_check.sh mise run offload:quota --check`.
  It is warn-only and always exits `0` (D3), skipping cleanly under `DOTFILES_DOCTOR_SCOPE=repo`, on
  non-fleet hosts, when credentials are not yet provisioned, or when offline.

## One-Time OAuth Setup (Personal Google Account)

Confirm the account is **not** enrolled in Google's Advanced Protection Program (which blocks
unverified personal OAuth apps). Do not use a Service Account (0 GB personal Drive quota).

### Part A — Google Cloud Console

1. Open Google Cloud Console (`https://console.cloud.google.com/`), create or select a personal
   project (e.g., `personal-drive-offload`), and enable **Google Drive API**.
2. Open **Google Auth Platform -> Overview -> Get Started**, set an app name (e.g.
   `personal-rclone-offload`), support/contact email, and **Audience: External**.
3. Under **Data Access -> Add or remove scopes**, add `https://www.googleapis.com/auth/drive.file`
   and save (`drive.file` restricts access to rclone-created objects and permits `about.get`).
4. Under **Branding**, fill in application home page, privacy policy URL, and authorized domains
   (required for the Publish App button).
5. Under **Audience**, add your account as a test user, then click **PUBLISH APP** -> **Confirm**
   to move from Testing to **Production** (avoids 7-day refresh-token expiry; personal apps under
   100 users need not complete full verification).
6. Under **Clients -> Create Client**, create a **Desktop app** client and copy the Client ID and
   Client Secret.

### Part B — Store Secrets in Doppler and Mint Token

Use the Mac only. Store all three values in Doppler `dotfiles/dev_personal` only (D372).
The Mac uploads the plan backups. Keep the Google credentials off pc.

1. Copy the Client ID to clipboard and store it: `pbpaste | mise run secret:set RCLONE_GDRIVE_CLIENT_ID`

2. Copy the Client Secret to clipboard and store it: `pbpaste | mise run secret:set RCLONE_GDRIVE_CLIENT_SECRET`

3. Mint the headless OAuth token passing your own Client ID and Secret (uses `-P gdrive-client` so
   `fnox` does not batch-require `RCLONE_GDRIVE_TOKEN` before it exists), copy the printed JSON
   token blob to clipboard, and store it:

   ```sh
   fnox --non-interactive -c ~/.config/fnox/config.toml -P gdrive-client --no-defaults exec -- sh -c 'rclone authorize "drive" "$RCLONE_GDRIVE_CLIENT_ID" "$RCLONE_GDRIVE_CLIENT_SECRET" --drive-scope drive.file'
   ```

   Then: `pbpaste | mise run secret:set RCLONE_GDRIVE_TOKEN`

4. Verify on the Mac with `mise run offload:quota --refresh`. While the app is in
   [Testing](https://developers.google.com/identity/protocols/oauth2#expiration), renew after seven days
   by repeating step 3 with `mise run secret:set RCLONE_GDRIVE_TOKEN --replace`.

## Restore

Download an archive through `fnox` (`-P gdrive --no-defaults exec`) using an ephemeral `0600`
`rclone.conf` (deleted on exit so refreshed tokens never fail to save and credentials never persist):

```sh
fnox --non-interactive -c ~/.config/fnox/config.toml -P gdrive --no-defaults exec -- sh -eu -c '
  d="$(mktemp -d)" && chmod 700 "$d" && trap "rm -rf \"$d\"" EXIT
  (umask 077 && printf "[gdrive]\ntype = drive\nscope = drive.file\nclient_id = %s\nclient_secret = %s\ntoken = %s\n" \
    "$RCLONE_GDRIVE_CLIENT_ID" "$RCLONE_GDRIVE_CLIENT_SECRET" "$RCLONE_GDRIVE_TOKEN" >"$d/rclone.conf")
  rclone copyto --config "$d/rclone.conf" --drive-scope drive.file "gdrive:Offload/mac/backups/<name>.tar.zst.age" "./<name>.tar.zst.age"
'
```

### Plan archives (D368, D369, D372)

`mise run backup:plans` prepares pc at 06:00. The Mac exchanges both archives over SSH at 06:37.
Both retry hourly through 23:59. The Mac copies to `Offload/mac/plans/` immediately and keeps every Drive copy.
Daily offload includes the original manual archive. Each host keeps the newest, 14 daily and six monthly
copies per origin in `~/backups/mac-plan-files`. Only older task files with a matching Drive receipt rotate.
If sign-in expires, local and peer copies continue. `mise run backup:plans check` reports sign-in failures
on the Mac and missing or stale (over 48 hours) copies on both hosts.

Owner only, with Python 3.15, age and age-keygen. On the Mac, set `archive` to the local encrypted file.
Check decodes Keychain hex, verifies the recipient and reads every file, printing only the count and result.

```sh
python3 -I ~/.config/mise/lib/offload/restore.py check "$archive"
python3 -I ~/.config/mise/lib/offload/restore.py list "$archive"
python3 -I ~/.config/mise/lib/offload/restore.py restore "$archive" "$member" ./new-directory
```

Use an exact relative file or folder for `member` and a new destination. Without the Mac, on trusted Linux outside pc,
enter Doppler's `AGE_PRIVATE_KEY` line at the hidden prompt. Any mode accepts a key, key file, hex or base64 via stdin.

```sh
systemd-ask-password 'Recovery key' | python3 -I ~/.config/mise/lib/offload/restore.py check "$archive"
```
