# Phase 10.7 representative qualification

## Isolation and rollback

The isolated recovery branch starts from Phase 10.6 commit
af6bb738b5208c7394a89d119a755c7da266e1e0. The representative route enters
primary interpretation immediately after source structuring and crop binding.
The legacy draft, marking verifier and editor-as-recovery remain available as
the rollback baseline for earlier runs. The representative route cannot fall
back to them, and production Process Memo does not select the new route.

The zero-inference primary plan reads the existing trial and immutable
artifacts, reconciles historical credit namespaces, and binds the representative
crops. This mode receives no provider key or ledger worker token.

## Isolated hosted activation

1. Retain the Phase 10.7B
   [private ledger](rolling-credit.proposed.sql) and its reconciled account row.
   Validate its authorisation window, historical digest, source identity, five
   item bindings, request caps, liabilities, and the US$2 and US$0.25 ceilings.
2. Apply the [HTTPS RPC wrappers](rolling-credit-https.sql) only to the PBHS
   project. Substitute the SHA-256 of the isolated worker token. The three RPCs
   delegate to the installed balance, claim and settlement transactions. The
   underlying tables stay outside the Data API and have no direct worker grants.
3. Set the token only in the branch-restricted GitHub environment as
   `MEMO_PHASE107_WORKER_TOKEN`. The RPCs require the existing server-side
   Supabase credential plus that token. Leave the original database login
   disabled. Pin the exact workflow commit, mode and run ID.
4. Verify the real HTTPS balance without a provider key, then dispatch the
   representative mode once for the five approved source crops. Retain exact
   proposals, moderation and accounting receipts in private Storage. Verify
   the admissions against the independent source inventory.
5. Remove the dispatch authorisation and worker token and revoke the RPC grants
   when the bounded run finishes. Preserve the transactional ledger and private
   evidence for controller review.

Process Memo, Pages, production main and departmental access are outside this
activation.

## Accounting rules

A verified settlement is the conservative price recalculated from validated
provider usage and rates. An outstanding request keeps its full reservation
until verified settlement. A lost acknowledgement, crash, timeout, invalid
receipt or expired authorisation never creates another opportunity to dispatch
the same request. Uncertain receipts retain their full allowance.

The forecast retains unbooked capacity still accessible to legacy writers as a
separate headroom hold until those writers have been closed and re-reconciled.
The rolling balance releases any unused amount from a verified settlement.
The accounting values represent validated usage and conservative costing.

The database serializes claims and settlements through an account row write.
Each primary and moderation claim has a unique item and request identity.
A duplicate fails even when a previous worker committed the claim and lost
the response. Only a readable, settled primary receipt allows moderation
for that same item.

## Local qualification

Run `py -3.13 acceptance/phase107/qualify_postgres.py` to test the ledger and
its RPCs in a disposable network-isolated Supabase PostgreSQL 17.11 container.
Run the Phase 10.7 engine tests alongside the standard engine suite for
the proposal, moderation, canonical and credit client boundaries.
