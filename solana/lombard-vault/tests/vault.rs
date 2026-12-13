#![allow(deprecated, clippy::too_many_arguments)]

use lombard_vault::{config_address, process_instruction, vault_address, Instruction as VaultIx};
use solana_program_test::{processor, tokio, BanksClient, ProgramTest};
use solana_sdk::{
    hash::Hash,
    instruction::{AccountMeta, Instruction, InstructionError},
    program_pack::Pack,
    pubkey::Pubkey,
    signature::{Keypair, Signer},
    system_instruction, system_program,
    transaction::{Transaction, TransactionError},
};

struct Env {
    banks: BanksClient,
    payer: Keypair,
    hash: Hash,
    program: Pubkey,
    market: Keypair,
}

fn vix(program: Pubkey, accounts: Vec<AccountMeta>, data: VaultIx) -> Instruction {
    Instruction { program_id: program, accounts, data: borsh::to_vec(&data).unwrap() }
}

impl Env {
    async fn new() -> Env {
        let program = Pubkey::new_unique();
        let mut pt = ProgramTest::new("lombard_vault", program, processor!(process_instruction));
        pt.prefer_bpf(false);
        let (banks, payer, hash) = pt.start().await;
        let mut env = Env { banks, payer, hash, program, market: Keypair::new() };
        let (config, _) = config_address(&program);
        let pdata = Pubkey::find_program_address(&[program.as_ref()], &solana_sdk::bpf_loader_upgradeable::id()).0;
        let ix = vix(program, vec![AccountMeta::new(env.payer.pubkey(), true), AccountMeta::new(config, false),
                                   AccountMeta::new_readonly(system_program::ID, false), AccountMeta::new_readonly(pdata, false)],
                     VaultIx::InitConfig { admin: env.payer.pubkey(), market: env.market.pubkey() });
        env.send(&[ix], &[]).await.unwrap();
        env
    }

    async fn send(&mut self, ixs: &[Instruction], extra: &[&Keypair]) -> Result<(), TransactionError> {
        self.hash = self.banks.get_latest_blockhash().await.unwrap();
        let mut signers: Vec<&Keypair> = vec![&self.payer];
        signers.extend_from_slice(extra);
        let tx = Transaction::new_signed_with_payer(ixs, Some(&self.payer.pubkey()), &signers, self.hash);
        self.banks.process_transaction(tx).await.map_err(|e| e.unwrap())
    }

    async fn mint(&mut self, token_program: Pubkey) -> Pubkey {
        let mint = Keypair::new();
        let rent = self.banks.get_rent().await.unwrap().minimum_balance(spl_token::state::Mint::LEN);
        let ixs = [system_instruction::create_account(&self.payer.pubkey(), &mint.pubkey(), rent,
                                                      spl_token::state::Mint::LEN as u64, &token_program),
                   spl_token_2022::instruction::initialize_mint2(&token_program, &mint.pubkey(), &self.payer.pubkey(), None, 6)
                       .unwrap()];
        self.send(&ixs, &[&mint]).await.unwrap();
        mint.pubkey()
    }

    async fn ata(&mut self, owner: &Pubkey, mint: &Pubkey, token_program: &Pubkey) -> Pubkey {
        let ix = spl_associated_token_account::instruction::create_associated_token_account(
            &self.payer.pubkey(), owner, mint, token_program);
        self.send(&[ix], &[]).await.unwrap();
        spl_associated_token_account::get_associated_token_address_with_program_id(owner, mint, token_program)
    }

    async fn mint_to(&mut self, mint: &Pubkey, to: &Pubkey, amount: u64, token_program: &Pubkey) {
        let ix = spl_token_2022::instruction::mint_to(token_program, mint, to, &self.payer.pubkey(), &[], amount).unwrap();
        self.send(&[ix], &[]).await.unwrap();
    }

    async fn balance(&mut self, account: &Pubkey) -> u64 {
        let a = self.banks.get_account(*account).await.unwrap().unwrap();
        spl_token_2022::extension::StateWithExtensions::<spl_token_2022::state::Account>::unpack(&a.data).unwrap().base.amount
    }

    async fn create_vault(&mut self, owner: &Pubkey) -> Pubkey {
        let (vault, _) = vault_address(&self.program, owner);
        let ix = vix(self.program, vec![AccountMeta::new(self.payer.pubkey(), true), AccountMeta::new_readonly(*owner, false),
                                        AccountMeta::new(vault, false), AccountMeta::new_readonly(system_program::ID, false)],
                     VaultIx::CreateVault);
        self.send(&[ix], &[]).await.unwrap();
        vault
    }

    fn withdraw(&self, owner: &Pubkey, vault: Pubkey, src: Pubkey, mint: Pubkey, dst: Pubkey, tp: Pubkey, amount: u64) -> Instruction {
        vix(self.program, vec![AccountMeta::new_readonly(*owner, true), AccountMeta::new_readonly(vault, false),
                               AccountMeta::new(src, false), AccountMeta::new_readonly(mint, false), AccountMeta::new(dst, false),
                               AccountMeta::new_readonly(tp, false)],
            VaultIx::Withdraw { amount, decimals: 6 })
    }

    fn release(&self, signer: &Pubkey, vault: Pubkey, src: Pubkey, mint: Pubkey, dst: Pubkey, tp: Pubkey, amount: u64) -> Instruction {
        vix(self.program, vec![AccountMeta::new_readonly(*signer, true), AccountMeta::new_readonly(config_address(&self.program).0, false),
                               AccountMeta::new_readonly(vault, false), AccountMeta::new(src, false), AccountMeta::new_readonly(mint, false),
                               AccountMeta::new(dst, false), AccountMeta::new_readonly(tp, false)],
            VaultIx::Release { amount, decimals: 6 })
    }

    fn pledge(&self, signer: &Pubkey, vault: Pubkey, pledged: bool) -> Instruction {
        vix(self.program, vec![AccountMeta::new_readonly(*signer, true), AccountMeta::new_readonly(config_address(&self.program).0, false),
                               AccountMeta::new(vault, false)],
            VaultIx::SetPledged { pledged })
    }
}

fn custom(r: Result<(), TransactionError>) -> u32 {
    match r {
        Err(TransactionError::InstructionError(_, InstructionError::Custom(c))) => c,
        other => panic!("expected a custom error, got {other:?}"),
    }
}

async fn flow(token_program: Pubkey) {
    let mut env = Env::new().await;
    let owner = Keypair::new();
    let stranger = Keypair::new();
    let mint = env.mint(token_program).await;
    let (vault, _) = vault_address(&env.program, &owner.pubkey());
    // tokens arrive before the vault exists, as from an exchange withdrawal
    let vault_ata = env.ata(&vault, &mint, &token_program).await;
    env.mint_to(&mint, &vault_ata, 1_000_000, &token_program).await;
    assert_eq!(env.create_vault(&owner.pubkey()).await, vault);
    let owner_ata = env.ata(&owner.pubkey(), &mint, &token_program).await;
    let stranger_ata = env.ata(&stranger.pubkey(), &mint, &token_program).await;

    // the owner withdraws to themself
    let ix = env.withdraw(&owner.pubkey(), vault, vault_ata, mint, owner_ata, token_program, 100_000);
    env.send(&[ix], &[&owner]).await.unwrap();
    assert_eq!(env.balance(&owner_ata).await, 100_000);
    // not to an address they have not saved
    let ix = env.withdraw(&owner.pubkey(), vault, vault_ata, mint, stranger_ata, token_program, 1);
    assert_eq!(custom(env.send(&[ix], &[&owner]).await), 3);
    // nobody but the owner withdraws
    let ix = env.withdraw(&stranger.pubkey(), vault, vault_ata, mint, stranger_ata, token_program, 1);
    assert_eq!(custom(env.send(&[ix], &[&stranger]).await), 1);
    // a saved address works
    let ix = vix(env.program, vec![AccountMeta::new_readonly(owner.pubkey(), true), AccountMeta::new(vault, false)],
                 VaultIx::AddWithdrawalAddress { address: stranger.pubkey() });
    env.send(&[ix], &[&owner]).await.unwrap();
    let ix = env.withdraw(&owner.pubkey(), vault, vault_ata, mint, stranger_ata, token_program, 50_000);
    env.send(&[ix], &[&owner]).await.unwrap();
    assert_eq!(env.balance(&stranger_ata).await, 50_000);

    // pledged to a loan: the owner cannot withdraw; only the market pledges
    let ix = env.pledge(&stranger.pubkey(), vault, true);
    assert_eq!(custom(env.send(&[ix], &[&stranger]).await), 1);
    let market = env.market.insecure_clone();
    let ix = env.pledge(&market.pubkey(), vault, true);
    env.send(&[ix], &[&market]).await.unwrap();
    let ix = env.withdraw(&owner.pubkey(), vault, vault_ata, mint, owner_ata, token_program, 1);
    assert_eq!(custom(env.send(&[ix], &[&owner]).await), 2);

    // the market releases (a sale); nobody else can
    let ix = env.release(&stranger.pubkey(), vault, vault_ata, mint, stranger_ata, token_program, 1);
    assert_eq!(custom(env.send(&[ix], &[&stranger]).await), 1);
    let ix = env.release(&market.pubkey(), vault, vault_ata, mint, stranger_ata, token_program, 200_000);
    env.send(&[ix], &[&market]).await.unwrap();
    assert_eq!(env.balance(&vault_ata).await, 1_000_000 - 100_000 - 50_000 - 200_000);

    // repaid: unpledged, the owner withdraws again
    let ix = env.pledge(&market.pubkey(), vault, false);
    env.send(&[ix], &[&market]).await.unwrap();
    let ix = env.withdraw(&owner.pubkey(), vault, vault_ata, mint, owner_ata, token_program, 650_000);
    env.send(&[ix], &[&owner]).await.unwrap();
    assert_eq!(env.balance(&vault_ata).await, 0);
}

#[tokio::test]
async fn spl_token_vault() {
    flow(spl_token::id()).await;
}

#[tokio::test]
async fn token_2022_vault() {
    flow(spl_token_2022::id()).await;
}

#[tokio::test]
async fn a_token_account_the_vault_does_not_own_cannot_be_drained() {
    let mut env = Env::new().await;
    let owner = Keypair::new();
    let victim = Keypair::new();
    let tp = spl_token::id();
    let mint = env.mint(tp).await;
    let vault = env.create_vault(&owner.pubkey()).await;
    let victim_ata = env.ata(&victim.pubkey(), &mint, &tp).await;
    env.mint_to(&mint, &victim_ata, 500, &tp).await;
    let owner_ata = env.ata(&owner.pubkey(), &mint, &tp).await;
    let ix = env.withdraw(&owner.pubkey(), vault, victim_ata, mint, owner_ata, tp, 500);
    assert_eq!(custom(env.send(&[ix], &[&owner]).await), 5);
}
