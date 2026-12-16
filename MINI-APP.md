# Padel Escape Telegram Mini App

Use the private-chat menu button **Padel Escape** in @padel_escape_bot. The
app displays players and rankings from the bot's database and group-published
tournaments. No separate registration, standings or tournament database is
created. Tournament creation and score entry continue in the bot’s admin UI.

The app and its API run on the bot's existing web service. The public page
contains no roster data until the server has validated Telegram initData
and confirmed the caller is a member of the configured group. BotFather
tokens belong in secret environment settings, not in Git or static files.
If a group was only linked with /bind and the local database disappeared,
the owner must rebind the intended group before members can load data.

On Render Free this is a test deployment: sleeping and redeploying can lose
SQLite data and temporary backups. Do not treat this rollout as durable
storage, or use it for official tournaments until persistent storage and a
verified recovery procedure are in place.
