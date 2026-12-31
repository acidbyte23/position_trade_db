-- Add encrypted exchange credential storage.
-- Run as MariaDB root before deploying the matching application release:
--   sudo mariadb position_control < add_exchange_connections.sql

USE `position_control`;

CREATE TABLE IF NOT EXISTS `exchange_connections` (
    `id` VARCHAR(64) NOT NULL,
    `user_id` VARCHAR(64) NOT NULL,
    `exchange` VARCHAR(32) NOT NULL,
    `environment` VARCHAR(16) NOT NULL,
    `api_key_ciphertext` TEXT NOT NULL,
    `api_secret_ciphertext` TEXT NOT NULL,
    `passphrase_ciphertext` TEXT NOT NULL,
    `api_key_hint` VARCHAR(16) NOT NULL,
    `permissions` JSON NOT NULL,
    `trading_enabled` TINYINT(1) NOT NULL DEFAULT 0,
    `created_at` VARCHAR(40) NOT NULL,
    `updated_at` VARCHAR(40) NOT NULL,
    `last_verified_at` VARCHAR(40) NULL,
    PRIMARY KEY (`id`),
    UNIQUE KEY `uq_exchange_connection_user_venue_env`
        (`user_id`, `exchange`, `environment`),
    KEY `idx_exchange_connections_user` (`user_id`),
    CONSTRAINT `fk_exchange_connections_user`
        FOREIGN KEY (`user_id`)
        REFERENCES `users` (`id`)
        ON DELETE CASCADE
) ENGINE=InnoDB
  DEFAULT CHARACTER SET utf8mb4
  COLLATE utf8mb4_unicode_ci;

SELECT
    `exchange`,
    `environment`,
    COUNT(*) AS `saved_connections`
FROM `exchange_connections`
GROUP BY `exchange`, `environment`;
