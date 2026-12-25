# Lombard Markets: who holds which key

Four keys act on chain. Each limits the others, but only if one break-in can't reach two of them.

| Key | What it can do | What it can't |
|---|---|---|
| Price key | Move a pushed price, one step at a time; pause a feed | Call or sell. The keeper acts only if the loan is also past its level by prices it reads itself, whether the one on chain is fresh, moved or paused, and never sells an asset whose price on chain is more than 2.5% from the live one. An asset without a live quote counts at the last one the keeper saw, or Lombard's last stored close, and half as much again. Only one with none of these counts by its price on chain, ten times over. It can stop calls and sales, by pausing a feed or keeping a price too high: the keeper then reports the loan, because it compares every loan with live prices every ten minutes |
| Keeper key | Call margins; sell collateral of loans past their level, at no less than the asset's floor | Set a price of any asset in the loan |
| Risk signer | Sign loan terms, withdrawals and levels | Pass an asset's ceiling (75% unless the owner set another, never over 90%) or the lender's own; sign for longer than an hour |
| Owner (a multisig) | Lists, oracles, ceilings, keys | Move a vault's tokens. It is trusted for what it lists |

## Where the keys live

Today, on the test networks, one service (`cri-watcher`) holds the price key and the keeper key, and its identity
(`cri-jobs`) can also read the risk signer. The public API's identity can't read any of them.

With `markets_split_keys = true` (Terraform, `infra/terraform/envs/<environment>`):

- `cri-watcher` runs as `cri-prices` and reads only the price key;
- `cri-keeper`, a second always-on service (about USD 50 a month), runs as `cri-keeper`, reads only the keeper keys, and takes its own
  quotes from the market-data provider;
- both use their own database login, `cri_watch`. It can't touch API keys, wallets, who may do what, or where webhooks go. It adds
  jobs but can't change one or its result, and it can't write closing prices or choose where prices come from. And
  neither service can read what is needed to make an API key;
- the analytical jobs (`cri-jobs`) read only the risk signer. So does `cri-worker`, which runs the same jobs when the job
  runner is busy, and the research jobs that run as `cri-jobs`.

Before it signs, the job runner reads the vault, the loan, the offer and the ceilings from the chain again, and uses Lombard's own policy
and today's date. It takes closing prices from tables that only the application itself writes, uses a stored live quote only if it is narrow and
it reads the same price itself, and signs nothing if its value and the chain's are more than 10% apart.
A job written into the queue by someone else gets nothing signed that the chain doesn't support.

**Not built yet:** nothing in `infra/` creates the main network's Cloud KMS key or grants it. It is a step of the main-network plan.

**This must be on before any main network.** On a main network the risk signer is the Cloud KMS key
(`app/onchain/kms_signer.py`), which can't be read at all.

## Who can deploy

Whoever controls a deployment controls the keys of the services it deploys. So, before any main network, in GitHub's settings:

- the `staging`, `terraform-staging`, `production` and `terraform-production` environments need a required reviewer, and take
  deployments only from `main` or `consolidated/institutional`;
- both branches need a rule: pull requests only, with the checks required.

These are repository settings, not files. The agents' audit of 25 December 2026 could not see whether they are set.

## If a key may be out

1. Price key: pause every feed with it or the owner (`PushOracle.pause`, `StockMarkets.pause`), then `setUpdater` / `setKeeper`. The keeper judges a paused price by the live one, so pausing after the price was moved does not start a sale.
2. Keeper key or risk signer: `LombardMarketV2.setKeys` from the owner. Signatures already made last an hour at most. Tighter levels that were still waiting then never take effect, honest ones included: the next day's check signs those again; any that already had, the
   next day's check loosens.
3. Rotate with the `markets-keys` workflow and deploy.
