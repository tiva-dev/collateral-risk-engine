//! Lombard Markets loans on Solana (11 Dec 2026). The Solana counterpart of LombardMarketV2:
//!
//! - A lender posts an offer and funds it into the market's escrow (automatic: pays at once).
//! - A borrower borrows against what their Lombard vault (lombard-vault) holds, with terms
//!   Lombard's risk signer signed (Ed25519, checked through the instructions sysvar). The terms
//!   bind the borrower, the vault, the offer, the amount, the levels and the least of each token
//!   the vault must hold; each nonce is used once. The vault is pledged while the loan is open.
//! - Repayment goes straight to the lender, with simple interest; paid in full, the vault is
//!   unpledged and the loan closed.
//!
//! - Prices: the admin lists each collateral token (with the most a sale may fall below Lombard's
//!   price); the keeper pushes prices. A price older than 4 days is refused.
//! - Margin calls: past the loan's call level the keeper opens a call; the borrower has the
//!   offer's cure window. Back under the call level, the call is cleared.
//! - Sales: past the liquidation level, after an uncured call, or after maturity, the keeper sells
//!   collateral to a market maker who signs the same transaction and pays the lender at once. The
//!   price can't be under Lombard's price less the asset's slippage, and the sale can't raise more
//!   than brings the loan back to its target (or repays it, after maturity).
//!
//! Test networks only until the security audit.

// The instructions-sysvar helpers and system paths are marked deprecated in Solana 2.x in favour
// of split crates; the old paths still work and keep the dependency list short.
#![allow(deprecated, clippy::too_many_arguments)]

use borsh::{BorshDeserialize, BorshSerialize};
use lombard_vault::{Instruction as VaultIx, Vault};
use solana_program::{
    account_info::{next_account_info, AccountInfo},
    clock::Clock,
    entrypoint::ProgramResult,
    instruction::{AccountMeta, Instruction},
    program::invoke_signed,
    program_error::ProgramError,
    pubkey::Pubkey,
    rent::Rent,
    system_instruction, system_program,
    sysvar::{instructions as ix_sysvar, Sysvar},
    bpf_loader_upgradeable,
};
use spl_token_2022::{extension::StateWithExtensions, state::Account as TokenAccount};

pub const BPS: u128 = 10_000;
pub const YEAR: u128 = 365 * 24 * 3600;
pub const MARKET_SEED: &[u8] = b"market";
pub const AUTHORITY_SEED: &[u8] = b"authority";
pub const OFFER_SEED: &[u8] = b"offer";
pub const LOAN_SEED: &[u8] = b"loan";
pub const NONCE_SEED: &[u8] = b"nonce";
pub const PRICE_SEED: &[u8] = b"price";
pub const MAX_PRICE_AGE: i64 = 4 * 24 * 3600;
pub const MAX_COLLATERAL: usize = 4;
pub const E18: u128 = 1_000_000_000_000_000_000;
pub const ED25519_PROGRAM: Pubkey = solana_program::pubkey!("Ed25519SigVerify111111111111111111111111111");

#[cfg(not(feature = "no-entrypoint"))]
solana_program::entrypoint!(process_instruction);

#[derive(BorshSerialize, BorshDeserialize, Debug, Clone, PartialEq)]
pub struct Levels {
    pub call_bps: u16,
    pub liquidation_bps: u16,
    pub target_bps: u16,
}

#[derive(BorshSerialize, BorshDeserialize, Debug, Clone, PartialEq)]
pub struct Collateral {
    pub mint: Pubkey,
    pub amount: u64,
}

/// A withdrawal Lombard approved while the loan stays open: what Lombard's risk signer signs is
/// sha256(borsh(Withdrawal)). The program re-checks the LTV after moving the tokens.
#[derive(BorshSerialize, BorshDeserialize, Debug, Clone, PartialEq)]
pub struct Withdrawal {
    pub program: Pubkey,
    pub loan: Pubkey,
    pub mint: Pubkey,
    pub amount: u64,
    pub max_ltv_bps: u16,
    pub nonce: u64,
    pub deadline: i64,
}

/// What Lombard's risk signer signs: sha256(borsh(Terms)), carried inline in an Ed25519 instruction
/// anywhere before Borrow in the same transaction (wallets may add their own instructions). The
/// terms name this program (``program``), so they can't be used with any other.
#[derive(BorshSerialize, BorshDeserialize, Debug, Clone, PartialEq)]
pub struct Terms {
    pub program: Pubkey,
    pub borrower: Pubkey,
    pub vault: Pubkey,
    pub offer: Pubkey,
    pub amount: u64,
    pub max_ltv_bps: u16,
    pub levels: Levels,
    pub collateral: Vec<Collateral>,
    pub nonce: u64,
    pub deadline: i64,
}

#[derive(BorshSerialize, BorshDeserialize, Debug, Clone, PartialEq)]
pub enum MarketIx {
    /// [payer (signer, w: the program's upgrade authority), market config (w), system program, program data]
    Init { admin: Pubkey, risk_signer: Pubkey, keeper: Pubkey, vault_program: Pubkey },
    /// [lender (signer, w), offer (w), lender token account (w), escrow (w), mint, token program, system program]
    PostOffer { offer_id: u64, amount: u64, rate_bps: u16, term_seconds: u32, cure_seconds: u32, max_ltv_bps: u16, decimals: u8 },
    /// [lender (signer), offer (w), escrow (w), lender token account (w), mint, token program, authority]
    WithdrawOffer { amount: u64, decimals: u8 },
    /// [borrower (signer, w), market config, offer (w), vault (w), loan (w), nonce (w), escrow (w), mint,
    ///  receiver token account (w), token program, vault program, vault config, authority, instructions
    ///  sysvar, system program, then the vault's token account for each collateral entry]
    Borrow { terms: Terms, decimals: u8 },
    /// [payer (signer), loan (w), offer, lender token account (w), payer token account (w), mint, token
    ///  program, vault (w), vault program, vault config, authority, borrower (w: rent back on close)]
    Repay { amount: u64, decimals: u8 },
    /// [admin (signer, w), market config, price (w), mint, system program]
    ListAsset { max_slippage_bps: u16 },
    /// [keeper (signer), market config, price (w)]
    SetPrice { price_e18: u128 },
    /// [admin (signer), market config (w)]
    SetRoles { keeper: Pubkey, risk_signer: Pubkey },
    /// [keeper (signer), market config, loan (w), offer, then (vault token account, price) per collateral token]
    MarginCall,
    /// [keeper (signer), maker (signer), market config, loan (w), offer, lender token account (w), maker's
    ///  loan-token account (w), loan mint, loan token program, vault (w), vault program, vault config,
    ///  authority, vault's account of the token sold (w), that token's mint, maker's account for it (w),
    ///  its token program, borrower (w: rent back on close), then (vault token account, price) per
    ///  collateral token]
    Liquidate { amount_in: u64, amount_out: u64, decimals_in: u8, decimals_out: u8 },
    /// [owner (signer, w), market config, loan, vault, vault program, vault config, authority, nonce (w),
    ///  system program, instructions sysvar, vault's token account (w), mint, destination (w), token
    ///  program, then (vault token account, price) per collateral token]
    WithdrawCollateral { w: Withdrawal, decimals: u8 },
}

#[derive(BorshSerialize, BorshDeserialize, Debug, Clone, PartialEq)]
pub struct MarketConfig {
    pub admin: Pubkey,
    pub risk_signer: Pubkey,
    pub keeper: Pubkey,
    pub vault_program: Pubkey,
    pub bump: u8,
}

#[derive(BorshSerialize, BorshDeserialize, Debug, Clone, PartialEq)]
pub struct Offer {
    pub lender: Pubkey,
    pub mint: Pubkey,
    pub available: u64,
    pub rate_bps: u16,
    pub term_seconds: u32,
    pub cure_seconds: u32,
    pub max_ltv_bps: u16,
    pub open: bool,
    pub bump: u8,
}

#[derive(BorshSerialize, BorshDeserialize, Debug, Clone, PartialEq)]
pub struct Price {
    pub mint: Pubkey,
    /// Loan-token base units per base unit of this token, times 1e18.
    pub price_e18: u128,
    pub updated_at: i64,
    pub max_slippage_bps: u16,
    pub bump: u8,
}

#[derive(BorshSerialize, BorshDeserialize, Debug, Clone, PartialEq)]
pub struct Loan {
    pub vault: Pubkey,
    pub borrower: Pubkey,
    pub offer: Pubkey,
    pub debt: u64,
    pub accrued_at: i64,
    pub maturity: i64,
    pub rate_bps: u16,
    pub levels: Levels,
    pub call_deadline: i64,
    pub collateral: Vec<Pubkey>,
    pub open: bool,
    pub bump: u8,
}

pub const CONFIG_LEN: usize = 32 * 4 + 1;
pub const OFFER_LEN: usize = 32 + 32 + 8 + 2 + 4 + 4 + 2 + 1 + 1;
pub const LOAN_LEN: usize = 32 * 3 + 8 + 8 + 8 + 2 + 6 + 8 + 4 + 32 * MAX_COLLATERAL + 1 + 1;
pub const PRICE_LEN: usize = 32 + 16 + 8 + 2 + 1;

#[repr(u32)]
pub enum MarketError {
    NotAllowed = 1,
    BadSignature = 2,
    Expired = 3,
    TooMuch = 4,
    NotHeld = 5,
    WrongAccount = 6,
    Closed = 7,
    StalePrice = 8,
    NotLiquidatable = 9,
    BelowFloor = 10,
    TooManyAssets = 11,
}

impl From<MarketError> for ProgramError {
    fn from(e: MarketError) -> Self {
        ProgramError::Custom(e as u32)
    }
}

pub fn market_address(p: &Pubkey) -> (Pubkey, u8) { Pubkey::find_program_address(&[MARKET_SEED], p) }
pub fn authority_address(p: &Pubkey) -> (Pubkey, u8) { Pubkey::find_program_address(&[AUTHORITY_SEED], p) }
pub fn offer_address(p: &Pubkey, lender: &Pubkey, id: u64) -> (Pubkey, u8) {
    Pubkey::find_program_address(&[OFFER_SEED, lender.as_ref(), &id.to_le_bytes()], p)
}
pub fn loan_address(p: &Pubkey, vault: &Pubkey) -> (Pubkey, u8) { Pubkey::find_program_address(&[LOAN_SEED, vault.as_ref()], p) }
pub fn nonce_address(p: &Pubkey, nonce: u64) -> (Pubkey, u8) {
    Pubkey::find_program_address(&[NONCE_SEED, &nonce.to_le_bytes()], p)
}
pub fn price_address(p: &Pubkey, mint: &Pubkey) -> (Pubkey, u8) { Pubkey::find_program_address(&[PRICE_SEED, mint.as_ref()], p) }

/// borsh(Terms): the terms as the Borrow instruction carries them (they must name ``program_id``).
pub fn terms_message(program_id: &Pubkey, t: &Terms) -> Vec<u8> {
    debug_assert_eq!(&t.program, program_id);
    borsh::to_vec(t).expect("terms serialize")
}

/// What Lombard's risk signer signs: the SHA-256 of the terms.
pub fn terms_digest(program_id: &Pubkey, t: &Terms) -> [u8; 32] {
    solana_program::hash::hashv(&[&terms_message(program_id, t)]).to_bytes()
}

/// What Lombard's risk signer signs for a withdrawal: the SHA-256 of borsh(Withdrawal).
pub fn withdrawal_digest(w: &Withdrawal) -> [u8; 32] {
    solana_program::hash::hashv(&[&borsh::to_vec(w).expect("withdrawal serializes")]).to_bytes()
}

/// One-time setup must come from the program's upgrade authority (no one else can claim it first).
/// A program loaded natively by the test harness has no program-data account; a deployed
/// upgradeable program always has one.
pub fn check_upgrade_authority(program_id: &Pubkey, program_data: &AccountInfo, payer: &Pubkey) -> ProgramResult {
    let (pd, _) = Pubkey::find_program_address(&[program_id.as_ref()], &bpf_loader_upgradeable::id());
    if program_data.key != &pd {
        return Err(MarketError::WrongAccount.into());
    }
    if program_data.data_is_empty() && program_data.owner == &system_program::ID {
        return Ok(());
    }
    let d = program_data.try_borrow_data()?;
    // UpgradeableLoaderState::ProgramData { slot: u64, upgrade_authority_address: Option<Pubkey> }
    if program_data.owner != &bpf_loader_upgradeable::id() || d.len() < 45 || d[0..4] != 3u32.to_le_bytes() || d[12] != 1
        || &d[13..45] != payer.as_ref()
    {
        return Err(MarketError::NotAllowed.into());
    }
    Ok(())
}

fn load<T: BorshDeserialize>(a: &AccountInfo, owner: &Pubkey) -> Result<T, ProgramError> {
    if a.owner != owner {
        return Err(MarketError::WrongAccount.into());
    }
    let data = a.try_borrow_data()?;
    T::deserialize(&mut &data[..]).map_err(|_| ProgramError::InvalidAccountData)
}

fn store<T: BorshSerialize>(a: &AccountInfo, v: &T) -> ProgramResult {
    let mut data = a.try_borrow_mut_data()?;
    v.serialize(&mut &mut data[..]).map_err(|_| ProgramError::AccountDataTooSmall)
}

fn create_pda<'a>(payer: &AccountInfo<'a>, pda: &AccountInfo<'a>, sys: &AccountInfo<'a>, program_id: &Pubkey, len: usize,
                  seeds: &[&[u8]]) -> ProgramResult {
    if !pda.data_is_empty() || pda.lamports() > 0 {
        return Err(ProgramError::AccountAlreadyInitialized);
    }
    let rent = Rent::get()?.minimum_balance(len);
    invoke_signed(&system_instruction::create_account(payer.key, pda.key, rent, len as u64, program_id),
                  &[payer.clone(), pda.clone(), sys.clone()], &[seeds])
}

fn token(a: &AccountInfo, token_program: &Pubkey) -> Result<TokenAccount, ProgramError> {
    if a.owner != token_program {
        return Err(MarketError::WrongAccount.into());
    }
    let data = a.try_borrow_data()?;
    Ok(StateWithExtensions::<TokenAccount>::unpack(&data)?.base)
}

#[allow(clippy::too_many_arguments)]
fn transfer<'a>(token_program: &AccountInfo<'a>, from: &AccountInfo<'a>, mint: &AccountInfo<'a>, to: &AccountInfo<'a>,
                authority: &AccountInfo<'a>, amount: u64, decimals: u8, seeds: Option<&[&[u8]]>) -> ProgramResult {
    spl_token_2022::check_spl_token_program_account(token_program.key)?;
    let ix = spl_token_2022::instruction::transfer_checked(token_program.key, from.key, mint.key, to.key, authority.key, &[],
                                                           amount, decimals)?;
    let accts = [from.clone(), mint.clone(), to.clone(), authority.clone(), token_program.clone()];
    match seeds {
        Some(s) => invoke_signed(&ix, &accts, &[s]),
        None => invoke_signed(&ix, &accts, &[]),
    }
}

/// Some instruction before this one must be the Ed25519 program verifying one signature by
/// ``signer`` over exactly ``message``, with the signature, key and message all inline (so where it
/// sits, and what else the wallet adds, does not matter).
fn check_signed(sysvar: &AccountInfo, signer: &Pubkey, message: &[u8]) -> ProgramResult {
    if sysvar.key != &ix_sysvar::ID {
        return Err(MarketError::WrongAccount.into());
    }
    let current = ix_sysvar::load_current_index_checked(sysvar)? as usize;
    for i in 0..current {
        let ed = ix_sysvar::load_instruction_at_checked(i, sysvar)?;
        let d = &ed.data;
        if ed.program_id != ED25519_PROGRAM || d.len() < 16 || d[0] != 1 {
            continue;
        }
        let u16_at = |i: usize| u16::from_le_bytes([d[i], d[i + 1]]) as usize;
        let (sig_ix, pk_off, pk_ix, msg_off, msg_len, msg_ix) = (u16_at(4), u16_at(6), u16_at(8), u16_at(10), u16_at(12), u16_at(14));
        if sig_ix == 0xFFFF && pk_ix == 0xFFFF && msg_ix == 0xFFFF && d.len() >= pk_off + 32 && d.len() >= msg_off + msg_len
            && &d[pk_off..pk_off + 32] == signer.as_ref() && &d[msg_off..msg_off + msg_len] == message
        {
            return Ok(());
        }
    }
    Err(MarketError::BadSignature.into())
}

/// The vault's collateral at Lombard's pushed prices: (total, per token in loan order). The accounts
/// come in pairs: the vault's token account and the token's price account.
fn valuation<'a, 'b>(program_id: &Pubkey, loan: &Loan, it: &mut std::slice::Iter<'a, AccountInfo<'b>>, now: i64)
    -> Result<(u128, Vec<(u128, u16)>), ProgramError>
{
    let (mut total, mut each) = (0u128, Vec::new());
    for mint in &loan.collateral {
        let (ta_ai, px_ai) = (next_account_info(it)?, next_account_info(it)?);
        spl_token_2022::check_spl_token_program_account(ta_ai.owner)?;
        let ta = token(ta_ai, ta_ai.owner)?;
        if ta.owner != loan.vault || ta.mint != *mint || px_ai.key != &price_address(program_id, mint).0 {
            return Err(MarketError::WrongAccount.into());
        }
        let px: Price = load(px_ai, program_id)?;
        if px.updated_at == 0 || now - px.updated_at > MAX_PRICE_AGE {
            return Err(MarketError::StalePrice.into());
        }
        total += ta.amount as u128 * px.price_e18 / E18;
        each.push((px.price_e18, px.max_slippage_bps));
    }
    Ok((total, each))
}

fn ltv_bps(debt: u64, value: u128) -> u128 {
    (debt as u128 * BPS).checked_div(value).unwrap_or(u128::MAX)     // nothing held: infinitely past every level
}

fn close<'a>(loan_ai: &AccountInfo<'a>, to: &AccountInfo<'a>) -> ProgramResult {
    let lamports = loan_ai.lamports();
    **loan_ai.try_borrow_mut_lamports()? = 0;
    **to.try_borrow_mut_lamports()? += lamports;
    loan_ai.try_borrow_mut_data()?.fill(0);
    loan_ai.realloc(0, false)?;
    loan_ai.assign(&system_program::ID);
    Ok(())
}

fn release<'a>(vault_program: &AccountInfo<'a>, authority: &AccountInfo<'a>, vault_config: &AccountInfo<'a>, vault: &AccountInfo<'a>,
               source: &AccountInfo<'a>, mint: &AccountInfo<'a>, dest: &AccountInfo<'a>, token_program: &AccountInfo<'a>,
               amount: u64, decimals: u8, bump: u8) -> ProgramResult {
    let ix = Instruction {
        program_id: *vault_program.key,
        accounts: vec![AccountMeta::new_readonly(*authority.key, true), AccountMeta::new_readonly(*vault_config.key, false),
                       AccountMeta::new_readonly(*vault.key, false), AccountMeta::new(*source.key, false),
                       AccountMeta::new_readonly(*mint.key, false), AccountMeta::new(*dest.key, false),
                       AccountMeta::new_readonly(*token_program.key, false)],
        data: borsh::to_vec(&VaultIx::Release { amount, decimals }).map_err(|_| ProgramError::InvalidInstructionData)?,
    };
    invoke_signed(&ix, &[authority.clone(), vault_config.clone(), vault.clone(), source.clone(), mint.clone(), dest.clone(),
                         token_program.clone(), vault_program.clone()],
                  &[&[AUTHORITY_SEED, &[bump]]])
}

fn debt_now(l: &Loan, now: i64) -> u64 {
    let dt = (now - l.accrued_at).max(0) as u128;
    let d = l.debt as u128;
    (d + d * l.rate_bps as u128 * dt / (BPS * YEAR)) as u64
}

fn pledge<'a>(vault_program: &AccountInfo<'a>, authority: &AccountInfo<'a>, vault_config: &AccountInfo<'a>, vault: &AccountInfo<'a>,
              pledged: bool, bump: u8) -> ProgramResult {
    let ix = Instruction {
        program_id: *vault_program.key,
        accounts: vec![AccountMeta::new_readonly(*authority.key, true), AccountMeta::new_readonly(*vault_config.key, false),
                       AccountMeta::new(*vault.key, false)],
        data: borsh::to_vec(&VaultIx::SetPledged { pledged }).map_err(|_| ProgramError::InvalidInstructionData)?,
    };
    invoke_signed(&ix, &[authority.clone(), vault_config.clone(), vault.clone(), vault_program.clone()],
                  &[&[AUTHORITY_SEED, &[bump]]])
}

pub fn process_instruction(program_id: &Pubkey, accounts: &[AccountInfo], data: &[u8]) -> ProgramResult {
    let ix = MarketIx::try_from_slice(data).map_err(|_| ProgramError::InvalidInstructionData)?;
    let it = &mut accounts.iter();
    let now = Clock::get()?.unix_timestamp;
    match ix {
        MarketIx::Init { admin, risk_signer, keeper, vault_program } => {
            let (payer, cfg, sys, pdata) = (next_account_info(it)?, next_account_info(it)?, next_account_info(it)?, next_account_info(it)?);
            let (key, bump) = market_address(program_id);
            if !payer.is_signer || cfg.key != &key || sys.key != &system_program::ID {
                return Err(MarketError::NotAllowed.into());
            }
            check_upgrade_authority(program_id, pdata, payer.key)?;
            create_pda(payer, cfg, sys, program_id, CONFIG_LEN, &[MARKET_SEED, &[bump]])?;
            store(cfg, &MarketConfig { admin, risk_signer, keeper, vault_program, bump })
        }
        MarketIx::PostOffer { offer_id, amount, rate_bps, term_seconds, cure_seconds, max_ltv_bps, decimals } => {
            let (lender, offer, from, escrow, mint, tp, sys) = (next_account_info(it)?, next_account_info(it)?, next_account_info(it)?,
                next_account_info(it)?, next_account_info(it)?, next_account_info(it)?, next_account_info(it)?);
            let (key, bump) = offer_address(program_id, lender.key, offer_id);
            if !lender.is_signer || offer.key != &key || term_seconds == 0 || max_ltv_bps as u128 >= BPS {
                return Err(MarketError::NotAllowed.into());
            }
            let esc = token(escrow, tp.key)?;
            if esc.owner != authority_address(program_id).0 || esc.mint != *mint.key {
                return Err(MarketError::WrongAccount.into());
            }
            create_pda(lender, offer, sys, program_id, OFFER_LEN, &[OFFER_SEED, lender.key.as_ref(), &offer_id.to_le_bytes(), &[bump]])?;
            transfer(tp, from, mint, escrow, lender, amount, decimals, None)?;
            store(offer, &Offer { lender: *lender.key, mint: *mint.key, available: amount, rate_bps, term_seconds, cure_seconds,
                                  max_ltv_bps, open: true, bump })
        }
        MarketIx::WithdrawOffer { amount, decimals } => {
            let (lender, offer_ai, escrow, to, mint, tp, auth) = (next_account_info(it)?, next_account_info(it)?, next_account_info(it)?,
                next_account_info(it)?, next_account_info(it)?, next_account_info(it)?, next_account_info(it)?);
            let mut o: Offer = load(offer_ai, program_id)?;
            let (auth_key, auth_bump) = authority_address(program_id);
            if !lender.is_signer || lender.key != &o.lender || auth.key != &auth_key || mint.key != &o.mint {
                return Err(MarketError::NotAllowed.into());
            }
            if amount > o.available {
                return Err(MarketError::TooMuch.into());
            }
            o.available -= amount;
            store(offer_ai, &o)?;
            transfer(tp, escrow, mint, to, auth, amount, decimals, Some(&[AUTHORITY_SEED, &[auth_bump]]))
        }
        MarketIx::Borrow { terms: t, decimals } => {
            let borrower = next_account_info(it)?;
            let cfg_ai = next_account_info(it)?;
            let offer_ai = next_account_info(it)?;
            let vault_ai = next_account_info(it)?;
            let loan_ai = next_account_info(it)?;
            let nonce_ai = next_account_info(it)?;
            let escrow = next_account_info(it)?;
            let mint = next_account_info(it)?;
            let receiver = next_account_info(it)?;
            let tp = next_account_info(it)?;
            let vault_program = next_account_info(it)?;
            let vault_config = next_account_info(it)?;
            let auth = next_account_info(it)?;
            let sysvar = next_account_info(it)?;
            let sys = next_account_info(it)?;

            if cfg_ai.key != &market_address(program_id).0 {
                return Err(MarketError::WrongAccount.into());
            }
            let cfg: MarketConfig = load(cfg_ai, program_id)?;
            if t.program != *program_id {
                return Err(MarketError::BadSignature.into());   // terms for another program
            }
            check_signed(sysvar, &cfg.risk_signer, &terms_digest(program_id, &t))?;
            if !borrower.is_signer || borrower.key != &t.borrower || vault_ai.key != &t.vault || offer_ai.key != &t.offer
                || vault_program.key != &cfg.vault_program
            {
                return Err(MarketError::NotAllowed.into());
            }
            if now > t.deadline {
                return Err(MarketError::Expired.into());
            }
            let v: Vault = load(vault_ai, vault_program.key)?;
            if v.owner != t.borrower || lombard_vault::vault_address(vault_program.key, &t.borrower).0 != *vault_ai.key {
                return Err(MarketError::NotAllowed.into());
            }
            let mut o: Offer = load(offer_ai, program_id)?;
            if !o.open || mint.key != &o.mint {
                return Err(MarketError::Closed.into());
            }
            if t.amount > o.available {
                return Err(MarketError::TooMuch.into());
            }
            if o.max_ltv_bps != 0 && t.max_ltv_bps > o.max_ltv_bps {
                return Err(MarketError::NotAllowed.into());       // Lombard's cap is above this lender's own
            }
            // the vault must hold at least what Lombard priced
            if t.collateral.is_empty() || t.collateral.len() > MAX_COLLATERAL {
                return Err(MarketError::TooManyAssets.into());
            }
            for c in &t.collateral {
                let acct = next_account_info(it)?;
                let ta = token(acct, tp.key).or_else(|_| token(acct, &spl_token_2022::ID))?;
                if ta.owner != *vault_ai.key || ta.mint != c.mint || ta.amount < c.amount {
                    return Err(MarketError::NotHeld.into());
                }
            }
            let (nkey, nbump) = nonce_address(program_id, t.nonce);
            let (lkey, lbump) = loan_address(program_id, vault_ai.key);
            let (akey, abump) = authority_address(program_id);
            if nonce_ai.key != &nkey || loan_ai.key != &lkey || auth.key != &akey {
                return Err(MarketError::WrongAccount.into());
            }
            create_pda(borrower, nonce_ai, sys, program_id, 0, &[NONCE_SEED, &t.nonce.to_le_bytes(), &[nbump]])?;   // used once
            create_pda(borrower, loan_ai, sys, program_id, LOAN_LEN, &[LOAN_SEED, vault_ai.key.as_ref(), &[lbump]])?; // one per vault
            o.available -= t.amount;
            store(offer_ai, &o)?;
            store(loan_ai, &Loan { vault: *vault_ai.key, borrower: t.borrower, offer: *offer_ai.key, debt: t.amount, accrued_at: now,
                                   maturity: now + o.term_seconds as i64, rate_bps: o.rate_bps, levels: t.levels.clone(),
                                   call_deadline: 0, collateral: t.collateral.iter().map(|c| c.mint).collect(),
                                   open: true, bump: lbump })?;
            pledge(vault_program, auth, vault_config, vault_ai, true, abump)?;
            transfer(tp, escrow, mint, receiver, auth, t.amount, decimals, Some(&[AUTHORITY_SEED, &[abump]]))
        }
        MarketIx::Repay { amount, decimals } => {
            let payer = next_account_info(it)?;
            let loan_ai = next_account_info(it)?;
            let offer_ai = next_account_info(it)?;
            let lender_ta = next_account_info(it)?;
            let from = next_account_info(it)?;
            let mint = next_account_info(it)?;
            let tp = next_account_info(it)?;
            let vault_ai = next_account_info(it)?;
            let vault_program = next_account_info(it)?;
            let vault_config = next_account_info(it)?;
            let auth = next_account_info(it)?;
            let borrower = next_account_info(it)?;
            let mut l: Loan = load(loan_ai, program_id)?;
            let o: Offer = load(offer_ai, program_id)?;
            let (akey, abump) = authority_address(program_id);
            if !payer.is_signer || !l.open || offer_ai.key != &l.offer || vault_ai.key != &l.vault || mint.key != &o.mint
                || auth.key != &akey || borrower.key != &l.borrower
            {
                return Err(MarketError::NotAllowed.into());
            }
            if token(lender_ta, tp.key)?.owner != o.lender {
                return Err(MarketError::WrongAccount.into());           // repayments go to the lender only
            }
            let owed = debt_now(&l, now);
            let pay = amount.min(owed);
            transfer(tp, from, mint, lender_ta, payer, pay, decimals, None)?;
            l.debt = owed - pay;
            l.accrued_at = now;
            if l.debt > 0 {
                return store(loan_ai, &l);
            }
            pledge(vault_program, auth, vault_config, vault_ai, false, abump)?;
            close(loan_ai, borrower)       // paid in full: rent back to the borrower; the vault can borrow again
        }
        MarketIx::ListAsset { max_slippage_bps } => {
            let (admin, cfg_ai, px_ai, mint, sys) = (next_account_info(it)?, next_account_info(it)?, next_account_info(it)?,
                                                     next_account_info(it)?, next_account_info(it)?);
            let cfg: MarketConfig = load(cfg_ai, program_id)?;
            let (key, bump) = price_address(program_id, mint.key);
            if !admin.is_signer || admin.key != &cfg.admin || cfg_ai.key != &market_address(program_id).0 || px_ai.key != &key
                || max_slippage_bps as u128 >= BPS
            {
                return Err(MarketError::NotAllowed.into());
            }
            if px_ai.data_is_empty() {
                create_pda(admin, px_ai, sys, program_id, PRICE_LEN, &[PRICE_SEED, mint.key.as_ref(), &[bump]])?;
                store(px_ai, &Price { mint: *mint.key, price_e18: 0, updated_at: 0, max_slippage_bps, bump })
            } else {
                let mut px: Price = load(px_ai, program_id)?;
                px.max_slippage_bps = max_slippage_bps;
                store(px_ai, &px)
            }
        }
        MarketIx::SetPrice { price_e18 } => {
            let (keeper, cfg_ai, px_ai) = (next_account_info(it)?, next_account_info(it)?, next_account_info(it)?);
            let cfg: MarketConfig = load(cfg_ai, program_id)?;
            if !keeper.is_signer || keeper.key != &cfg.keeper || cfg_ai.key != &market_address(program_id).0 || price_e18 == 0 {
                return Err(MarketError::NotAllowed.into());
            }
            let mut px: Price = load(px_ai, program_id)?;
            px.price_e18 = price_e18;
            px.updated_at = now;
            store(px_ai, &px)
        }
        MarketIx::SetRoles { keeper, risk_signer } => {
            let (admin, cfg_ai) = (next_account_info(it)?, next_account_info(it)?);
            let mut cfg: MarketConfig = load(cfg_ai, program_id)?;
            if !admin.is_signer || admin.key != &cfg.admin || cfg_ai.key != &market_address(program_id).0 {
                return Err(MarketError::NotAllowed.into());
            }
            cfg.keeper = keeper;
            cfg.risk_signer = risk_signer;
            store(cfg_ai, &cfg)
        }
        MarketIx::MarginCall => {
            let (keeper, cfg_ai, loan_ai, offer_ai) = (next_account_info(it)?, next_account_info(it)?, next_account_info(it)?,
                                                       next_account_info(it)?);
            let cfg: MarketConfig = load(cfg_ai, program_id)?;
            let mut l: Loan = load(loan_ai, program_id)?;
            let o: Offer = load(offer_ai, program_id)?;
            if !keeper.is_signer || keeper.key != &cfg.keeper || cfg_ai.key != &market_address(program_id).0 || !l.open
                || offer_ai.key != &l.offer
            {
                return Err(MarketError::NotAllowed.into());
            }
            let (value, _) = valuation(program_id, &l, it, now)?;
            let ltv = ltv_bps(debt_now(&l, now), value);
            if ltv > l.levels.call_bps as u128 && l.call_deadline == 0 {
                l.call_deadline = now + o.cure_seconds as i64;           // the borrower has the cure window
            } else if ltv <= l.levels.call_bps as u128 && l.call_deadline != 0 {
                l.call_deadline = 0;                                    // cured
            } else {
                return Err(MarketError::NotLiquidatable.into());       // nothing to change
            }
            store(loan_ai, &l)
        }
        MarketIx::Liquidate { amount_in, amount_out, decimals_in, decimals_out } => {
            let keeper = next_account_info(it)?;
            let maker = next_account_info(it)?;
            let cfg_ai = next_account_info(it)?;
            let loan_ai = next_account_info(it)?;
            let offer_ai = next_account_info(it)?;
            let lender_ta = next_account_info(it)?;
            let maker_loan_ta = next_account_info(it)?;
            let loan_mint = next_account_info(it)?;
            let loan_tp = next_account_info(it)?;
            let vault_ai = next_account_info(it)?;
            let vault_program = next_account_info(it)?;
            let vault_config = next_account_info(it)?;
            let auth = next_account_info(it)?;
            let vault_src = next_account_info(it)?;
            let sold_mint = next_account_info(it)?;
            let maker_coll_ta = next_account_info(it)?;
            let coll_tp = next_account_info(it)?;
            let borrower = next_account_info(it)?;
            let cfg: MarketConfig = load(cfg_ai, program_id)?;
            let mut l: Loan = load(loan_ai, program_id)?;
            let o: Offer = load(offer_ai, program_id)?;
            let (akey, abump) = authority_address(program_id);
            if !keeper.is_signer || keeper.key != &cfg.keeper || !maker.is_signer || cfg_ai.key != &market_address(program_id).0
                || !l.open || offer_ai.key != &l.offer || vault_ai.key != &l.vault || vault_program.key != &cfg.vault_program
                || auth.key != &akey || loan_mint.key != &o.mint || borrower.key != &l.borrower
            {
                return Err(MarketError::NotAllowed.into());
            }
            if token(lender_ta, loan_tp.key)?.owner != o.lender {
                return Err(MarketError::WrongAccount.into());           // proceeds go to the lender only
            }
            let k = l.collateral.iter().position(|m| m == sold_mint.key).ok_or(MarketError::WrongAccount)?;
            let (value, each) = valuation(program_id, &l, it, now)?;
            let owed = debt_now(&l, now);
            let ltv = ltv_bps(owed, value);
            let matured = now > l.maturity;
            let called_out = l.call_deadline != 0 && now >= l.call_deadline && ltv > l.levels.call_bps as u128;
            if !(ltv > l.levels.liquidation_bps as u128 || called_out || matured) {
                return Err(MarketError::NotLiquidatable.into());
            }
            // the price floor: Lombard's price less this token's allowed slippage
            let (price, slip) = each[k];
            let fair = amount_in as u128 * price / E18;
            if (amount_out as u128) * BPS < fair * (BPS - slip as u128) {
                return Err(MarketError::BelowFloor.into());
            }
            // the ceiling: back to the target LTV (all of the debt after maturity)
            let target = l.levels.target_bps as u128;
            let keep = value * target / BPS;
            let max_raise = if matured { owed as u128 } else if owed as u128 <= keep { 0 } else {
                (owed as u128 - keep) * BPS / (BPS - target)
            };
            if amount_out as u128 > max_raise * 1001 / 1000 + 1 || amount_out > owed {
                return Err(MarketError::TooMuch.into());
            }
            transfer(loan_tp, maker_loan_ta, loan_mint, lender_ta, maker, amount_out, decimals_out, None)?;
            release(vault_program, auth, vault_config, vault_ai, vault_src, sold_mint, maker_coll_ta, coll_tp, amount_in, decimals_in,
                    abump)?;
            l.debt = owed - amount_out;
            l.accrued_at = now;
            l.call_deadline = 0;
            if l.debt > 0 {
                return store(loan_ai, &l);
            }
            pledge(vault_program, auth, vault_config, vault_ai, false, abump)?;
            close(loan_ai, borrower)
        }
        MarketIx::WithdrawCollateral { w, decimals } => {
            let owner = next_account_info(it)?;
            let cfg_ai = next_account_info(it)?;
            let loan_ai = next_account_info(it)?;
            let vault_ai = next_account_info(it)?;
            let vault_program = next_account_info(it)?;
            let vault_config = next_account_info(it)?;
            let auth = next_account_info(it)?;
            let nonce_ai = next_account_info(it)?;
            let sys = next_account_info(it)?;
            let sysvar = next_account_info(it)?;
            let source = next_account_info(it)?;
            let mint = next_account_info(it)?;
            let dest = next_account_info(it)?;
            let tp = next_account_info(it)?;
            if cfg_ai.key != &market_address(program_id).0 || w.program != *program_id || loan_ai.key != &w.loan || mint.key != &w.mint {
                return Err(MarketError::WrongAccount.into());
            }
            let cfg: MarketConfig = load(cfg_ai, program_id)?;
            check_signed(sysvar, &cfg.risk_signer, &withdrawal_digest(&w))?;
            if now > w.deadline {
                return Err(MarketError::Expired.into());
            }
            let l: Loan = load(loan_ai, program_id)?;
            let v: Vault = load(vault_ai, &cfg.vault_program)?;
            let (akey, abump) = authority_address(program_id);
            if !owner.is_signer || owner.key != &l.borrower || v.owner != l.borrower || vault_ai.key != &l.vault || !l.open
                || vault_program.key != &cfg.vault_program || auth.key != &akey
            {
                return Err(MarketError::NotAllowed.into());
            }
            let to = token(dest, tp.key)?.owner;
            if to != v.owner && !v.addresses.contains(&to) {
                return Err(MarketError::NotAllowed.into());             // only to the owner or a saved address
            }
            let (nkey, nbump) = nonce_address(program_id, w.nonce);
            if nonce_ai.key != &nkey {
                return Err(MarketError::WrongAccount.into());
            }
            create_pda(owner, nonce_ai, sys, program_id, 0, &[NONCE_SEED, &w.nonce.to_le_bytes(), &[nbump]])?;   // used once
            release(vault_program, auth, vault_config, vault_ai, source, mint, dest, tp, w.amount, decimals, abump)?;
            // what is left must still be within Lombard's limit and under the call level
            let (value, _) = valuation(program_id, &l, it, now)?;
            let ltv = ltv_bps(debt_now(&l, now), value);
            if ltv > w.max_ltv_bps as u128 || ltv >= l.levels.call_bps as u128 {
                return Err(MarketError::TooMuch.into());
            }
            Ok(())
        }
    }
}
