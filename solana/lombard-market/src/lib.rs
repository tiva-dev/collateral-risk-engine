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
//! Not yet on Solana: pushed prices, margin calls and sales (the EVM keeper and sale routes
//! come next). Test networks only until the security audit.

// The instructions-sysvar helpers and system paths are marked deprecated in Solana 2.x in favour
// of split crates; the old paths still work and keep the dependency list short.
#![allow(deprecated)]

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
};
use spl_token_2022::{extension::StateWithExtensions, state::Account as TokenAccount};

pub const BPS: u128 = 10_000;
pub const YEAR: u128 = 365 * 24 * 3600;
pub const MARKET_SEED: &[u8] = b"market";
pub const AUTHORITY_SEED: &[u8] = b"authority";
pub const OFFER_SEED: &[u8] = b"offer";
pub const LOAN_SEED: &[u8] = b"loan";
pub const NONCE_SEED: &[u8] = b"nonce";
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

/// What Lombard's risk signer signs: borsh(Terms). The terms name this program (``program``), so
/// they can't be used with any other. The Ed25519 check reads them straight from the Borrow
/// instruction's data (no second copy: a Solana transaction is at most 1,232 bytes).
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
    /// [payer (signer, w), market config (w), system program]
    Init { admin: Pubkey, risk_signer: Pubkey, keeper: Pubkey, vault_program: Pubkey },
    /// [lender (signer, w), offer (w), lender token account (w), escrow (w), mint, token program, system program]
    PostOffer { offer_id: u64, amount: u64, rate_bps: u16, term_seconds: u32, max_ltv_bps: u16, decimals: u8 },
    /// [lender (signer), offer (w), escrow (w), lender token account (w), mint, token program, authority]
    WithdrawOffer { amount: u64, decimals: u8 },
    /// [borrower (signer, w), market config, offer (w), vault (w), loan (w), nonce (w), escrow (w), mint,
    ///  receiver token account (w), token program, vault program, vault config, authority, instructions
    ///  sysvar, system program, then the vault's token account for each collateral entry]
    Borrow { terms: Terms, decimals: u8 },
    /// [payer (signer), loan (w), offer, lender token account (w), payer token account (w), mint, token
    ///  program, vault (w), vault program, vault config, authority, borrower (w: rent back on close)]
    Repay { amount: u64, decimals: u8 },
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
    pub max_ltv_bps: u16,
    pub open: bool,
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
    pub open: bool,
    pub bump: u8,
}

pub const CONFIG_LEN: usize = 32 * 4 + 1;
pub const OFFER_LEN: usize = 32 + 32 + 8 + 2 + 4 + 2 + 1 + 1;
pub const LOAN_LEN: usize = 32 * 3 + 8 + 8 + 8 + 2 + 6 + 1 + 1;

#[repr(u32)]
pub enum MarketError {
    NotAllowed = 1,
    BadSignature = 2,
    Expired = 3,
    TooMuch = 4,
    NotHeld = 5,
    WrongAccount = 6,
    Closed = 7,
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

/// The exact bytes Lombard's risk signer signs for these terms (they must name ``program_id``).
pub fn terms_message(program_id: &Pubkey, t: &Terms) -> Vec<u8> {
    debug_assert_eq!(&t.program, program_id);
    borsh::to_vec(t).expect("terms serialize")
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

/// The instruction just before this one must be the Ed25519 program verifying one signature by
/// ``signer`` over exactly ``message``. The signature and key are inline; the message may be inline
/// or read from another instruction of the same transaction (this one's data).
fn check_signed(sysvar: &AccountInfo, signer: &Pubkey, message: &[u8]) -> ProgramResult {
    if sysvar.key != &ix_sysvar::ID {
        return Err(MarketError::WrongAccount.into());
    }
    let current = ix_sysvar::load_current_index_checked(sysvar)?;
    if current == 0 {
        return Err(MarketError::BadSignature.into());
    }
    let ed = ix_sysvar::load_instruction_at_checked((current - 1) as usize, sysvar)?;
    let d = &ed.data;
    if ed.program_id != ED25519_PROGRAM || d.len() < 16 || d[0] != 1 {
        return Err(MarketError::BadSignature.into());
    }
    let u16_at = |i: usize| u16::from_le_bytes([d[i], d[i + 1]]) as usize;
    let (sig_ix, pk_off, pk_ix, msg_off, msg_len, msg_ix) = (u16_at(4), u16_at(6), u16_at(8), u16_at(10), u16_at(12), u16_at(14));
    if sig_ix != 0xFFFF || pk_ix != 0xFFFF || d.len() < pk_off + 32 || &d[pk_off..pk_off + 32] != signer.as_ref() {
        return Err(MarketError::BadSignature.into());      // signature and key inline, the key Lombard's
    }
    let source = if msg_ix == 0xFFFF { ed.data.clone() } else { ix_sysvar::load_instruction_at_checked(msg_ix, sysvar)?.data };
    if source.len() < msg_off + msg_len || &source[msg_off..msg_off + msg_len] != message {
        return Err(MarketError::BadSignature.into());
    }
    Ok(())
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
            let (payer, cfg, sys) = (next_account_info(it)?, next_account_info(it)?, next_account_info(it)?);
            let (key, bump) = market_address(program_id);
            if !payer.is_signer || cfg.key != &key || sys.key != &system_program::ID {
                return Err(MarketError::NotAllowed.into());
            }
            // Before mainnet: tie this to the program's upgrade authority (anyone may call it first today).
            create_pda(payer, cfg, sys, program_id, CONFIG_LEN, &[MARKET_SEED, &[bump]])?;
            store(cfg, &MarketConfig { admin, risk_signer, keeper, vault_program, bump })
        }
        MarketIx::PostOffer { offer_id, amount, rate_bps, term_seconds, max_ltv_bps, decimals } => {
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
            store(offer, &Offer { lender: *lender.key, mint: *mint.key, available: amount, rate_bps, term_seconds, max_ltv_bps,
                                  open: true, bump })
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
            check_signed(sysvar, &cfg.risk_signer, &terms_message(program_id, &t))?;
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
            // paid in full: close the loan (rent back to the borrower), so the vault can borrow again
            let lamports = loan_ai.lamports();
            **loan_ai.try_borrow_mut_lamports()? = 0;
            **borrower.try_borrow_mut_lamports()? += lamports;
            loan_ai.try_borrow_mut_data()?.fill(0);
            loan_ai.realloc(0, false)?;
            loan_ai.assign(&system_program::ID);
            Ok(())
        }
    }
}
