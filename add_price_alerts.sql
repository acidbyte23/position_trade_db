-- Price-level Telegram alerts for existing Position Control installs.
USE `position_control`;

CREATE TABLE IF NOT EXISTS `price_alerts` (
    `id` VARCHAR(64) NOT NULL,
    `user_id` VARCHAR(64) NOT NULL,
    `symbol` VARCHAR(32) NOT NULL,
    `direction` VARCHAR(8) NOT NULL,
    `target_price` DECIMAL(38,18) NOT NULL,
    `created_price` DECIMAL(38,18) NOT NULL,
    `note` VARCHAR(255) NULL,
    `status` VARCHAR(16) NOT NULL,
    `created_at` VARCHAR(40) NOT NULL,
    `updated_at` VARCHAR(40) NOT NULL,
    `triggered_at` VARCHAR(40) NULL,
    `triggered_price` DECIMAL(38,18) NULL,
    `trigger_source` VARCHAR(32) NULL,
    `delivered_at` VARCHAR(40) NULL,
    `attempts` INT NOT NULL DEFAULT 0,
    `last_error` TEXT NULL,
    PRIMARY KEY (`id`),
    KEY `idx_price_alerts_user_status` (`user_id`, `status`),
    KEY `idx_price_alerts_symbol_status` (`symbol`, `status`),
    CONSTRAINT `fk_price_alerts_user`
        FOREIGN KEY (`user_id`) REFERENCES `users` (`id`)
        ON DELETE CASCADE
) ENGINE=InnoDB
  DEFAULT CHARACTER SET utf8mb4
  COLLATE utf8mb4_unicode_ci;

SHOW TABLES LIKE 'price_alerts';
