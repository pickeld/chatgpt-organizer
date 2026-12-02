-- 0003 (execution fixes): lease for automated apply.

-- When the running apply last claimed or renewed its hold on the plan (status 'applying'). An apply renews it after
-- every item; a claim older than the lease (executor APPLY_LEASE_SECONDS) belongs to a process that died, and the
-- plan may be applied again (in-flight operations are reconciled by idempotency key first) or superseded.
ALTER TABLE plans ADD COLUMN claimed_at TEXT;
