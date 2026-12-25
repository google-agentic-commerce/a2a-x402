# Exact Payment Scheme for Nano (XNO)

This document specifies the `exact` payment scheme for the x402 protocol on the Nano (XNO) network.

This scheme facilitates feeless, instant, single-block payments using Nano's block-lattice architecture with client-submitted settlement blocks and on-chain verification.

## Scheme Name

`exact`

## Key Features

- **Feeless**: Zero transaction fees at the protocol level — every amount arrives in full.
- **Instant Settlement**: Sub-second block confirmation on a live mainnet with no mempool, no reorg window, and no minimum confirmations.
- **Self-Verifying Block**: The block's hash and signature are checked from its bytes alone (an ed25519-blake2b signature over the blake2b block hash); the facilitator then reads the payer's frontier and confirmed balance from a Nano node.
- **Single-Use by Construction**: A Nano send block consumes its source account's previous head, so the same block cannot be replayed on a different state. Duplicate-submission is also caught at the network level.
- **Low energy**: no mining and no ordering contest. Each block carries a small anti-spam proof-of-work, which the sender can precompute or, when the facilitator offers it, leave to the facilitator.

## Protocol Flow Overview

The protocol flow for `exact` on Nano follows the standard [x402 pattern](https://github.com/coinbase/x402?tab=readme-ov-file#v1-protocol-sequencing):

1. **Client** makes an HTTP request to a **Resource Server**
2. **Resource Server** responds with a `402 Payment Required` status containing the `paymentRequirements`
3. **Client** builds a Nano `send` block offline (signing with the payer's Nano key), verifies the intended output matches the resource server's amount, and never broadcasts it yet — the signed block IS the payment payload.
4. **Client** sends payment submission with `PaymentPayload` containing the signed block
5. **Resource Server** forwards the signed block to a **Nano Facilitator** for verification (signature, frontier, amount, work validity) and settlement submission
6. **Nano Facilitator** submits the block to the Nano network, which confirms it as the next block in the sender's account chain
7. **Resource Server** delivers the resource

## Sequence Diagram

```mermaid
sequenceDiagram
   participant Client
   participant ResourceServer
   participant NanoFacilitator
   participant NanoNetwork

   Client->>ResourceServer: Request service
   ResourceServer-->>Client: 402 Payment Required
   
   Client->>Client: Build & sign Nano send block offline
   Client->>ResourceServer: Submit PaymentPayload with signed block
   ResourceServer->>NanoFacilitator: Verify + settle (signed block)
   NanoFacilitator->>NanoNetwork: Submit block
   NanoNetwork-->>NanoFacilitator: Confirmed (sub-second)
   NanoFacilitator-->>ResourceServer: Settlement confirmation (block hash)
   ResourceServer-->>Client: Service delivered
```

## `PaymentRequirements` for `exact`

```json
{
  "scheme": "exact",
  "network": "nano:mainnet",
  "maxAmountRequired": "10000000000000000000000000000",
  "asset": "XNO",
  "payTo": "nano_3ah94brzdm3e5nzzpstzcyxgkddt3ydgzi4478jshawrh7gtof5sb8twxqxt",
  "resource": "https://api.example.com/ai-inference",
  "description": "GPT-4o inference call",
  "mimeType": "application/json",
  "maxTimeoutSeconds": 300
}
```

### Field Descriptions

- `network`: The CAIP-2 id `nano:mainnet` (the published Nano scheme also defines `nano:betanet` and `nano:testnet`). This is the same id used by the x402 v2 `exact` scheme on Nano, where the amount field is called `amount`; this document keeps the v1 field names of the other schemes in this directory.
- `maxAmountRequired`: Payment amount in raw, as an integer string (10^30 raw = 1 XNO). The example shows 0.01 XNO.
- `asset`: Always `"XNO"`.
- `payTo`: Nano account address starting with `nano_` (or `xrb_`, legacy prefix). The address carries an embedded blake2b checksum that client and facilitator can validate locally.
- `extra`: Optional. `extra.workOptional: true` signals that the facilitator can generate the block's proof-of-work, so the client may send `"work": "0000000000000000"`.

## `PaymentPayload` Structure

The client submits the signed Nano block as the payload:

```json
{
  "x402Version": 1,
  "scheme": "exact",
  "network": "nano:mainnet",
  "payload": {
    "block": {
      "type": "state",
      "account": "nano_3qgmh14nwztqw4wmcdzy4xpqeejey68chx6nciczwn9abji7ihhum9qtpmdr",
      "previous": "F47B23107E5F34B2CE06F562B5C435DF72A533251CB414C51B2B62A8F63A00E4",
      "representative": "nano_1hza3f7wiiqa7ig3jczyxj5yo86yegcmqk3criaz838j91sxcckpfhbhhra1",
      "balance": "20000000000000000000000000000",
      "link": "A1E71271F5CC2C1D3FFB675F57BAE92D7A0F96EFC04229A397A398795DAAB479",
      "link_as_account": "nano_3ah94brzdm3e5nzzpstzcyxgkddt3ydgzi4478jshawrh7gtof5sb8twxqxt",
      "signature": "<128 hex characters: ed25519-blake2b signature of the block hash>",
      "work": "<16 hex characters: proof-of-work for previous>"
    }
  }
}
```

### Payload Field Descriptions

- `block.type`: Always `"state"` for current Nano blocks.
- `block.previous`: The hash of the previous block in the sender's account chain. This ties the block to a specific chain state and prevents replay.
- `block.account`: The Nano address of the payer.
- `block.representative`: The designated representative of the account (copied from the last block; the payer's own preference).
- `block.balance`: The NEW balance of the sender's account after the send, in raw units. The facilitator verifies that `confirmed_balance - balance` equals the required amount exactly (here 0.03 XNO before, 0.02 XNO after: 0.01 XNO paid).
- `block.link`: For a send, the destination account's 32-byte public key (64 hex chars).
- `block.link_as_account`: The same destination as a `nano_` address. It must equal `payTo` and must be the encoding of `link`.
- `block.signature`: Ed25519 signature (with blake2b-512 in place of SHA-512) of the block hash, made with the sender's private key; 64 bytes, 128 hex chars.
- `block.work`: Proof-of-work for the block's `previous` hash, meeting the network's send threshold (`fffffff800000000` on mainnet). It can be precomputed before the payment; when the requirements carry `extra.workOptional: true` the client may send `0000000000000000` and the facilitator generates it at settlement.

## Nano Facilitator Responsibilities

### Verification

The facilitator MUST verify:

1. **Scheme, network and asset**: `exact`, a supported Nano network id that equals the requirements' `network`, and `XNO`.
2. **Signature**: Compute the blake2b hash of the state block and verify the signature against the public key decoded from `account`.
3. **Destination match**: `link_as_account` equals `payTo` and is the encoding of `link`.
4. **Not already on the ledger**: `block_info` for the computed hash finds nothing (a block that is already published or confirmed is not a new payment).
5. **Frontier match**: `previous` equals the account's `frontier` from `account_info` (with `include_confirmed: true`), and that frontier equals `confirmed_frontier`.
6. **Balance arithmetic**: `confirmed_balance - balance` equals the required amount exactly; a short balance or any other difference is refused.
7. **Work validity**: `work` meets the network's send threshold, unless the facilitator offered to generate it.

### Settlement

After re-running the verification checks, the facilitator publishes the block with the node RPC `process` action (`subtype: "send"`) and polls `block_info` until `confirmed` is `"true"`, up to `maxTimeoutSeconds`. The settlement response carries the block hash as `transaction`.

Nano has no mempool and no reorg window: once the network confirms the block (typically under 1 second on a healthy node), the payment is final. A second block cannot replace it — the `previous` field has already advanced.

### Payment Verification (Resource Server)

The resource server does not need Nano-specific logic. It delegates verification and settlement to the facilitator via the standard x402 calls. The settlement response names the payer account and carries the send block's hash in `transaction`, so the resource server can independently confirm the block on any Nano node (`block_info`) or a block explorer.

## Security Considerations

- **Client-submitted blocks**: The payer signs the block BEFORE sending it to the resource server and never broadcasts it to the network. This prevents a malicious resource server from re-broadcasting the block to a different destination (the `link` would differ, but the payer checks the requirements before signing). In practice, the client signs only after verifying the `payTo` address, `maxAmountRequired`, and `resource` match the intended payment.
- **Replay and double-submit**: The `previous` hash ties the block to a specific chain state, so the same signed block can be accepted by the network only once; the `block_info` existence check refuses a block that is already on the ledger.
- **Work generation**: At the mainnet send threshold, proof-of-work is slow on a CPU without native or GPU code, so clients usually precompute it for their next block or let a facilitator that sets `extra.workOptional` generate it.
- **No refund mechanism**: Nano has no native refund or reversal (good for the merchant, hard for the buyer). The standard x402 `auth-capture` scheme or an out-of-band resolution is required to return funds after settlement, consistent with `exact` on other feeless/final networks.

---

## References

- [Nano Whitepaper](https://nano.org/en/whitepaper)
- [Nano Block Lattice Specification](https://docs.nano.org/protocol-design/ledger/)
- [Nano RPC Protocol](https://docs.nano.org/commands/rpc-protocol/)
- [x402 Core Protocol Specification](https://github.com/coinbase/x402)
- [x402nano/schemes — `exact` on Nano (x402 v2)](https://github.com/x402nano/schemes/blob/main/exact.md)
- [x402nano/exact — TypeScript client, resource server and facilitator](https://github.com/x402nano/exact)
