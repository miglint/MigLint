ALTER TABLE customer ADD COLUMN display_name VARCHAR(120) NULL;
ALTER TABLE customer ADD COLUMN tier VARCHAR(16) NOT NULL DEFAULT 'FREE';
CREATE INDEX idx_customer_email ON customer (email);
UPDATE customer SET display_name = email WHERE display_name IS NULL AND id BETWEEN 1 AND 10000;
