-- ML002 + ML003
ALTER TABLE orders DROP COLUMN notes, CHANGE COLUMN total total_amount DECIMAL(10,2) NOT NULL;
RENAME TABLE audit_log TO audit_events;
DROP TABLE IF EXISTS audit_events;

-- ML005
UPDATE orders SET status = 'MIGRATED';
DELETE FROM orders;
UPDATE orders SET status = 'OK' WHERE status = 'MIGRATED'; -- bounded: fine

-- silenced on purpose
TRUNCATE TABLE orders; -- miglint:ignore ML002: staging data only, agreed with the team
