# Padel Escape: private independent backups
Turso is the production database. No new role, token, table, or plugin is
needed in the running Telegram bot. Run this backup separately.
- Dropbox app: Scoped App / App Folder, with only files.content.write.
- Turso: padelbot database-specific read-only token. Do not use the
  Render production write token for backups.
- Use Python 3.12+ and a private machine. Install requirements.
  Run `python oauth_setup.py --output "$HOME/.padel-backup.env"` once.
  Never commit this file or upload it to Dropbox. Keep a copy of the
  encryption/recovery key in password storage separate from Dropbox.
- Use `. "$HOME/.padel-backup.env" && python padel_backup.py` to create
  one backup; the output filename is only shown when Dropbox verifies its
  hash and size.
- Download an encrypted file as the Dropbox owner, then use
  `python padel_backup.py --restore BACKUP_FILE NEW_LOCAL_SQLITE`, with
  the same encryption key in the environment. The restore only writes
  a newly named local file. Never point this command at the working DB.
- Enable a scheduler only after a verified first upload and restore,
  and monitor failures. A sleeping Render instance cannot reliably run
  a nightly job. No deletion or automatic pruning is enabled here.
