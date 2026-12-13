# Lombard Markets: firm quotes from market makers (RFQ)

When a loan goes past its sale level, Lombard's keeper sells part of the collateral through whichever route pays most right now: public pools, or a market maker's firm signed quote. This page is what a market maker implements to be one of those routes.

## How a sale with your quote works

1. The keeper sends your endpoint a quote request for an exact amount of one token.
2. You answer with a firm price, signed (EIP-712) by your allow-listed address.
3. If yours pays most, the keeper sends one transaction. In it, the market moves the collateral from the borrower's vault to the quote adapter. The adapter gives you the collateral and takes the loan tokens from your address, paying them to the lender at once.
4. The market refuses the sale if your price is under Lombard's price less the token's allowed slippage. It also refuses any sale that raises more than brings the loan back to its target.

You approve the quote adapter once for the loan token. Each quote can be used once (nonce) and expires.

## Request (HTTPS POST to your endpoint)

```json
{"chain_id": 46630, "adapter": "0x…quote adapter", "collateral": "0x…token", "loan_token": "0x…stablecoin",
 "amount_in": "2000000000000000000", "valid_for_seconds": 120}
```

## Answer

```json
{"quote": {"maker": "0x…your allow-listed address", "collateral": "0x…", "loan_token": "0x…", "amount_in": "2000000000000000000",
           "amount_out": "693120000", "expiry": 1800000120, "nonce": 77},
 "signature": "0x…65 bytes"}
```

Sign the EIP-712 typed data:

- domain `{name: "LombardQuote", version: "1", chainId, verifyingContract: adapter}`
- type `Quote(address maker,address collateralToken,address loanToken,uint256 amountIn,uint256 amountOut,uint256 expiry,uint256 nonce)`

The keeper skips any answer that isn't for exactly the requested token and amount, has under 10 seconds left, or comes from another address. It also simulates the transaction before sending, so a bad signature costs you nothing.

## Getting listed

Lombard allow-lists your address on the quote adapter (`setMaker`) and adds your endpoint to the network's configuration. You can withdraw any quote before it's used by calling `cancel(nonce)` on the adapter.

On test networks, the keeper stands in as the market maker, paid in test dollars with no value.
