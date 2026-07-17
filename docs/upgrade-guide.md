# freeAPI upgrade guide

## Before upgrading

1. Stop `freeapi serve` so no browser job can write to the database.
2. Open **System information** in the console and download a database backup.
3. Keep `~/.freeapi/profiles` private. It contains browser login state and is not included in the SQLite backup.
4. Commit or otherwise preserve local source changes before pulling a newer revision.

## Windows upgrade

From the project root:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\upgrade_windows.ps1
```

Add `-Pull` only when the Git worktree is clean and the script should perform a fast-forward pull.

## Database migrations

Migrations run automatically when the service starts. The current schema version is visible on the **System information** page and through `GET /v1/admin/system`.

Database restoration validates SQLite integrity and the required freeAPI tables. Restoration is rejected while requests or API-key calls are active. Restart the service immediately after a successful restore so in-memory routing and account state reload from the restored database.

## Rollback

Stop the service, start the previous source version, then restore the backup made before upgrading. Chromium profiles are independent of the metadata database and are not overwritten by database restoration.
