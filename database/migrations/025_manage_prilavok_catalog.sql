-- Add management data without rewriting offers or their original submissions.
-- Guard each atomic ALTER so a partially applied migration can be retried.
SET @prl025_catalog_ddl = IF(
    EXISTS (
        SELECT 1 FROM information_schema.COLUMNS
        WHERE TABLE_SCHEMA = DATABASE()
          AND TABLE_NAME = 'PrilavokSellerMarket'
          AND COLUMN_NAME = 'catalog_version'
    ),
    'DO 0',
    'ALTER TABLE PrilavokSellerMarket
        ADD COLUMN catalog_status ENUM(''ACTIVE'', ''PAUSED'', ''ARCHIVED'') NOT NULL DEFAULT ''ACTIVE'',
        ADD COLUMN catalog_version INT UNSIGNED NOT NULL DEFAULT 1'
);
PREPARE prl025_catalog FROM @prl025_catalog_ddl;
EXECUTE prl025_catalog;
DEALLOCATE PREPARE prl025_catalog;

SET @prl025_offer_ddl = IF(
    EXISTS (
        SELECT 1 FROM information_schema.COLUMNS
        WHERE TABLE_SCHEMA = DATABASE()
          AND TABLE_NAME = 'PrilavokOffer'
          AND COLUMN_NAME = 'version'
    ),
    'DO 0',
    'ALTER TABLE PrilavokOffer
        ADD COLUMN version INT UNSIGNED NOT NULL DEFAULT 1,
        ADD COLUMN availability_status ENUM(''AVAILABLE'', ''OUT_OF_STOCK'', ''TEMPORARILY_UNAVAILABLE'') NULL,
        ADD COLUMN stock_unit ENUM(''kg'', ''g'', ''pcs'', ''pack'') NULL,
        ADD COLUMN edited_at DATETIME(6) NULL,
        ADD COLUMN archived_at DATETIME(6) NULL,
        ADD COLUMN gallery JSON NULL,
        ADD INDEX idx_PrlOffer_working (seller_id, archived_at, offer_id)'
);
PREPARE prl025_offer FROM @prl025_offer_ddl;
EXECUTE prl025_offer;
DEALLOCATE PREPARE prl025_offer;

CREATE TABLE IF NOT EXISTS PrilavokCatalogOperation (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    seller_id BIGINT UNSIGNED NOT NULL,
    offer_id BIGINT UNSIGNED NULL,
    idempotency_key VARCHAR(128) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    fingerprint CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    actor_id BIGINT UNSIGNED NOT NULL,
    recorded_at DATETIME(6) NOT NULL,
    product_name_snapshot VARCHAR(200) NULL,
    events JSON NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uk_PrlCatalogOperation_key UNIQUE (seller_id, idempotency_key),
    INDEX idx_PrlCatalogOperation_history (seller_id, id),
    INDEX idx_PrlCatalogOperation_offer (seller_id, offer_id, id),
    CONSTRAINT fk_PrlCatalogOperation_seller FOREIGN KEY (seller_id)
        REFERENCES PrilavokSellerMarket (seller_id) ON DELETE RESTRICT,
    CONSTRAINT fk_PrlCatalogOperation_offer FOREIGN KEY (offer_id)
        REFERENCES PrilavokOffer (offer_id) ON DELETE RESTRICT,
    CONSTRAINT chk_PrlCatalogOperation_events CHECK (JSON_TYPE(events) = 'ARRAY')
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COLLATE = utf8mb4_0900_ai_ci;
