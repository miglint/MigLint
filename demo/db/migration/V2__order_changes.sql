-- Demo migration for the miglint action. Do not merge.
ALTER TABLE orders MODIFY customer_note TEXT NULL;

ALTER TABLE orders RENAME COLUMN total TO total_amount;
