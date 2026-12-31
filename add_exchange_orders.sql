USE `position_control`;

CREATE TABLE IF NOT EXISTS `exchange_orders` (
  `id` VARCHAR(64) NOT NULL,
  `user_id` VARCHAR(64) NOT NULL,
  `exchange` VARCHAR(32) NOT NULL,
  `environment` VARCHAR(16) NOT NULL,
  `client_order_id` VARCHAR(32) NOT NULL,
  `exchange_order_id` VARCHAR(64) NULL,
  `symbol` VARCHAR(32) NOT NULL,
  `inst_id` VARCHAR(32) NOT NULL,
  `trade_side` VARCHAR(8) NOT NULL,
  `order_side` VARCHAR(8) NOT NULL,
  `position_side` VARCHAR(16) NOT NULL,
  `margin_mode` VARCHAR(16) NOT NULL,
  `order_type` VARCHAR(16) NOT NULL,
  `reduce_only` TINYINT(1) NOT NULL DEFAULT 0,
  `base_quantity` DECIMAL(38,18) NOT NULL,
  `contracts` DECIMAL(38,18) NOT NULL,
  `price` DECIMAL(38,18) NULL,
  `stop_loss` DECIMAL(38,18) NULL,
  `take_profit` DECIMAL(38,18) NULL,
  `leverage` DECIMAL(38,18) NOT NULL,
  `status` VARCHAR(24) NOT NULL,
  `submitted_at` VARCHAR(40) NULL,
  `updated_at` VARCHAR(40) NOT NULL,
  `raw_response` JSON NULL,
  `last_error` TEXT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_exchange_orders_client_id` (`user_id`,`exchange`,`environment`,`client_order_id`),
  KEY `idx_exchange_orders_user_status` (`user_id`,`status`),
  KEY `idx_exchange_orders_exchange_id` (`exchange_order_id`),
  CONSTRAINT `fk_exchange_orders_user` FOREIGN KEY (`user_id`) REFERENCES `users` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

SHOW TABLES LIKE 'exchange_orders';
