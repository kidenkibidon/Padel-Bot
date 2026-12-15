# Community rating, versioned evidence

- **Places only:** existing standings formula; use this for final court ranks or when no reliable score records exist.
- **Event totals:** only when all players played the same number of games. Enter the private roster number and total, one row per player. 90, 87, 82, 82, 79 produce places 1, 2, 3, 3, 5; total gaps are not treated as head-to-head margins.
- **Actual doubles scores:** enter actual pairs and scores, one row per game/round, and record the official standings separately. Works for rotating or fixed pairs and King of Court with actual lineups; requires every rated participant to have a recorded game.
- Version 1 averages results per player across their recorded games, based on pre-event ratings, mean pair strength and relative margin. A tie is neutral on the result side. With fewer than three previous rated events the coefficient is 0.20; after that it is 0.14. Floor zero. One rating per player per event; tournament count is unchanged. These are community rules, not an official Playtomic or Lunda implementation.
- Old approved events continue using the original formula, including when corrected. Scoring records are separate from event templates and use the version saved at approval.
