#![allow(deprecated, clippy::too_many_arguments)]

use lombard_market::{
    authority_address, loan_address, market_address, nonce_address, offer_address, price_address, process_instruction, terms_digest,
    terms_message, withdrawal_digest, Collateral, Levels, Loan, MarketIx, Terms, Withdrawal, ED25519_PROGRAM,
};
use lombard_vault::{config_address, vault_address, Instruction as VaultIx, Vault};
use solana_program_test::{processor, tokio, BanksClient, ProgramTest};
use solana_sdk::{
    instruction::{AccountMeta, Instruction, InstructionError},
    program_pack::Pack,
    pubkey::Pubkey,
    signature::{Keypair, Signer},
    system_instruction, system_program, sysvar,
    transaction::{Transaction, TransactionError},
};

const USD: u64 = 1_000_000;          // 6 decimals

struct Env {
    banks: BanksClient,
    payer: Keypair,
    market: Pubkey,
    vaults: Pubkey,
    risk: Keypair,
    sent: u32,
}

fn ix<T: borsh::BorshSerialize>(program: Pubkey, accounts: Vec<AccountMeta>, data: &T) -> Instruction {
    Instruction { program_id: program, accounts, data: borsh::to_vec(data).unwrap() }
}

/// The Ed25519 program instruction for one signature over the terms' digest, everything inline.
fn ed25519(signer: &Keypair, program: &Pubkey, t: &Terms) -> Instruction {
    let msg = terms_digest(program, t);
    let sig = signer.sign_message(&msg);
    let mut d = vec![1u8, 0];
    for v in [16u16, 0xFFFF, 80, 0xFFFF, 112, 32, 0xFFFF] {
        d.extend_from_slice(&v.to_le_bytes());
    }
    d.extend_from_slice(sig.as_ref());
    d.extend_from_slice(signer.pubkey().as_ref());
    d.extend_from_slice(&msg);
    Instruction { program_id: ED25519_PROGRAM, accounts: vec![], data: d }
}

const PRICE: u128 = 350 * 1_000_000_000_000_000_000;            // $350 a share: tUSD base units per share base unit, x1e18

fn custom(r: Result<(), TransactionError>) -> u32 {
    match r {
        Err(TransactionError::InstructionError(_, InstructionError::Custom(c))) => c,
        other => panic!("expected a custom error, got {other:?}"),
    }
}

impl Env {
    async fn new() -> Env {
        let market = Pubkey::new_unique();
        let vaults = Pubkey::new_unique();
        let mut pt = ProgramTest::new("lombard_market", market, processor!(process_instruction));
        pt.add_program("lombard_vault", vaults, processor!(lombard_vault::process_instruction));
        pt.prefer_bpf(false);
        let (banks, payer, _) = pt.start().await;
        let mut env = Env { banks, payer, market, vaults, risk: Keypair::new(), sent: 0 };
        let p = env.payer.pubkey();
        let pdata = |prog: &Pubkey| Pubkey::find_program_address(&[prog.as_ref()], &solana_sdk::bpf_loader_upgradeable::id()).0;
        let a = ix(vaults, vec![AccountMeta::new(p, true), AccountMeta::new(config_address(&vaults).0, false),
                                AccountMeta::new_readonly(system_program::ID, false), AccountMeta::new_readonly(pdata(&vaults), false)],
                   &VaultIx::InitConfig { admin: p, market: authority_address(&market).0 });
        let b = ix(market, vec![AccountMeta::new(p, true), AccountMeta::new(market_address(&market).0, false),
                                AccountMeta::new_readonly(system_program::ID, false), AccountMeta::new_readonly(pdata(&market), false)],
                   &MarketIx::Init { admin: p, risk_signer: env.risk.pubkey(), keeper: p, vault_program: vaults });
        env.send(&[a, b], &[]).await.unwrap();
        env
    }

    async fn send(&mut self, ixs: &[Instruction], extra: &[&Keypair]) -> Result<(), TransactionError> {
        // the same instructions with the same blockhash would be the same transaction (and its first
        // result would be returned again): a unique compute-limit instruction keeps each one new
        self.sent += 1;
        let mut ixs = ixs.to_vec();
        ixs.insert(0, solana_sdk::compute_budget::ComputeBudgetInstruction::set_compute_unit_limit(1_000_000 - self.sent));
        let ixs = &ixs[..];
        let hash = self.banks.get_latest_blockhash().await.unwrap();
        let mut signers: Vec<&Keypair> = vec![&self.payer];
        signers.extend_from_slice(extra);
        let tx = Transaction::new_signed_with_payer(ixs, Some(&self.payer.pubkey()), &signers, hash);
        self.banks.process_transaction(tx).await.map_err(|e| e.unwrap())
    }

    async fn mint(&mut self, tp: Pubkey) -> Pubkey {
        let mint = Keypair::new();
        let rent = self.banks.get_rent().await.unwrap().minimum_balance(spl_token::state::Mint::LEN);
        let ixs = [system_instruction::create_account(&self.payer.pubkey(), &mint.pubkey(), rent, spl_token::state::Mint::LEN as u64, &tp),
                   spl_token_2022::instruction::initialize_mint2(&tp, &mint.pubkey(), &self.payer.pubkey(), None, 6).unwrap()];
        self.send(&ixs, &[&mint]).await.unwrap();
        mint.pubkey()
    }

    async fn ata(&mut self, owner: &Pubkey, mint: &Pubkey, tp: &Pubkey, amount: u64) -> Pubkey {
        let a = spl_associated_token_account::get_associated_token_address_with_program_id(owner, mint, tp);
        let mut ixs = vec![spl_associated_token_account::instruction::create_associated_token_account(&self.payer.pubkey(), owner, mint, tp)];
        if amount > 0 {
            ixs.push(spl_token_2022::instruction::mint_to(tp, mint, &a, &self.payer.pubkey(), &[], amount).unwrap());
        }
        self.send(&ixs, &[]).await.unwrap();
        a
    }

    async fn balance(&mut self, a: &Pubkey) -> u64 {
        let acc = self.banks.get_account(*a).await.unwrap().unwrap();
        spl_token_2022::extension::StateWithExtensions::<spl_token_2022::state::Account>::unpack(&acc.data).unwrap().base.amount
    }

    async fn vault_state(&mut self, v: &Pubkey) -> Vault {
        let acc = self.banks.get_account(*v).await.unwrap().unwrap();
        borsh::BorshDeserialize::deserialize(&mut &acc.data[..]).unwrap()
    }
}

struct Setup {
    env: Env,
    lender: Keypair,
    borrower: Keypair,
    usd: Pubkey,
    stock: Pubkey,
    lender_ta: Pubkey,
    borrower_ta: Pubkey,
    escrow: Pubkey,
    offer: Pubkey,
    vault: Pubkey,
    vault_ta: Pubkey,
}

async fn setup() -> Setup {
    let mut env = Env::new().await;
    let (lender, borrower) = (Keypair::new(), Keypair::new());
    let legacy = spl_token::id();
    let t22 = spl_token_2022::id();
    let usd = env.mint(legacy).await;
    let stock = env.mint(t22).await;                       // a tokenized stock on Token-2022, like xStocks
    let lender_ta = env.ata(&lender.pubkey(), &usd, &legacy, 1_000_000 * USD).await;
    let borrower_ta = env.ata(&borrower.pubkey(), &usd, &legacy, 1_000 * USD).await;
    let auth = authority_address(&env.market).0;
    let escrow = env.ata(&auth, &usd, &legacy, 0).await;
    let offer = offer_address(&env.market, &lender.pubkey(), 0).0;
    let post = ix(env.market, vec![AccountMeta::new(lender.pubkey(), true), AccountMeta::new(offer, false), AccountMeta::new(lender_ta, false),
                                   AccountMeta::new(escrow, false), AccountMeta::new_readonly(usd, false), AccountMeta::new_readonly(legacy, false),
                                   AccountMeta::new_readonly(system_program::ID, false)],
                  &MarketIx::PostOffer { offer_id: 0, amount: 500_000 * USD, rate_bps: 1200, term_seconds: 90 * 86_400,
                                         cure_seconds: 86_400, max_ltv_bps: 0, decimals: 6 });
    // the lender pays rent for the offer account
    let fund = system_instruction::transfer(&env.payer.pubkey(), &lender.pubkey(), 10_000_000);
    env.send(&[fund, post], &[&lender]).await.unwrap();
    let vault = vault_address(&env.vaults, &borrower.pubkey()).0;
    let vault_ta = env.ata(&vault, &stock, &t22, 10 * USD).await;          // 10 shares, sent before the vault exists
    let create = ix(env.vaults, vec![AccountMeta::new(env.payer.pubkey(), true), AccountMeta::new_readonly(borrower.pubkey(), false),
                                     AccountMeta::new(vault, false), AccountMeta::new_readonly(system_program::ID, false)],
                    &VaultIx::CreateVault);
    let fund = system_instruction::transfer(&env.payer.pubkey(), &borrower.pubkey(), 50_000_000);
    env.send(&[create, fund], &[]).await.unwrap();
    // Lombard lists the stock (3% most a sale may fall under its price) and pushes $350
    let p = env.payer.pubkey();
    let m = env.market;
    let list = ix(m, vec![AccountMeta::new(p, true), AccountMeta::new_readonly(market_address(&m).0, false),
                          AccountMeta::new(price_address(&m, &stock).0, false), AccountMeta::new_readonly(stock, false),
                          AccountMeta::new_readonly(system_program::ID, false)], &MarketIx::ListAsset { max_slippage_bps: 300 });
    env.send(&[list], &[]).await.unwrap();
    let mut s = Setup { env, lender, borrower, usd, stock, lender_ta, borrower_ta, escrow, offer, vault, vault_ta };
    set_price(&mut s, PRICE).await;
    s
}

async fn set_price(s: &mut Setup, price: u128) {
    let m = s.env.market;
    let ix = ix(m, vec![AccountMeta::new_readonly(s.env.payer.pubkey(), true), AccountMeta::new_readonly(market_address(&m).0, false),
                        AccountMeta::new(price_address(&m, &s.stock).0, false)], &MarketIx::SetPrice { price_e18: price });
    s.env.send(&[ix], &[]).await.unwrap();
}

/// Borrow ``amount`` against the vault's 10 shares.
async fn open(s: &mut Setup, amount: u64, nonce: u64) {
    let borrower = s.borrower.insecure_clone();
    let t = terms(s, amount, 10 * USD, nonce);
    let tx = [ed25519(&s.env.risk, &s.env.market, &t), borrow_ix(s, &t)];
    s.env.send(&tx, &[&borrower]).await.unwrap();
}

async fn loan_state(s: &mut Setup) -> Loan {
    let a = s.env.banks.get_account(loan_address(&s.env.market, &s.vault).0).await.unwrap().unwrap();
    borsh::BorshDeserialize::deserialize(&mut &a.data[..]).unwrap()
}

fn valuation_accounts(s: &Setup) -> Vec<AccountMeta> {
    vec![AccountMeta::new_readonly(s.vault_ta, false), AccountMeta::new_readonly(price_address(&s.env.market, &s.stock).0, false)]
}

fn margin_call_ix(s: &Setup, keeper: &Pubkey) -> Instruction {
    let m = s.env.market;
    let mut a = vec![AccountMeta::new_readonly(*keeper, true), AccountMeta::new_readonly(market_address(&m).0, false),
                     AccountMeta::new(loan_address(&m, &s.vault).0, false), AccountMeta::new_readonly(s.offer, false)];
    a.extend(valuation_accounts(s));
    ix(m, a, &MarketIx::MarginCall)
}

fn liquidate_ix(s: &Setup, keeper: &Pubkey, maker: &Pubkey, maker_usd: Pubkey, maker_stock: Pubkey, amount_in: u64, amount_out: u64) -> Instruction {
    let m = s.env.market;
    let mut a = vec![AccountMeta::new_readonly(*keeper, true), AccountMeta::new_readonly(*maker, true),
                     AccountMeta::new_readonly(market_address(&m).0, false), AccountMeta::new(loan_address(&m, &s.vault).0, false),
                     AccountMeta::new_readonly(s.offer, false), AccountMeta::new(s.lender_ta, false), AccountMeta::new(maker_usd, false),
                     AccountMeta::new_readonly(s.usd, false), AccountMeta::new_readonly(spl_token::id(), false),
                     AccountMeta::new(s.vault, false), AccountMeta::new_readonly(s.env.vaults, false),
                     AccountMeta::new_readonly(config_address(&s.env.vaults).0, false), AccountMeta::new_readonly(authority_address(&m).0, false),
                     AccountMeta::new(s.vault_ta, false), AccountMeta::new_readonly(s.stock, false), AccountMeta::new(maker_stock, false),
                     AccountMeta::new_readonly(spl_token_2022::id(), false), AccountMeta::new(s.borrower.pubkey(), false)];
    a.extend(valuation_accounts(s));
    ix(m, a, &MarketIx::Liquidate { amount_in, amount_out, decimals_in: 6, decimals_out: 6 })
}

fn terms(s: &Setup, amount: u64, held: u64, nonce: u64) -> Terms {
    Terms { program: s.env.market, borrower: s.borrower.pubkey(), vault: s.vault, offer: s.offer, amount, max_ltv_bps: 6000,
            levels: Levels { call_bps: 6500, liquidation_bps: 7500, target_bps: 5500 },
            collateral: vec![Collateral { mint: s.stock, amount: held }], nonce, deadline: i64::MAX }
}

fn borrow_ix(s: &Setup, t: &Terms) -> Instruction {
    let m = s.env.market;
    ix(m, vec![AccountMeta::new(s.borrower.pubkey(), true), AccountMeta::new_readonly(market_address(&m).0, false),
               AccountMeta::new(s.offer, false), AccountMeta::new(s.vault, false), AccountMeta::new(loan_address(&m, &s.vault).0, false),
               AccountMeta::new(nonce_address(&m, t.nonce).0, false), AccountMeta::new(s.escrow, false), AccountMeta::new_readonly(s.usd, false),
               AccountMeta::new(s.borrower_ta, false), AccountMeta::new_readonly(spl_token::id(), false),
               AccountMeta::new_readonly(s.env.vaults, false), AccountMeta::new_readonly(config_address(&s.env.vaults).0, false),
               AccountMeta::new_readonly(authority_address(&m).0, false), AccountMeta::new_readonly(sysvar::instructions::ID, false),
               AccountMeta::new_readonly(system_program::ID, false), AccountMeta::new_readonly(s.vault_ta, false)],
       &MarketIx::Borrow { terms: t.clone(), decimals: 6 })
}

fn repay_ix(s: &Setup, amount: u64) -> Instruction {
    let m = s.env.market;
    ix(m, vec![AccountMeta::new(s.borrower.pubkey(), true), AccountMeta::new(loan_address(&m, &s.vault).0, false),
               AccountMeta::new_readonly(s.offer, false), AccountMeta::new(s.lender_ta, false), AccountMeta::new(s.borrower_ta, false),
               AccountMeta::new_readonly(s.usd, false), AccountMeta::new_readonly(spl_token::id(), false), AccountMeta::new(s.vault, false),
               AccountMeta::new_readonly(s.env.vaults, false), AccountMeta::new_readonly(config_address(&s.env.vaults).0, false),
               AccountMeta::new_readonly(authority_address(&m).0, false), AccountMeta::new(s.borrower.pubkey(), false)],
       &MarketIx::Repay { amount, decimals: 6 })
}

fn owner_withdraw(s: &Setup, amount: u64) -> Instruction {
    ix(s.env.vaults, vec![AccountMeta::new_readonly(s.borrower.pubkey(), true), AccountMeta::new_readonly(s.vault, false),
                          AccountMeta::new(s.vault_ta, false), AccountMeta::new_readonly(s.stock, false),
                          AccountMeta::new(spl_associated_token_account::get_associated_token_address_with_program_id(
                              &s.borrower.pubkey(), &s.stock, &spl_token_2022::id()), false),
                          AccountMeta::new_readonly(spl_token_2022::id(), false)],
       &VaultIx::Withdraw { amount, decimals: 6 })
}

#[tokio::test]
async fn borrow_with_lombards_signed_terms_then_repay() {
    let mut s = setup().await;
    let borrower = s.borrower.insecure_clone();
    let t = terms(&s, 1_500 * USD, 10 * USD, 1);
    let ed = ed25519(&s.env.risk, &s.env.market, &t);
    let b = borrow_ix(&s, &t);
    s.env.send(&[ed, b], &[&borrower]).await.unwrap();
    assert_eq!(s.env.balance(&s.borrower_ta).await, 2_500 * USD);
    assert!(s.env.vault_state(&s.vault).await.pledged);

    // pledged: the borrower can't take the shares out
    let stock = s.stock;
    let bpk = borrower.pubkey();
    s.env.ata(&bpk, &stock, &spl_token_2022::id(), 0).await;
    let w = owner_withdraw(&s, 1);
    assert_eq!(custom(s.env.send(&[w], &[&borrower]).await), 2);

    // the same signed terms can't be used twice
    let again = [ed25519(&s.env.risk, &s.env.market, &t), borrow_ix(&s, &t)];
    assert!(s.env.send(&again, &[&borrower]).await.is_err());

    // repaid in full (straight to the lender): unpledged, the loan closed
    let before = s.env.balance(&s.lender_ta).await;
    let r = repay_ix(&s, 2_000 * USD);
    s.env.send(&[r], &[&borrower]).await.unwrap();
    let paid = s.env.balance(&s.lender_ta).await - before;
    assert!((1_500 * USD..1_500 * USD + 1_000).contains(&paid), "paid {paid}");
    assert!(!s.env.vault_state(&s.vault).await.pledged);
    assert!(s.env.banks.get_account(loan_address(&s.env.market, &s.vault).0).await.unwrap().is_none());
    let w = owner_withdraw(&s, 10 * USD);
    s.env.send(&[w], &[&borrower]).await.unwrap();
}

#[tokio::test]
async fn terms_not_signed_by_lombard_or_changed_after_signing_are_refused() {
    let mut s = setup().await;
    let borrower = s.borrower.insecure_clone();
    let t = terms(&s, 1_500 * USD, 10 * USD, 2);
    let stranger = Keypair::new();
    let forged = [ed25519(&stranger, &s.env.market, &t), borrow_ix(&s, &t)];
    assert_eq!(custom(s.env.send(&forged, &[&borrower]).await), 2);
    let mut more = t.clone();
    more.amount = 400_000 * USD;
    let changed = [ed25519(&s.env.risk, &s.env.market, &t), borrow_ix(&s, &more)];
    assert_eq!(custom(s.env.send(&changed, &[&borrower]).await), 2);
    let mut elsewhere = t.clone();
    elsewhere.program = Pubkey::new_unique();                         // terms for another program
    let other = [ed25519(&s.env.risk, &elsewhere.program.clone(), &elsewhere), borrow_ix(&s, &elsewhere)];
    assert_eq!(custom(s.env.send(&other, &[&borrower]).await), 2);
    let unsigned = [borrow_ix(&s, &t)];
    assert_eq!(custom(s.env.send(&unsigned, &[&borrower]).await), 2);
}

#[tokio::test]
async fn the_vault_must_hold_what_lombard_priced() {
    let mut s = setup().await;
    let borrower = s.borrower.insecure_clone();
    let t = terms(&s, 1_500 * USD, 20 * USD, 3);                     // priced 20 shares; the vault holds 10
    let tx = [ed25519(&s.env.risk, &s.env.market, &t), borrow_ix(&s, &t)];
    assert_eq!(custom(s.env.send(&tx, &[&borrower]).await), 5);
}

#[tokio::test]
async fn only_the_lender_withdraws_unlent_money() {
    let mut s = setup().await;
    let m = s.env.market;
    let stranger = Keypair::new();
    let usd = s.usd;
    let sta = s.env.ata(&stranger.pubkey(), &usd, &spl_token::id(), 0).await;
    let w = |who: &Keypair, to: Pubkey| ix(m, vec![AccountMeta::new_readonly(who.pubkey(), true), AccountMeta::new(s.offer, false),
                                                   AccountMeta::new(s.escrow, false), AccountMeta::new(to, false),
                                                   AccountMeta::new_readonly(s.usd, false), AccountMeta::new_readonly(spl_token::id(), false),
                                                   AccountMeta::new_readonly(authority_address(&m).0, false)],
                                           &MarketIx::WithdrawOffer { amount: 100 * USD, decimals: 6 });
    let bad = w(&stranger, sta);
    assert_eq!(custom(s.env.send(&[bad], &[&stranger]).await), 1);
    let lender = s.lender.insecure_clone();
    let good = w(&lender, s.lender_ta);
    s.env.send(&[good], &[&lender]).await.unwrap();
    assert_eq!(s.env.balance(&s.lender_ta).await, 500_000 * USD + 100 * USD);
}

/// The back end's terms bytes (app/onchain/solana.py, terms_message) are what this program signs over.
#[test]
fn python_terms_message_matches() {
    use std::str::FromStr;
    let k = |s: &str| Pubkey::from_str(s).unwrap();
    let t = Terms { program: k("2MLx4myNoH4MbhJP3ErWVAW5bkK3B4GqaoMphYKuxE1X"), borrower: k("HjkMcxJk5DxZzKBpJmP6Br9WX431fsT5ZnjbFhtu5mtf"), vault: k("Eq5g1mwKfxqCdFyda5QvkMLStdbPNdKAt4kHRL5CpNxD"),
                    offer: k("DiDwW3ZZanqdPLM6ToinvRMRJ1UjcBKmnWtKp22XKA7i"), amount: 100_000_000, max_ltv_bps: 6000,
                    levels: Levels { call_bps: 6500, liquidation_bps: 7500, target_bps: 5500 },
                    collateral: vec![Collateral { mint: k("5Tyt4BbqCuVJEKmw7ENmKriofmDyiZnXs588ECpPG8Rw"), amount: 2_000_000 },
                                     Collateral { mint: k("B1w9H2kkNK5gFNYV9zCEjqTyCYERjJqg35jrhAsVRUUn"), amount: 2_000_000 }],
                    nonce: 7, deadline: 1_800_000_000 };
    let msg = terms_message(&k("2MLx4myNoH4MbhJP3ErWVAW5bkK3B4GqaoMphYKuxE1X"), &t);
    let py = "1411dc269e0dca1f4e37d749e29ad4ae89af3904ca73e1e20a31b4830c3872caf8ae6833ca3aea9807b63aa247971b846a1aea963f2bcf779aac4327987493a4cd79179df084a4c5798e9102f1e9a8002c81095b003ec30ac84aa6bb9eace8bebcdbafed8316c3bee2766a84980684a47991eb35e88a82c5f01d213bad083bd900e1f50500000000701764194c1d7c1502000000425829d80410e6763bc8e72590498f63a9a989bcc9904d0ac6defe652a9cabfa80841e000000000094d216aed75740857666adc51cc6bfe08acbc45630fbf0f1da56ac43d8a2a51780841e0000000000070000000000000000d2496b00000000";
    let hex: String = msg.iter().map(|b| format!("{b:02x}")).collect();
    assert_eq!(hex, py);
}

#[tokio::test]
async fn a_wallet_may_add_its_own_instructions_first() {
    let mut s = setup().await;
    let borrower = s.borrower.insecure_clone();
    let t = terms(&s, 1_500 * USD, 10 * USD, 11);
    let fee = solana_sdk::compute_budget::ComputeBudgetInstruction::set_compute_unit_price(1_000);   // as a wallet adds
    let tx = [fee, ed25519(&s.env.risk, &s.env.market, &t), borrow_ix(&s, &t)];
    s.env.send(&tx, &[&borrower]).await.unwrap();
    assert!(loan_state(&mut s).await.open);
}

#[tokio::test]
async fn margin_call_then_cured() {
    let mut s = setup().await;
    open(&mut s, 1_500 * USD, 21).await;                           // $3,500 of shares: LTV 42.9%
    let keeper = s.env.payer.pubkey();
    let healthy = margin_call_ix(&s, &keeper);
    assert_eq!(custom(s.env.send(&[healthy], &[]).await), 9);       // nothing to call
    set_price(&mut s, PRICE * 230 / 350).await;                    // $2,300: LTV 65.2%, past the 65% call level
    let call = margin_call_ix(&s, &keeper);
    s.env.send(&[call], &[]).await.unwrap();
    assert!(loan_state(&mut s).await.call_deadline > 0);
    set_price(&mut s, PRICE).await;
    let cure = margin_call_ix(&s, &keeper);
    s.env.send(&[cure], &[]).await.unwrap();
    assert_eq!(loan_state(&mut s).await.call_deadline, 0);
    let stranger = Keypair::new();
    let not_keeper = margin_call_ix(&s, &stranger.pubkey());
    assert_eq!(custom(s.env.send(&[not_keeper], &[&stranger]).await), 1);
}

#[tokio::test]
async fn a_sale_to_a_market_maker_past_the_liquidation_level() {
    let mut s = setup().await;
    open(&mut s, 1_500 * USD, 31).await;
    let keeper = s.env.payer.pubkey();
    let maker = Keypair::new();
    let (usd, stock) = (s.usd, s.stock);
    let maker_usd = s.env.ata(&maker.pubkey(), &usd, &spl_token::id(), 10_000 * USD).await;
    let maker_stock = s.env.ata(&maker.pubkey(), &stock, &spl_token_2022::id(), 0).await;

    // healthy: no sale
    let early = liquidate_ix(&s, &keeper, &maker.pubkey(), maker_usd, maker_stock, 5 * USD, 1_700 * USD);
    assert_eq!(custom(s.env.send(&[early], &[&maker]).await), 9);

    set_price(&mut s, PRICE * 190 / 350).await;                    // $1,900: LTV 78.9%, past 75%
    // under the floor ($950 of shares, 3% allowed: at least $921.50)
    let cheap = liquidate_ix(&s, &keeper, &maker.pubkey(), maker_usd, maker_stock, 5 * USD, 900 * USD);
    assert_eq!(custom(s.env.send(&[cheap], &[&maker]).await), 10);
    // more than brings it back to the 55% target (about $1,011)
    let all = liquidate_ix(&s, &keeper, &maker.pubkey(), maker_usd, maker_stock, 10 * USD, 1_850 * USD);
    assert_eq!(custom(s.env.send(&[all], &[&maker]).await), 4);
    // a stranger can't run sales
    let stranger = Keypair::new();
    let rogue = liquidate_ix(&s, &stranger.pubkey(), &maker.pubkey(), maker_usd, maker_stock, 5 * USD, 940 * USD);
    assert_eq!(custom(s.env.send(&[rogue], &[&stranger, &maker]).await), 1);

    let before = s.env.balance(&s.lender_ta).await;
    let sale = liquidate_ix(&s, &keeper, &maker.pubkey(), maker_usd, maker_stock, 5 * USD, 940 * USD);
    s.env.send(&[sale], &[&maker]).await.unwrap();
    assert_eq!(s.env.balance(&s.lender_ta).await - before, 940 * USD);   // straight to the lender
    assert_eq!(s.env.balance(&maker_stock).await, 5 * USD);
    assert_eq!(s.env.balance(&s.vault_ta).await, 5 * USD);
    let l = loan_state(&mut s).await;
    assert!(l.open && (560 * USD..560 * USD + 1_000).contains(&l.debt), "debt {}", l.debt);
    assert!(s.env.vault_state(&s.vault).await.pledged);
}


/// Lombard's Ed25519 instruction over a withdrawal's digest.
fn ed25519_withdrawal(signer: &Keypair, w: &Withdrawal) -> Instruction {
    let msg = withdrawal_digest(w);
    let sig = signer.sign_message(&msg);
    let mut d = vec![1u8, 0];
    for v in [16u16, 0xFFFF, 80, 0xFFFF, 112, 32, 0xFFFF] {
        d.extend_from_slice(&v.to_le_bytes());
    }
    d.extend_from_slice(sig.as_ref());
    d.extend_from_slice(signer.pubkey().as_ref());
    d.extend_from_slice(&msg);
    Instruction { program_id: ED25519_PROGRAM, accounts: vec![], data: d }
}

fn withdraw_ix(s: &Setup, w: &Withdrawal, dest: Pubkey) -> Instruction {
    let m = s.env.market;
    let mut a = vec![AccountMeta::new(s.borrower.pubkey(), true), AccountMeta::new_readonly(market_address(&m).0, false),
                     AccountMeta::new_readonly(loan_address(&m, &s.vault).0, false), AccountMeta::new_readonly(s.vault, false),
                     AccountMeta::new_readonly(s.env.vaults, false), AccountMeta::new_readonly(config_address(&s.env.vaults).0, false),
                     AccountMeta::new_readonly(authority_address(&m).0, false), AccountMeta::new(nonce_address(&m, w.nonce).0, false),
                     AccountMeta::new_readonly(system_program::ID, false), AccountMeta::new_readonly(sysvar::instructions::ID, false),
                     AccountMeta::new(s.vault_ta, false), AccountMeta::new_readonly(s.stock, false), AccountMeta::new(dest, false),
                     AccountMeta::new_readonly(spl_token_2022::id(), false)];
    a.extend(valuation_accounts(s));
    ix(m, a, &MarketIx::WithdrawCollateral { w: w.clone(), decimals: 6 })
}

#[tokio::test]
async fn part_of_the_collateral_comes_back_while_the_loan_stays_open() {
    let mut s = setup().await;
    open(&mut s, 1_500 * USD, 41).await;                           // 10 shares at $350: LTV 42.9%
    let borrower = s.borrower.insecure_clone();
    let stock = s.stock;
    let bpk = borrower.pubkey();
    let own = s.env.ata(&bpk, &stock, &spl_token_2022::id(), 0).await;
    let stranger = Keypair::new();
    let theirs = s.env.ata(&stranger.pubkey(), &stock, &spl_token_2022::id(), 0).await;
    let (market, loan, mint) = (s.env.market, loan_address(&s.env.market, &s.vault).0, s.stock);
    let w = move |amount: u64, nonce: u64, max: u16| Withdrawal { program: market, loan, mint, amount, max_ltv_bps: max, nonce,
                                                                  deadline: i64::MAX };
    // 2 shares to the owner, Lombard's limit 60%: LTV 53.6% after
    let ok = w(2 * USD, 1, 6000);
    let tx = [ed25519_withdrawal(&s.env.risk, &ok), withdraw_ix(&s, &ok, own)];
    s.env.send(&tx, &[&borrower]).await.unwrap();
    assert_eq!(s.env.balance(&own).await, 2 * USD);
    assert_eq!(s.env.balance(&s.vault_ta).await, 8 * USD);
    // too much: 4 more would leave LTV 107% (Lombard's limit 60%)
    let much = w(4 * USD, 2, 6000);
    let tx = [ed25519_withdrawal(&s.env.risk, &much), withdraw_ix(&s, &much, own)];
    assert_eq!(custom(s.env.send(&tx, &[&borrower]).await), 4);
    // not to an address the owner has not saved
    let away = w(USD, 3, 6000);
    let tx = [ed25519_withdrawal(&s.env.risk, &away), withdraw_ix(&s, &away, theirs)];
    assert_eq!(custom(s.env.send(&tx, &[&borrower]).await), 1);
    // not without Lombard's signature
    let forged = w(USD, 4, 9000);
    let tx = [ed25519_withdrawal(&stranger, &forged), withdraw_ix(&s, &forged, own)];
    assert_eq!(custom(s.env.send(&tx, &[&borrower]).await), 2);
    // the same approval once only
    let tx = [ed25519_withdrawal(&s.env.risk, &ok), withdraw_ix(&s, &ok, own)];
    assert!(s.env.send(&tx, &[&borrower]).await.is_err());
}


/// The back end's withdrawal bytes (app/onchain/solana.py, withdrawal_bytes) are what this program signs over.
#[test]
fn python_withdrawal_bytes_match() {
    use std::str::FromStr;
    let k = |s: &str| Pubkey::from_str(s).unwrap();
    let w = Withdrawal { program: k("2MLx4myNoH4MbhJP3ErWVAW5bkK3B4GqaoMphYKuxE1X"), loan: k("3Ze2GJReGTj9imFaDjH3NUS9mPSNdUSeFcxHUREfiRdb"),
                         mint: k("5Tyt4BbqCuVJEKmw7ENmKriofmDyiZnXs588ECpPG8Rw"), amount: 2_000_000, max_ltv_bps: 6000, nonce: 77,
                         deadline: 1_800_000_000 };
    let hex: String = borsh::to_vec(&w).unwrap().iter().map(|b| format!("{b:02x}")).collect();
    assert_eq!(hex, "1411dc269e0dca1f4e37d749e29ad4ae89af3904ca73e1e20a31b4830c3872ca2613d206a91dc8c6006bd2f1a37909c4dedf89bb226927169591be0bc33be112425829d80410e6763bc8e72590498f63a9a989bcc9904d0ac6defe652a9cabfa80841e000000000070174d0000000000000000d2496b00000000");
}
