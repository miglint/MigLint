-- Baseline. Nothing here is reported: the tables are created in this same migration.
CREATE TABLE `orders` (
  `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  `customer_ref` VARCHAR(40) NOT NULL,
  `status` VARCHAR(20) NOT NULL DEFAULT 'NEW',
  `total` DECIMAL(10,2) NOT NULL,
  `notes` TEXT NULL,
  `legacy_code` INT(11) DEFAULT NULL,
  PRIMARY KEY (`id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE `audit_log` (
  `id` BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
  `payload` TEXT
) ENGINE=InnoDB;

ALTER TABLE `audit_log` ADD COLUMN `created_at` DATETIME NOT NULL; -- fresh table: not reported
