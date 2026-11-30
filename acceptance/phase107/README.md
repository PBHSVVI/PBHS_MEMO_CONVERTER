# Phase 10.7 representative qualification

## Isolation and rollback

The isolated recovery branch starts from Phase 10.6 commit
af6bb738b5208c7394a89d119a755c7da266e1e0. The representative route enters
primary interpretation immediately after source structuring and crop binding.
The legacy draft, marking verifier and editor-as-recovery remain available as
the rollback baseline for earlier runs. The representative route cannot fall
back to them, and production Process Memo does not select the new route.

The hosted workflow currently exposes only the zero-inference primary plan.
It reads the existing trial and immutable artifacts, reconciles all historical
credit namespaces, and binds the exact representative crops. The provider key
and proposed database connection are absent from this mode.

## Hosted changes requiring separate approval

1. Have the PBHS database administrator review and apply
   [rolling-credit.proposed.sql](rolling-credit.proposed.sql) to the PBHS project
   only. This creates the private schema memo_credit, three accounting tables,
   three narrowly granted worker functions, and a disabled NOLOGIN role.
   It changes no existing memo schema or data. The file is outside
   the migration directory.
2. Bootstrap the role through the administrative credential channel using a
   unique server-only password. Refer to the role as memo_phase107_worker for
   a direct connection or memo_phase107_worker.njrqiurqljwtuqrvguhj through
   the PBHS pooler. Use the exact dashboard-provided PBHS host, database postgres
   and sslmode verify-full. Grant only the permissions specified in the proposal.
3. Re-run the read-only primary plan and verify its exact source identity,
   expiry, historical digest and balances. As the administrator, insert the one
   phase107 account row using the bound job ID and original file digest,
   priced and settled totals, outstanding and uncertain amounts, legacy
   unbooked headroom, and the five item keys and each stage's caps from that
   plan. Use the original trial authorisation window. The account enforces
   the US$2 pilot ceiling and the US$0.25 Phase 10.7 ceiling.
   Refuse activation if receipts, hashes, covered legacy namespaces or the
   authorised window have changed. Keep the historical Storage objects immutable.
4. In a restricted GitHub environment for the isolated qualification branch,
   supply the server-only MEMO_PHASE107_CREDIT_DSN secret. Add the
   primary_representative input to the qualification workflow and permit it to
   receive this secret and the existing Luna key only on the approved branch and
   commit. Install [requirements.txt](requirements.txt) only for that paid step.
   Retain the existing PBHS worker credential and MEMO_LUNA_TRIAL_AUTHORIZATION
   checks, source binding, included-credit confirmation and no-fallback route.
   Leave Process Memo, Pages, production main and departmental access unchanged.
5. Dispatch once for the five planned crops. Store exact proposals, independent
   moderation and accounting receipts privately. Compare each admitted route
   and its marks against the original crop and the independent source inventory.
   Wider processing stays disabled until that independent check passes.

Hosted database, credential and paid workflow changes await approval.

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

Run `py -3.13 acceptance/phase107/qualify_postgres.py` to test the proposed
SQL in a disposable network-isolated Supabase PostgreSQL 17.11 container.
Run the Phase 10.7 engine tests alongside the standard engine suite for
the proposal, moderation, canonical and credit client boundaries.
