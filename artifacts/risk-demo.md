# Public RPC demo

Paper only. Endpoint `https://api.mainnet-beta.solana.com`. No keys.

Resolved probe: 100 USDC times 2 percent at the live SOL/USDC quote,
`27755805` lamports (`0.027755805` SOL). Each score report resolves that
size once. A later read can differ by a few hundred lamports when the
quote moves. None of them is 0, and none says the depth check is vacuous.

| Token | Mint | Liquidity | Deployer |
|---|---|---|---|
| Open SOL curve | `BuG9Lpmj85P4zrV18vFV4MEFRuWpEF1V3V7CpisRpump` | FAIL, 0.7x `27755805` lamports, real SOL reserves | BLIND. Scan truncated before 3 launches could be decided. |
| Open SOL curve | `MnKQMK7NuEft2rDd5fuL6AbSNHG62ZtXfiooxBKpump` | WARN, 10.6x `27762569` lamports, real SOL reserves | PASS, 1 confirmed launch (this mint). |
| TOGO | `HcJGYDM5bS19fDSMUHNcH6wKP68kmHksNmXsTW2Wpump` | PASS, 43.3x the resolved size, PumpSwap WSOL vault | BLIND. A transaction in the window could not be classified. |
| GATO | `HsprHxBRgiVaQdRf3TnKNuZZtaX9JUSPgMFdAkk6pump` | PASS, 34080.0x the resolved size, PumpSwap WSOL vault | BLIND. Scan truncated with 0 parsed creates. |

Full rows: `artifacts/risk-demo.json`.
