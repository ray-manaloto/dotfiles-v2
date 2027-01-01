# personal-drive-offload

personal-drive-offload is a private app with one user: its owner.
The app uses rclone to upload the owner's encrypted backups to Google Drive
and verifies that each upload matches the local copy.
How it handles data is described in the [privacy policy](#privacy-policy).

## Privacy policy

The app requests the [`drive.file` permission](https://developers.google.com/workspace/drive/api/guides/api-specific-auth).
It accesses only the files it creates and the account's storage totals, which it uses to warn when storage is nearly full.
The app stores the totals and a record of each upload on the owner's own computers and does not send them to anyone.
Uploaded files stay in the owner's Google Drive until the owner deletes them.
The app never shares or sells data. No one else receives the backups.

The owner can revoke access at any time under **Google Account > Third-party access**.

For questions about the app or this policy, open an issue in this repository.
