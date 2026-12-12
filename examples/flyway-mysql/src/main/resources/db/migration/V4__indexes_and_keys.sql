-- ML001: FULLTEXT index, DROP PRIMARY KEY, charset conversion, explicit COPY
CREATE FULLTEXT INDEX ft_orders_ref ON orders (customer_ref);
ALTER TABLE orders DROP PRIMARY KEY;
ALTER TABLE orders CONVERT TO CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
ALTER TABLE orders ADD INDEX idx_status (status), ALGORITHM=COPY;

-- ML004 (warning): coupon is nullable (V2) and becomes NOT NULL
ALTER TABLE orders MODIFY coupon VARCHAR(32) NOT NULL;

-- no finding: guarded, MySQL refuses to run it if it cannot be online
ALTER TABLE orders MODIFY legacy_code INT NULL, ALGORITHM=INPLACE, LOCK=NONE;

-- no finding: plain secondary index is online
CREATE INDEX idx_orders_channel ON orders (channel);

DELIMITER //
CREATE PROCEDURE purge_orders()
BEGIN
  -- statements inside a routine body are not migration statements
  DELETE FROM orders;
  IF 1 = 1 THEN
    UPDATE orders SET status = 'X';
  END IF;
END //
DELIMITER ;
