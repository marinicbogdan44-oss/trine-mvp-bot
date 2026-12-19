# trine-mvp-bot
Telegram Mini App for Trinka.

## Admin API

Set `ADMIN_ID` to the administrator's Telegram numeric ID. Admin endpoints require the raw Telegram Web App `initData` in the `X-Telegram-Init-Data` header; the signed user must match `ADMIN_ID` and username `bos7372` (case-insensitive).

- `POST /api/admin/balance` adjusts a user's balance with `tg_id`, `operation` (`add` or `subtract`) and positive integer `amount` in UAH.
- `POST /api/admin/requests` creates a deposit or withdrawal request with `tg_id`, `kind` and positive integer `amount` in UAH. `GET /api/admin/requests` lists requests and optionally filters by `status`.
- `POST /api/admin/requests/{id}/decision` approves or rejects a pending request. Approved withdrawals debit the requested amount; 5% is counted as commission and the remainder is the payout.
- `GET /api/admin/commission` returns the 5% rate and total commission from approved withdrawals.
