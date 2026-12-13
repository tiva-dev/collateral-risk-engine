//! Lombard Markets borrower vault on Solana (11 Dec 2026), the Solana half of a borrower's vault:
//! one vault per owner at a program-derived address, known before it exists. Tokens arrive by
//! plain transfer to the vault's token accounts (from any exchange or wallet), standard SPL or
//! Token-2022 (xStocks).
//!
//! - Only the owner withdraws, and only to the owner or a saved address, and never while the
//!   vault is pledged to an open loan.
//! - The market's only powers: pledge or unpledge the vault, and release tokens from it (a sale or
//!   a withdrawal Lombard approved). Nothing lets the market's keys send tokens anywhere else
//!   by any other route.
//!
//! Test networks only until the security audit. Not yet supported: Token-2022 transfer hooks.

// system_instruction / system_program moved to separate interface crates in Solana 2.x; the old
// paths still work and keep the dependency list short.
#![allow(deprecated)]

use borsh::{BorshDeserialize, BorshSerialize};
use solana_program::{
    account_info::{next_account_info, AccountInfo},
    entrypoint::ProgramResult,
    msg,
    program::invoke_signed,
    program_error::ProgramError,
    pubkey::Pubkey,
    rent::Rent,
    system_instruction, system_program,
    sysvar::Sysvar,
};
use spl_token_2022::{extension::StateWithExtensions, state::Account as TokenAccount};

pub const MAX_ADDRESSES: usize = 8;
pub const CONFIG_SEED: &[u8] = b"config";
pub const VAULT_SEED: &[u8] = b"vault";
pub const CONFIG_LEN: usize = 32 + 32 + 1;
pub const VAULT_LEN: usize = 32 + 1 + 1 + 4 + 32 * MAX_ADDRESSES;

#[cfg(not(feature = "no-entrypoint"))]
solana_program::entrypoint!(process_instruction);

#[derive(BorshSerialize, BorshDeserialize, Debug, Clone, PartialEq)]
pub enum Instruction {
    /// [payer (signer, writable: the program's upgrade authority), config (writable), system program, program data]
    InitConfig { admin: Pubkey, market: Pubkey },
    /// [payer (signer, writable), owner, vault (writable), system program]
    CreateVault,
    /// [owner (signer), vault (writable)]
    AddWithdrawalAddress { address: Pubkey },
    /// [owner (signer), vault, source (writable), mint, destination (writable), token program]
    Withdraw { amount: u64, decimals: u8 },
    /// [market (signer), config, vault (writable)]
    SetPledged { pledged: bool },
    /// [market (signer), config, vault, source (writable), mint, destination (writable), token program]
    Release { amount: u64, decimals: u8 },
}

#[derive(BorshSerialize, BorshDeserialize, Debug, Clone, PartialEq)]
pub struct Config {
    pub admin: Pubkey,
    pub market: Pubkey,
    pub bump: u8,
}

#[derive(BorshSerialize, BorshDeserialize, Debug, Clone, PartialEq)]
pub struct Vault {
    pub owner: Pubkey,
    pub bump: u8,
    pub pledged: bool,
    pub addresses: Vec<Pubkey>,
}

#[repr(u32)]
pub enum VaultError {
    NotAllowed = 1,
    Pledged = 2,
    NotSavedAddress = 3,
    TooManyAddresses = 4,
    WrongAccount = 5,
}

impl From<VaultError> for ProgramError {
    fn from(e: VaultError) -> Self {
        ProgramError::Custom(e as u32)
    }
}

/// One-time setup must come from the program's upgrade authority. A program loaded natively by
/// the test harness has no program-data account; a deployed upgradeable program always has one.
pub fn check_upgrade_authority(program_id: &Pubkey, program_data: &AccountInfo, payer: &Pubkey) -> ProgramResult {
    let loader = solana_program::bpf_loader_upgradeable::id();
    let (pd, _) = Pubkey::find_program_address(&[program_id.as_ref()], &loader);
    if program_data.key != &pd {
        return Err(VaultError::WrongAccount.into());
    }
    if program_data.data_is_empty() && program_data.owner == &system_program::ID {
        return Ok(());
    }
    let d = program_data.try_borrow_data()?;
    if program_data.owner != &loader || d.len() < 45 || d[0..4] != 3u32.to_le_bytes() || d[12] != 1 || &d[13..45] != payer.as_ref() {
        return Err(VaultError::NotAllowed.into());
    }
    Ok(())
}

pub fn config_address(program_id: &Pubkey) -> (Pubkey, u8) {
    Pubkey::find_program_address(&[CONFIG_SEED], program_id)
}

/// The owner's vault address: the same before and after the vault is created.
pub fn vault_address(program_id: &Pubkey, owner: &Pubkey) -> (Pubkey, u8) {
    Pubkey::find_program_address(&[VAULT_SEED, owner.as_ref()], program_id)
}

fn load<T: BorshDeserialize>(a: &AccountInfo, program_id: &Pubkey) -> Result<T, ProgramError> {
    if a.owner != program_id {
        return Err(VaultError::WrongAccount.into());
    }
    let data = a.try_borrow_data()?;
    T::deserialize(&mut &data[..]).map_err(|_| ProgramError::InvalidAccountData)
}

fn store<T: BorshSerialize>(a: &AccountInfo, v: &T) -> ProgramResult {
    let mut data = a.try_borrow_mut_data()?;
    v.serialize(&mut &mut data[..]).map_err(|_| ProgramError::AccountDataTooSmall)
}

fn create_pda<'a>(payer: &AccountInfo<'a>, pda: &AccountInfo<'a>, sys: &AccountInfo<'a>, program_id: &Pubkey,
                  len: usize, seeds: &[&[u8]]) -> ProgramResult {
    if !pda.data_is_empty() || pda.lamports() > 0 {
        return Err(ProgramError::AccountAlreadyInitialized);
    }
    let rent = Rent::get()?.minimum_balance(len);
    invoke_signed(&system_instruction::create_account(payer.key, pda.key, rent, len as u64, program_id),
                  &[payer.clone(), pda.clone(), sys.clone()], &[seeds])
}

pub fn process_instruction(program_id: &Pubkey, accounts: &[AccountInfo], data: &[u8]) -> ProgramResult {
    let ix = Instruction::try_from_slice(data).map_err(|_| ProgramError::InvalidInstructionData)?;
    let it = &mut accounts.iter();
    match ix {
        Instruction::InitConfig { admin, market } => {
            let payer = next_account_info(it)?;
            let config = next_account_info(it)?;
            let sys = next_account_info(it)?;
            let pdata = next_account_info(it)?;
            let (key, bump) = config_address(program_id);
            if !payer.is_signer || config.key != &key || sys.key != &system_program::ID {
                return Err(VaultError::NotAllowed.into());
            }
            check_upgrade_authority(program_id, pdata, payer.key)?;
            create_pda(payer, config, sys, program_id, CONFIG_LEN, &[CONFIG_SEED, &[bump]])?;
            store(config, &Config { admin, market, bump })
        }
        Instruction::CreateVault => {
            let payer = next_account_info(it)?;
            let owner = next_account_info(it)?;
            let vault = next_account_info(it)?;
            let sys = next_account_info(it)?;
            let (key, bump) = vault_address(program_id, owner.key);
            if !payer.is_signer || vault.key != &key || sys.key != &system_program::ID {
                return Err(VaultError::NotAllowed.into());
            }
            create_pda(payer, vault, sys, program_id, VAULT_LEN, &[VAULT_SEED, owner.key.as_ref(), &[bump]])?;
            store(vault, &Vault { owner: *owner.key, bump, pledged: false, addresses: vec![] })
        }
        Instruction::AddWithdrawalAddress { address } => {
            let owner = next_account_info(it)?;
            let vault_ai = next_account_info(it)?;
            let mut v: Vault = load(vault_ai, program_id)?;
            if !owner.is_signer || owner.key != &v.owner {
                return Err(VaultError::NotAllowed.into());
            }
            if !v.addresses.contains(&address) {
                if v.addresses.len() >= MAX_ADDRESSES {
                    return Err(VaultError::TooManyAddresses.into());
                }
                v.addresses.push(address);
            }
            store(vault_ai, &v)
        }
        Instruction::Withdraw { amount, decimals } => {
            let owner = next_account_info(it)?;
            let vault_ai = next_account_info(it)?;
            let v: Vault = load(vault_ai, program_id)?;
            if !owner.is_signer || owner.key != &v.owner {
                return Err(VaultError::NotAllowed.into());
            }
            if v.pledged {
                return Err(VaultError::Pledged.into());
            }
            let (source, mint, dest, token_program) =
                (next_account_info(it)?, next_account_info(it)?, next_account_info(it)?, next_account_info(it)?);
            let to = token_owner(dest, token_program)?;
            if to != v.owner && !v.addresses.contains(&to) {
                return Err(VaultError::NotSavedAddress.into());
            }
            send(&v, vault_ai, source, mint, dest, token_program, amount, decimals)
        }
        Instruction::SetPledged { pledged } => {
            let market = next_account_info(it)?;
            let config_ai = next_account_info(it)?;
            let vault_ai = next_account_info(it)?;
            check_market(program_id, market, config_ai)?;
            let mut v: Vault = load(vault_ai, program_id)?;
            v.pledged = pledged;
            store(vault_ai, &v)
        }
        Instruction::Release { amount, decimals } => {
            let market = next_account_info(it)?;
            let config_ai = next_account_info(it)?;
            let vault_ai = next_account_info(it)?;
            check_market(program_id, market, config_ai)?;
            let v: Vault = load(vault_ai, program_id)?;
            let (source, mint, dest, token_program) =
                (next_account_info(it)?, next_account_info(it)?, next_account_info(it)?, next_account_info(it)?);
            send(&v, vault_ai, source, mint, dest, token_program, amount, decimals)
        }
    }
}

fn check_market(program_id: &Pubkey, market: &AccountInfo, config_ai: &AccountInfo) -> ProgramResult {
    if config_ai.key != &config_address(program_id).0 {
        return Err(VaultError::WrongAccount.into());
    }
    let c: Config = load(config_ai, program_id)?;
    if !market.is_signer || market.key != &c.market {
        return Err(VaultError::NotAllowed.into());
    }
    Ok(())
}

fn token_owner(account: &AccountInfo, token_program: &AccountInfo) -> Result<Pubkey, ProgramError> {
    if account.owner != token_program.key {
        return Err(VaultError::WrongAccount.into());
    }
    let data = account.try_borrow_data()?;
    Ok(StateWithExtensions::<TokenAccount>::unpack(&data)?.base.owner)
}

#[allow(clippy::too_many_arguments)]
fn send<'a>(v: &Vault, vault_ai: &AccountInfo<'a>, source: &AccountInfo<'a>, mint: &AccountInfo<'a>,
            dest: &AccountInfo<'a>, token_program: &AccountInfo<'a>, amount: u64, decimals: u8) -> ProgramResult {
    spl_token_2022::check_spl_token_program_account(token_program.key)?;   // SPL Token or Token-2022
    if token_owner(source, token_program)? != *vault_ai.key {
        return Err(VaultError::WrongAccount.into());
    }
    let ix = spl_token_2022::instruction::transfer_checked(token_program.key, source.key, mint.key, dest.key, vault_ai.key,
                                                           &[], amount, decimals)?;
    msg!("lombard-vault: {} sent", amount);
    invoke_signed(&ix, &[source.clone(), mint.clone(), dest.clone(), vault_ai.clone(), token_program.clone()],
                  &[&[VAULT_SEED, v.owner.as_ref(), &[v.bump]]])
}
