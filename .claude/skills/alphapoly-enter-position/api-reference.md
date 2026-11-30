# Enter Position — API Reference

## Wallet

### Check status
```
GET /wallet/status
```
Response: `{ "exists": true, "unlocked": true, "address": "0x...", "balances": { "pusd": 150.0, "pol": 0.8 }, "approvals_set": true, "relayer_set": true, "deposit_wallet_address": "0x...", "deposit_wallet_deployed": true }`

`balances` is read against the **deposit wallet**. `relayer_set` + `deposit_wallet_deployed` must both be `true` before trading (see SKILL prerequisites).

### Unlock
```
POST /wallet/unlock
{ "password": "<wallet_password>" }
```
Response: `{ "unlocked": true, "address": "0x..." }`

---

## Estimate

```
POST /trading/buy-pair/estimate
```

Request (`BuyPairRequest`):
```json
{
  "pair_id": "<pair_id>",
  "target_market_id": "<id>",
  "target_position": "YES",
  "target_group_slug": "",
  "cover_market_id": "<id>",
  "cover_position": "NO",
  "cover_group_slug": "",
  "amount_per_position": 10.0,
  "skip_clob_sell": false,
  "slippage": 10
}
```

`slippage` is optional (default `10`, range `10`–`50`); it bounds the worst price on the CLOB sell of the unwanted side. Positions are `YES`/`NO` (case-insensitive) and `amount_per_position` must be > 0 (422 otherwise).

Response (`EstimateResponse`):
```json
{
  "pair_id": "...",
  "total_cost": 20.0,
  "expected_fees": 0.18,
  "net_cost": 20.18,
  "target_market": { "question": "...", "position": "YES", "price": 0.72 },
  "cover_market": { "question": "...", "position": "NO", "price": 0.31 },
  "wallet_balance": 150.0,
  "sufficient_balance": true
}
```

`expected_fees` are taker fees on selling the unwanted sides; they come out of the sale proceeds, so `sufficient_balance` only needs `total_cost`.

---

## Execute

```
POST /trading/buy-pair
```

Same request body as estimate. Response (`BuyPairResponse`):
```json
{
  "success": true,
  "pair_id": "...",
  "target": {
    "success": true,
    "market_id": "...",
    "position": "YES",
    "amount": 10.0,
    "split_tx": "0x...",
    "clob_order_id": "...",
    "clob_filled": true,
    "error": null,
    "pending": false,
    "order_status": "matched"
  },
  "cover": { "...same shape..." },
  "total_spent": 20.0,
  "final_balances": { "pusd": 130.0, "pol": 0.8 },
  "warnings": []
}
```

`pending: true` means the unwanted side's sell was accepted but its fill isn't known yet (a "delayed" order): check Positions shortly; it is not an unfilled sell.

Status codes: `400` a check failed before anything was spent (market closed / inactive / not accepting orders, amount under the market's share minimum, order book too thin for the unwanted side, low pUSD); `409` another buy is still running. Once a split went through the response is `200` and the position is recorded, with any failure in the leg's `error` and `warnings`. If recording itself fails, the response is still `200` with a "couldn't be recorded" warning and the position is missing from Positions: keep the legs' `split_tx`; repeating the buy spends again and doesn't restore the record.
