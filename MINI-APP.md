# Padel Escape Telegram Mini App

Open the **Padel Escape** menu in the private chat with @padel_escape_bot.
Use the application inside Telegram: the server verifies signed launch data,
bound-group membership and administrator rights on each private request.
The roster, results and rating use the bot's existing database.

## Tournament day

- Telegram: create, publish, manage the waitlist and review payment.
- Mini App: view tournaments/calendar/rating. Admins can open the score panel
  to see the roster, review an eligible substitution, start/end play and save
  or correct scores. Earlier rounds stay intact on roster substitutions.
- Start explicitly or on the first valid score. Scheduled end never stops a
  scoring session. End explicitly, then finalize the results when ready.
- Existing tournaments keep their previous payment policy. New paid
  tournaments default to prepayment; choose pay later in the wizard's
  payment step if needed. Paid strict reservations are reviewed in Telegram.
- More than two hours out, vacancy notifications offer a temporary FIFO
  reservation. In the last two hours a free place goes to the first eligible
  player who confirms. Waitlist acceptance is separate from payment review.

## Deployment, rollback and storage

Render Free can suspend the bot and its timer loop. Production persistence
uses Turso; the independent encrypted Dropbox snapshot is recovery only.
Don't store the Telegram token in Git or static assets.

The database addition is additive; do not restore a snapshot over live data
to revert the code. If a rollback is needed after players have started using
new payment or lifecycle controls, pause affected tournament changes and
review open holds/played rounds. An older binary will not manage the new
pending holds or actual-play lifecycle; reconciling them is separate from
rolling back source. Keep production data and encrypted snapshots in place.
