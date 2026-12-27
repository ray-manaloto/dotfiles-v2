# personal-drive-offload

Only the owner of this Google account uses personal-drive-offload.
The app uses rclone to upload the owner's encrypted backups to Google Drive
and verifies that each upload matches the local copy.

## Privacy policy

The app requests the [`drive.file` permission](https://developers.google.com/workspace/drive/api/guides/api-specific-auth).
It accesses only the files it creates. Uploaded files stay in the owner's Google Drive.
The app never shares or sells data. No one else receives the backups.

The owner can revoke access at any time under **Google Account > Third-party access**.

For questions about the app or this policy, open an issue in this repository.
