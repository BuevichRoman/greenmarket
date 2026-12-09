-- Preserve the IDs of existing sellers and reserve the upper half of the
-- JavaScript safe integer range for sellers registered only in Prilavok.
CREATE TABLE IF NOT EXISTS PrilavokMarketSeller (
    seller_id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    name VARCHAR(200) NOT NULL,
    admin_id BIGINT UNSIGNED NOT NULL,
    request_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    PRIMARY KEY (seller_id),
    CONSTRAINT uk_PrlMarketSeller_request UNIQUE (admin_id, request_id),
    CONSTRAINT fk_PrlMarketSeller_admin FOREIGN KEY (admin_id) REFERENCES Administrator (id) ON DELETE RESTRICT
) ENGINE = InnoDB AUTO_INCREMENT = 4503599627370496
  DEFAULT CHARSET = utf8mb4 COLLATE = utf8mb4_0900_ai_ci;

SET @prl026_add_registration = IF(
    EXISTS (SELECT 1 FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE()
            AND TABLE_NAME = 'PrilavokSellerMarket' AND COLUMN_NAME = 'market_seller_id'),
    'DO 0',
    'ALTER TABLE PrilavokSellerMarket
       ADD COLUMN platform_seller_id BIGINT UNSIGNED NULL,
       ADD COLUMN market_seller_id BIGINT UNSIGNED NULL,
       ADD CONSTRAINT uk_PrlSeller_platform UNIQUE (platform_seller_id),
       ADD CONSTRAINT uk_PrlSeller_market_seller UNIQUE (market_seller_id),
       ADD CONSTRAINT fk_PrlSeller_platform FOREIGN KEY (platform_seller_id) REFERENCES Seller (id) ON DELETE RESTRICT,
       ADD CONSTRAINT fk_PrlSeller_market_seller FOREIGN KEY (market_seller_id)
         REFERENCES PrilavokMarketSeller (seller_id) ON DELETE RESTRICT'
);
PREPARE prl026_stmt FROM @prl026_add_registration;
EXECUTE prl026_stmt;
DEALLOCATE PREPARE prl026_stmt;

UPDATE PrilavokSellerMarket
SET platform_seller_id = seller_id
WHERE platform_seller_id IS NULL AND market_seller_id IS NULL;

SET @prl026_seller_identity = IF(
    EXISTS (SELECT 1 FROM information_schema.REFERENTIAL_CONSTRAINTS WHERE CONSTRAINT_SCHEMA = DATABASE()
            AND TABLE_NAME = 'PrilavokSellerMarket' AND CONSTRAINT_NAME = 'fk_PrlSellerMarket_seller'),
    'ALTER TABLE PrilavokSellerMarket DROP FOREIGN KEY fk_PrlSellerMarket_seller',
    'DO 0'
);
PREPARE prl026_stmt FROM @prl026_seller_identity;
EXECUTE prl026_stmt;
DEALLOCATE PREPARE prl026_stmt;

SET @prl026_submission_owner = IF(
    EXISTS (SELECT 1 FROM information_schema.REFERENTIAL_CONSTRAINTS WHERE CONSTRAINT_SCHEMA = DATABASE()
            AND TABLE_NAME = 'PrilavokSubmission' AND CONSTRAINT_NAME = 'fk_PrilavokSubmission_seller'),
    'ALTER TABLE PrilavokSubmission DROP FOREIGN KEY fk_PrilavokSubmission_seller,
       ADD CONSTRAINT fk_PrilavokSubmission_participant FOREIGN KEY (seller_id)
         REFERENCES PrilavokSellerMarket (seller_id) ON DELETE RESTRICT',
    'DO 0'
);
PREPARE prl026_stmt FROM @prl026_submission_owner;
EXECUTE prl026_stmt;
DEALLOCATE PREPARE prl026_stmt;

SET @prl026_offer_owner = IF(
    EXISTS (SELECT 1 FROM information_schema.REFERENTIAL_CONSTRAINTS WHERE CONSTRAINT_SCHEMA = DATABASE()
            AND TABLE_NAME = 'PrilavokOffer' AND CONSTRAINT_NAME = 'fk_PrilavokOffer_seller'),
    'ALTER TABLE PrilavokOffer DROP FOREIGN KEY fk_PrilavokOffer_seller,
       ADD CONSTRAINT fk_PrilavokOffer_participant FOREIGN KEY (seller_id)
         REFERENCES PrilavokSellerMarket (seller_id) ON DELETE RESTRICT',
    'DO 0'
);
PREPARE prl026_stmt FROM @prl026_offer_owner;
EXECUTE prl026_stmt;
DEALLOCATE PREPARE prl026_stmt;
