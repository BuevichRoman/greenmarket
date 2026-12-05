-- A market administrator stays scoped even with zero assigned markets.
-- Existing Administrator rows retain GreenMarket-wide access.
-- MySQL commits DDL per statement. Allow retry if the migration was interrupted
-- before the runner could record its version.
SET @prl024_role_ddl = IF(
    EXISTS (
        SELECT 1 FROM information_schema.COLUMNS
        WHERE TABLE_SCHEMA = DATABASE()
          AND TABLE_NAME = 'Administrator'
          AND COLUMN_NAME = 'is_prilavok_market_admin'
    ),
    'DO 0',
    'ALTER TABLE Administrator ADD COLUMN is_prilavok_market_admin BOOLEAN NOT NULL DEFAULT FALSE'
);
PREPARE prl024_role_ddl FROM @prl024_role_ddl;
EXECUTE prl024_role_ddl;
DEALLOCATE PREPARE prl024_role_ddl;

CREATE TABLE IF NOT EXISTS PrilavokMarketAdminMarket (
    admin_id BIGINT UNSIGNED NOT NULL,
    market_id BIGINT UNSIGNED NOT NULL,
    PRIMARY KEY (admin_id, market_id),
    CONSTRAINT fk_PrlMarketAdmin_admin
        FOREIGN KEY (admin_id) REFERENCES Administrator (id) ON DELETE CASCADE,
    CONSTRAINT fk_PrlMarketAdmin_market
        FOREIGN KEY (market_id) REFERENCES Market (id) ON DELETE RESTRICT
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COLLATE = utf8mb4_0900_ai_ci;

-- One pilot catalog per seller. A row with NULL market_id retains participation.
CREATE TABLE IF NOT EXISTS PrilavokSellerMarket (
    seller_id BIGINT UNSIGNED NOT NULL,
    market_id BIGINT UNSIGNED NULL,
    confirmed_by BIGINT UNSIGNED NOT NULL,
    confirmed_at DATETIME(6) NOT NULL,
    PRIMARY KEY (seller_id),
    CONSTRAINT fk_PrlSellerMarket_seller
        FOREIGN KEY (seller_id) REFERENCES Seller (id) ON DELETE RESTRICT,
    CONSTRAINT fk_PrlSellerMarket_market
        FOREIGN KEY (market_id) REFERENCES Market (id) ON DELETE RESTRICT,
    CONSTRAINT fk_PrlSellerMarket_admin
        FOREIGN KEY (confirmed_by) REFERENCES Administrator (id) ON DELETE RESTRICT
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COLLATE = utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS PrilavokGrant (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    telegram_user_id BIGINT UNSIGNED NOT NULL,
    username VARCHAR(32) CHARACTER SET ascii COLLATE ascii_bin NULL,
    seller_id BIGINT UNSIGNED NULL,
    market_id BIGINT UNSIGNED NULL,
    revoked_at DATETIME(6) NULL,
    PRIMARY KEY (id),
    CONSTRAINT ck_PrlGrant_telegram CHECK (telegram_user_id BETWEEN 1 AND 4503599627370495),
    CONSTRAINT ck_PrlGrant_target CHECK ((seller_id IS NULL) <> (market_id IS NULL)),
    CONSTRAINT uk_PrlGrant_telegram_seller UNIQUE (telegram_user_id, seller_id),
    CONSTRAINT uk_PrlGrant_telegram_market UNIQUE (telegram_user_id, market_id),
    CONSTRAINT fk_PrlGrant_seller
        FOREIGN KEY (seller_id) REFERENCES PrilavokSellerMarket (seller_id) ON DELETE RESTRICT,
    CONSTRAINT fk_PrlGrant_market
        FOREIGN KEY (market_id) REFERENCES Market (id) ON DELETE RESTRICT
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COLLATE = utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS PrilavokGrantAudit (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    grant_id BIGINT UNSIGNED NOT NULL,
    admin_id BIGINT UNSIGNED NOT NULL,
    operation ENUM('grant', 'rename', 'revoke', 'reactivate') NOT NULL,
    created_at DATETIME(6) NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT fk_PrlGrantAudit_grant
        FOREIGN KEY (grant_id) REFERENCES PrilavokGrant (id) ON DELETE RESTRICT,
    CONSTRAINT fk_PrlGrantAudit_admin
        FOREIGN KEY (admin_id) REFERENCES Administrator (id) ON DELETE RESTRICT
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COLLATE = utf8mb4_0900_ai_ci;
