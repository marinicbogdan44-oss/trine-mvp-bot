# trine-mvp-bot
Telegram Mini App for Trinka.

## Admin API

Set `ADMIN_ID` to the administrator's Telegram numeric ID. Admin endpoints require the raw Telegram Web App `initData` in the `X-Telegram-Init-Data` header; the signed user must match `ADMIN_ID` and username `bos7372` (case-insensitive).

- `POST /api/admin/balance` adjusts a user's balance with `tg_id`, `operation` (`add` or `subtract`) and positive integer `amount` in UAH.
- `POST /api/admin/requests` creates a deposit or withdrawal request with `tg_id`, `kind` and positive integer `amount` in UAH. `GET /api/admin/requests` lists requests and optionally filters by `status`.
- `POST /api/admin/requests/{id}/decision` approves or rejects a pending request. Approved withdrawals debit the requested amount; 5% is counted as commission and the remainder is the payout.
- `GET /api/admin/commission` returns the 5% rate and total commission from approved withdrawals.
- User profile and request-history endpoints use signed Telegram `initData` and are available to every valid Telegram user (not only the admin): `GET /api/profile`, `POST /api/profile`, `GET /api/profile/history`.
- `POST /api/topups` creates a pending deposit request for the signed-in user. Amounts must be between 100 and 2000 UAH in increments of 100.

## Trinka table

The lobby lists six public rooms in each Trinka mode, with a configured room limit of 11. The current WebSocket game table still seats two Telegram users. Players mark ready before a 4-second start countdown; each round deals three cards and starts a 10-second turn timer. At round start, each player pays that room's call amount. The call action then shows and charges only the difference between the player's contribution and the current bet; a raise increases the current bet by the room's raise amount, and all-in is capped at the room's configured limit. WebSocket connections authenticate with signed Telegram `initData` in the first `auth` message; `__ping__`/`__pong__` heartbeat messages remain supported.

| Room | Call | Raise | All-in cap |
| --- | ---: | ---: | ---: |
| Пітьорік ♥ | 5 UAH | 10 UAH | 50 UAH |
| Пітьорік 2 ♠ | 5 UAH | 10 UAH | 50 UAH |
| Чірік ♠ | 10 UAH | 20 UAH | 50 UAH |
| Двацуня ♦ | 20 UAH | 40 UAH | 100 UAH |
| Мажорка ♦ | 50 UAH | 100 UAH | 200 UAH |
| Леська ♠ | 200 UAH | 400 UAH | 2000 UAH |

Card values are numeric rank, 10 for jack/queen/king, and 11 for ace. The best hand uses the highest same-suit total or pair score; pairs score the sum of their card values (a pair of sixes scores 24), and triples score three times rank except triple sixes, worth 41. The six of spades is a wild card worth 11 and joins the player's strongest suit. After the cards are revealed, the winner receives `int(bank * 0.95)` UAH and the remainder is credited to `ADMIN_ID`.
