-- Keep on-demand observations proportional to the sample, even after years
-- of terminal deliveries. No per-cycle counter writes or cross-worker locks.
CREATE INDEX delivery_effects_uncertain
    ON delivery_effects(destination,updated_at) WHERE state='uncertain';
CREATE INDEX pending_removals_due ON pending_repository_removals(queued_at);
