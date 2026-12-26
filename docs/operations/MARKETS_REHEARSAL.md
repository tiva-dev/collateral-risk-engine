# Lombard Markets: the rehearsal, and what to do when it is real

First run: 26 December 2026. It passes, and CI repeats it on every change to the contracts or the keeper (`.github/workflows/markets-rehearsal.yml`).

**What is real in it:** the stored contracts, the deploy script, and the keeper's own loop with its own signing and sending. **What is played:** market prices, the clock, and the people. It runs on a private chain, because the keeper compares every price on chain with the live market, so a crash can't be faked on a public test network.

**What it does not show:** real network congestion, a real market maker or pool, the cloud services, and people answering at night. Lombard's risk engine doesn't set the terms here; the test signs them.

## What was rehearsed

| Drill | Result |
|---|---|
| ETH falls 9%, the borrower doesn't answer | Margin call at once. No sale for 24 hours. Then a sale back to the target (65.3%); the rest stays the borrower's |
| The borrower repays, or deposits more | The margin call ends, and nothing is sold |
| ETH falls 22% at once | Sold without waiting a day, after 10 to 20 minutes (see below) |
| The loan ends unpaid | Sold until the debt is cleared; the rest stays in the vault |
| Nobody buys | The keeper tries at every pass, says so, and sells when a buyer is back |
| The network is down | Every pass says so. The first one after it makes the margin call |
| Prices stop for four days | No old price is passed off as new. No call, sale or new loan. Repayment works |
| The price key is stolen | The thief moves ETH 39% down in an hour, but can't sell. The keeper refuses to, and says why |
| The keeper key is stolen | The thief can't call or sell a healthy loan, or set a price |
| The signing key is stolen | Levels the thief tightens wait 24 hours. A new key within that time cancels them |

## The live key drill

On 26 December 2026 the price key's right was taken away on OP Sepolia while the service ran in the cloud (`.github/workflows/markets-drill.yml`), and the ETH price there was set 3% low.

- The service was refused at every pass, 15 times, and the wrong price was never touched by the old key.
- The alarm went out after 16 minutes.
- The right was given back, and the service had set the correct price 46 seconds later, by itself.

Not shown: that the email was read, and a key replaced by a new one in Secret Manager.

## Live loans

On 26 December 2026, with test money on public test networks, at live prices and with terms Lombard's own service signed (`.github/workflows/markets-loan.yml`). After the loan was taken nobody did anything: the service in the cloud had to act by itself.

**A loan nobody repaid** (OP Sepolia): 596.62 test dollars against 1 test ETH, for 15 minutes.

- The first sale, about a minute and a half after the end, was refused: the test buyer's approval wasn't in a block yet. The next pass, within two minutes, sold.
- 0.3967 ETH was sold for 621.76 dollars. The lender's 596.62 was paid in full, and the borrower kept 0.6033 ETH and 25.14 dollars.
- Found: a sale after a loan's end wasn't written to the log unless the loan was also past its sale level. It is now, and the test buyer waits for its approval.
- Repeated the same day on Arbitrum Sepolia with both fixes: 599.04 dollars against 1 test ETH. The first try sold 0.3983 ETH for 624.28 dollars within 73 seconds of the loan's end, and the sale is in the log.

**A loan left to grow into its margin call** (Base Sepolia): 993.63 dollars against 1 test ETH, the most Lombard approved (63.3%), at the highest interest the contract takes. It reaches its margin call at 83.35% after about 17 days if ETH stands still, sooner if ETH falls. The lender gives an hour to answer; nobody will. Still running.

## What it found

1. **A price feed that stopped was safe but silent.** Now the keeper says which asset has had no new price, and for how long.
2. **A refused margin call and a sale nobody took were not reported as errors.** Now they are.
3. **The keeper's errors reached only a log.** Now a trouble that lasts 15 minutes is emailed once, and again every six hours. A second alert fires when the watcher has been silent for 15 minutes.

## Limits to know

- **A sudden fall of more than 15% takes 10 to 20 minutes to act on.** A pushed price may move 15% in about 20 minutes, so that a stolen price key can't do more. The keeper sells nothing while the price on chain is far from the live one. An asset with a Chainlink feed has no such wait.
- **A stolen signing key must be replaced within 24 hours.** After that the tighter levels take effect and loans can be sold at them. This is why it has to be a Cloud KMS key that nobody can copy.

## What to do

The owner's multisig makes each of these calls. Afterwards, change the key in Secret Manager and restart the service.

| Alarm or event | Do this |
|---|---|
| `prices: X has had no new one` | Check the price source. Loans are safe meanwhile: nothing is sold or lent on an old price. After four days new loans in that asset stop |
| `held back: the price on chain is N% from the live one` | In a crash it ends by itself within 20 minutes. If it doesn't, treat the price key as stolen |
| `margin call refused` | The service's key is not the market's keeper: check `keeper()` and the secret |
| `should be sold and wasn't` | No buyer at or above the floor. Call the market makers |
| The watcher is silent | Look at the `cri-watcher` service and restart it |
| The price key is stolen | `pause()` on each oracle, which stops its price at once. Then `setUpdater(new)` and `set(price)` on each |
| The keeper key is stolen | `setKeys(same signer, new keeper)` on each market |
| The signing key is stolen | `setKeys(new signer, same keeper)` on each market, **within 24 hours** |

## Run it

`python -m pytest -s app/tests/test_rehearsal.py`, with Foundry 1.5.1 on the path and the contracts' two dependencies in `contracts/lib`.
