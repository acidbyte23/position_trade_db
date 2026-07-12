-- Add Telegram account linking and reliable SL/TP notification delivery.
-- Run as MariaDB root:
--   sudo mariadb position_control < add_telegram_tables.sql

USE `position_control`;

CREATE TABLE IF NOT EXISTS `telegram_connections` (
    `user_id` VARCHAR(64) NOT NULL,
    `chat_id` BIGINT NOT NULL,
    `telegram_user_id` BIGINT NULL,
    `telegram_username` VARCHAR(64) NULL,
    `first_name` VARCHAR(128) NULL,
    `linked_at` VARCHAR(40) NOT NULL,
    `notifications_enabled` TINYINT(1) NOT NULL DEFAULT 1,
    PRIMARY KEY (`user_id`),
    UNIQUE KEY `uq_telegram_connections_chat_id` (`chat_id`),
    CONSTRAINT `fk_telegram_connections_user`
        FOREIGN KEY (`user_id`)
        REFERENCES `users` (`id`)
        ON DELETE CASCADE
) ENGINE=InnoDB
  DEFAULT CHARACTER SET utf8mb4
  COLLATE utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `telegram_link_tokens` (
    `token_hash` VARCHAR(64) NOT NULL,
    `user_id` VARCHAR(64) NOT NULL,
    `created_at` VARCHAR(40) NOT NULL,
    `expires_at` VARCHAR(40) NOT NULL,
    `consumed_at` VARCHAR(40) NULL,
    PRIMARY KEY (`token_hash`),
    KEY `idx_telegram_link_tokens_user_created`
        (`user_id`, `created_at`),
    KEY `idx_telegram_link_tokens_expiry` (`expires_at`),
    CONSTRAINT `fk_telegram_link_tokens_user`
        FOREIGN KEY (`user_id`)
        REFERENCES `users` (`id`)
        ON DELETE CASCADE
) ENGINE=InnoDB
  DEFAULT CHARACTER SET utf8mb4
  COLLATE utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `telegram_bot_state` (
    `state_key` VARCHAR(64) NOT NULL,
    `state_value` TEXT NOT NULL,
    `updated_at` VARCHAR(40) NOT NULL,
    PRIMARY KEY (`state_key`)
) ENGINE=InnoDB
  DEFAULT CHARACTER SET utf8mb4
  COLLATE utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `telegram_notification_outbox` (
    `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    `user_id` VARCHAR(64) NOT NULL,
    `trade_id` VARCHAR(64) NOT NULL,
    `event_type` VARCHAR(32) NOT NULL,
    `payload` JSON NOT NULL,
    `created_at` VARCHAR(40) NOT NULL,
    `sent_at` VARCHAR(40) NULL,
    `attempts` INT NOT NULL DEFAULT 0,
    `last_error` TEXT NULL,
    PRIMARY KEY (`id`),
    UNIQUE KEY `uq_telegram_outbox_trade_event`
        (`user_id`, `trade_id`, `event_type`),
    KEY `idx_telegram_outbox_pending`
        (`sent_at`, `created_at`),
    CONSTRAINT `fk_telegram_outbox_user`
        FOREIGN KEY (`user_id`)
        REFERENCES `users` (`id`)
        ON DELETE CASCADE,
    CONSTRAINT `fk_telegram_outbox_trade`
        FOREIGN KEY (`trade_id`)
        REFERENCES `trades` (`id`)
        ON DELETE CASCADE
) ENGINE=InnoDB
  DEFAULT CHARACTER SET utf8mb4
  COLLATE utf8mb4_unicode_ci;

SHOW TABLES LIKE 'telegram%';
