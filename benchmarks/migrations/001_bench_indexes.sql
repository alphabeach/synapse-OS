-- Benchmark-verified indexes (down migration: 001_bench_indexes_down.sql)
-- dashboard_expiring: index-only range on open lots ordered by expiry.
CREATE INDEX IF NOT EXISTS idx_lot_expiring
    ON lot(expiry_date, id) WHERE quantity > 0;

-- dashboard_chase: partial index for old import POs still in flight.
CREATE INDEX IF NOT EXISTS idx_po_chase
    ON purchase_order(last_followup_at)
    WHERE is_import = 1 AND status NOT IN ('received', 'cancelled');
