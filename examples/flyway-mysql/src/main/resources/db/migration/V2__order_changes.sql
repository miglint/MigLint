-- ML001: type change (INT -> BIGINT) forces ALGORITHM=COPY
ALTER TABLE orders MODIFY COLUMN legacy_code BIGINT NULL;

-- ML001 (warning): VARCHAR 40 -> 100 may cross the 255-byte boundary on utf8mb4
ALTER TABLE orders MODIFY customer_ref VARCHAR(100) NOT NULL;

-- no finding: same type, only the default changes
ALTER TABLE orders MODIFY status VARCHAR(20) NOT NULL DEFAULT 'PENDING';

-- ML004: NOT NULL without DEFAULT
ALTER TABLE orders ADD COLUMN channel VARCHAR(16) NOT NULL;

-- no finding: nullable column, instant on MySQL 8
ALTER TABLE orders ADD COLUMN coupon VARCHAR(32) NULL;
