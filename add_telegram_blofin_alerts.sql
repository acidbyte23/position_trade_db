-- Reliable Telegram delivery for BloFin exchange events.
-- Run before deploying the matching application release:
--   sudo mariadb position_control < add_telegram_blofin_alerts.sql

USE `position_control`;

CREATE TABLE IF NOT EXISTS `telegram_exchange_outbox` (
    `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    `user_id` VARCHAR(64) NOT NULL,
    `exchange` VARCHAR(32) NOT NULL,
    `environment` VARCHAR(16) NOT NULL,
    `exchange_event_id` VARCHAR(128) NOT NULL,
    `event_type` VARCHAR(32) NOT NULL,
    `payload` JSON NOT NULL,
    `created_at` VARCHAR(40) NOT NULL,
    `sent_at` VARCHAR(40) NULL,
    `attempts` INT NOT NULL DEFAULT 0,
    `last_error` TEXT NULL,
    PRIMARY KEY (`id`),
    UNIQUE KEY `uq_telegram_exchange_event` (
        `user_id`,
        `exchange`,
        `environment`,
        `exchange_event_id`,
        `event_type`
    ),
    KEY `idx_telegram_exchange_outbox_pending`
        (`sent_at`, `created_at`),
    CONSTRAINT `fk_telegram_exchange_outbox_user`
        FOREIGN KEY (`user_id`)
        REFERENCES `users` (`id`)
        ON DELETE CASCADE
) ENGINE=InnoDB
  DEFAULT CHARACTER SET utf8mb4
  COLLATE utf8mb4_unicode_ci;

SHOW TABLES LIKE 'telegram_exchange_outbox';
