# Optional Turso persistence

The SQLite file remains the default unless both TURSO_DATABASE_URL and
TURSO_AUTH_TOKEN are configured on the backend. Set them as secrets in Render.
Never put the token in Telegram, GitHub, frontend JavaScript or deployment logs.

Use a dedicated libSQL database. This change does not migrate any old SQLite
file. Confirm the currently deployed database is empty, or export and migrate
it separately before cutover; do not silently start over. For local tests use
unittest; optional LIBSQL_TEST_URL must be a fresh localhost sqld database.
When both environment values are present but unavailable, the bot stops
startup instead of falling back to an empty local database. No tariff changes.

After deploy, create synthetic test data and confirm group binding, signup and
rank survive one controlled restart before recording real games. In Turso mode
the bot does not write local SQLite backups: use independent encrypted
exports and confirm the recovery procedure before relying on it operationally.
