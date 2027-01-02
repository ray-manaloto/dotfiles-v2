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
    encrypted by default (`mode: "offload"`).
  - `pc-backups` (`pc`): watches `~/backups`, uploads to `Offload/pc/backups/`, `age` encrypted
    by default, and deletes a local file only after its remote checksum is verified
    (`mode: "offload"`, same three-stage rule as the Mac; owner-approved 2026-12-11).
- **Limits:** `max_transfer = "700G"` (`--cutoff-mode=soft`), `tps_limit = 10`,
  `drive_chunk_size = "64M"`, `quota_warn_percent = 80`, `quota_fail_percent = 92`.
  The first archive of a run is always attempted even if it alone exceeds `max_transfer` (soft cutoff: an
  in-flight file completes), so an oversized archive can never wedge the queue; later archives obey the budget.

## 3-Stage Pipeline and Safety Invariants

Both hosts use `backup_local_days` from `unix/home/.config/mise/conf.d/dotfiles.toml`. If mise supplies
no valid `DOTFILES_BACKUP_LOCAL_DAYS`, `offload:run` stops before uploading or deleting any file.
Copy rules always keep the local file. Their optional `min_age_days: 0` is only a placeholder.

Avoid a single `rclone move`. `offload:run` previews the plan by default. With `--apply` it processes each
candidate in three stages.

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
   `backup_local_days`.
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

On the Mac, store all three values only in Doppler `dotfiles/dev_personal`. Keep them off pc (D372).
So the cold archives of `pc-backups` do not reach Drive yet. They stay on pc, see #2014.

1. Copy the Client ID to clipboard and store it: `pbpaste | mise run secret:set RCLONE_GDRIVE_CLIENT_ID`

2. Copy the Client Secret to clipboard and store it: `pbpaste | mise run secret:set RCLONE_GDRIVE_CLIENT_SECRET`

3. Mint the headless OAuth token passing your own Client ID and Secret (uses `-P gdrive-client` so
   `fnox` does not batch-require `RCLONE_GDRIVE_TOKEN` before it exists), copy the printed JSON
   token blob to clipboard, and store it:

   ```sh
   fnox --non-interactive -c ~/.config/fnox/config.toml -P gdrive-client --no-defaults exec -- sh -c 'rclone authorize "drive" "$RCLONE_GDRIVE_CLIENT_ID" "$RCLONE_GDRIVE_CLIENT_SECRET" --drive-scope drive.file'
   ```

   Then: `pbpaste | mise run secret:set RCLONE_GDRIVE_TOKEN`

4. Verify on the Mac with `mise run offload:quota --refresh`. In [Testing](https://developers.google.com/identity/protocols/oauth2#expiration),
   renew after seven days by repeating step 3 with `mise run secret:set RCLONE_GDRIVE_TOKEN --replace`.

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

**Plan archives (D368, D369, D372).** `mise run backup:plans` retries hourly from 06:00 on pc and 06:37 on the Mac through 23:59. Both keep 14 daily and six monthly copies per origin in `~/backups/mac-plan-files`.
Only the Mac uploads `plans` and `first-plans` to `Offload/mac/plans/`. `mise run backup:plans check` needs an intact copy captured today or yesterday from each origin. On the Mac it also checks sign-in and requires a matching Drive receipt from the last 48 hours for the latest copy from each origin. Disk backups and the removal of old copies continue when Drive fails.

Each new snapshot reports coverage by source pattern on stderr. Both Mac plan patterns, `phase0-finish`, `work-lead` and both pc patterns are required on their respective hosts.
Each pattern must match at least one readable directory. An empty match is reported separately. Only `session-sweep` and Claude memory are optional. A snapshot with no eligible files fails.
Sources reached through symlinks are skipped and reported. Scratch and memory accept Markdown, plain text and TSV. `.planning` also accepts `plan.json` and `worktree-evidence.json`, no other structured file.
Projects, worktrees and plans may be called `tools` or `src`. In scratch, Claude memory and `research` those names mean build trees and stay out. `.noindex`, `node_modules` and nested Git checkouts stay out everywhere. Hidden projects, worktrees and folders inside plans stay out too. In the other sources only the hidden folders listed in `exclude_dirs` do. A hidden note counts like any other note. A file stays out everywhere when its whole name matches `exclude`, such as `token.txt` or `.token.txt`. In TXT and TSV files any of these words as a separate word is enough, as in `github-token.txt`. Not covered are words glued to others, such as `mytoken.txt`, and Markdown: notes often have such words in their titles, so `github-token.md` is saved. Folder names are not checked against `exclude`. A Git checkout at a required source root fails the snapshot.

Everything left out is counted by reason: `folder` (directories, not their files), `kind` (other file types), `link`, `name` (credential names) and `size` (over 5 MB). `new-link`, `new-name` and `new-size` count notes of an accepted type that the policy's `known` list does not name. TSV and TXT files over the limit are raw data, so they count only as `size`.
On a required source they turn `backup:plans check` red until the next snapshot without them. A loss on pc turns the Mac's check red too, and so does a failed exchange until the next one succeeds. Move the note, or add its file name and the reason to `known` in `offload-policy.json`. That file is public, so never add a name or reason that tells what a private project works on. The list compares file names, not paths: a note of your own called `secrets.md` or `auth.md` is not saved, only counted. Names stay out of the log. For `new-size`, `find <source> -size +5000000c` shows them.
A hard-linked note is saved once if all its names are inside the source. With a name elsewhere it could be a foreign file, so it stays out.
A linked folder counts only as `link` and does not turn the check red. Notes behind it are saved only from their real place, if a source covers that.
The pc backup container disables Docker logging before streaming data to age. Notes can still contain sensitive text, so every archive is encrypted.

The pc receiver refuses terminal input, more than 1 GiB or 60 seconds without data. Both senders keep damaged pending archives and skip them when selecting the next day. A damaged received copy moves to `.owned/damaged-*` and the good one takes its place. Nothing uploads, counts or deletes the moved file. The run and the check say how many there are. The Mac also skips archives over 1 GiB. They stay on the Mac and in Drive, and pc's check turns red if no smaller one follows.
Only intact copies count for the daily and monthly retention.

Owner only, with Python 3.15, age and age-keygen. Use a local archive, an exact relative file or folder and a new destination.
Recovery extracts into a private sibling directory and publishes it only after success, without replacing an existing destination. After a failed selection, retry with the same destination.
`check` reads the archive to its end and reports counts and a verdict. All modes decode Keychain hex and accept a key, key file, hex or base64 on stdin.
Read plan archives on the Mac using the Keychain `AGE_PRIVATE_KEY` (or via stdin from your
backed-up Doppler `AGE_PRIVATE_KEY`):

```sh
python3 -I ~/.config/mise/lib/offload/restore.py check "$archive"
python3 -I ~/.config/mise/lib/offload/restore.py list "$archive"
python3 -I ~/.config/mise/lib/offload/restore.py restore "$archive" "$member" ./new-directory
# Without the Mac, on trusted Linux outside pc, enter Doppler's AGE_PRIVATE_KEY line at the hidden prompt.
systemd-ask-password 'Recovery key' | python3 -I ~/.config/mise/lib/offload/restore.py check "$archive"
```

`restore.py` reads only plan archives. For the cold archives in `Offload/mac/backups/` and `Offload/pc/backups/`, such as a ZIP, TAR.GZ or bundle, use `age` on the Mac. This command has not been tested with the real key yet:

```sh
security find-generic-password -s dotfiles-fnox -a AGE_PRIVATE_KEY -w | age -d -i - -o "./<file>" "./<file>.age"
```

`<file>` is the full file name without `.age`, such as `photos.zip`. If `age` rejects the key, the Keychain returned it as hex: put `xxd -r -p |` before `age`.
