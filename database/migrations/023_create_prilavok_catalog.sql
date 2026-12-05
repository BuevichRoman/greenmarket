-- Prilavok submissions and offers share only the Seller and Product references
-- with the existing GreenMarket catalog. MySQL 8.0.16+, InnoDB.
CREATE TABLE IF NOT EXISTS PrilavokSubmission (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    seller_id BIGINT UNSIGNED NOT NULL,
    submission_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    telegram_user_id BIGINT UNSIGNED NOT NULL,
    fingerprint CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    status ENUM('pending', 'saved') NOT NULL DEFAULT 'pending',
    created_at DATETIME(6) NOT NULL DEFAULT (UTC_TIMESTAMP(6)),
    last_attempt_at DATETIME(6) NOT NULL DEFAULT (UTC_TIMESTAMP(6)),
    saved_at DATETIME(6) NULL,

    PRIMARY KEY (id),
    CONSTRAINT uk_PrilavokSubmission_seller_uuid UNIQUE (seller_id, submission_id),
    -- This key lets the offer FK enforce that the submission belongs to its seller.
    CONSTRAINT uk_PrilavokSubmission_id_seller UNIQUE (id, seller_id),
    CONSTRAINT fk_PrilavokSubmission_seller
        FOREIGN KEY (seller_id) REFERENCES Seller (id) ON DELETE RESTRICT,
    CONSTRAINT chk_PrilavokSubmission_uuid CHECK (
        REGEXP_LIKE(submission_id, '^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$', 'c')
    ),
    CONSTRAINT chk_PrilavokSubmission_fingerprint CHECK (REGEXP_LIKE(fingerprint, '^[0-9a-f]{64}$', 'c')),
    CONSTRAINT chk_PrilavokSubmission_telegram_id CHECK (telegram_user_id BETWEEN 1 AND 4503599627370495),
    CONSTRAINT chk_PrilavokSubmission_status CHECK (
        (status = 'pending' AND saved_at IS NULL) OR (status = 'saved' AND saved_at IS NOT NULL)
    )
) ENGINE = InnoDB
  DEFAULT CHARSET = utf8mb4
  COLLATE = utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS PrilavokOffer (
    offer_id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    submission_id BIGINT UNSIGNED NOT NULL,
    seller_id BIGINT UNSIGNED NOT NULL,
    draft_item_id VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    product_id BIGINT UNSIGNED NULL,
    name VARCHAR(200) NOT NULL,
    price DECIMAL(12,2) NULL,
    currency CHAR(3) CHARACTER SET ascii COLLATE ascii_bin NULL,
    stock DECIMAL(12,3) NULL,
    unit VARCHAR(30) NULL,
    variety VARCHAR(200) NULL,
    category_label VARCHAR(200) NULL,
    photo_key VARCHAR(500) NULL,

    PRIMARY KEY (offer_id),
    CONSTRAINT uk_PrilavokOffer_submission_item UNIQUE (submission_id, draft_item_id),
    INDEX idx_PrilavokOffer_seller_offer (seller_id, offer_id),
    CONSTRAINT fk_PrilavokOffer_submission FOREIGN KEY (submission_id, seller_id)
        REFERENCES PrilavokSubmission (id, seller_id) ON DELETE RESTRICT,
    CONSTRAINT fk_PrilavokOffer_seller
        FOREIGN KEY (seller_id) REFERENCES Seller (id) ON DELETE RESTRICT,
    CONSTRAINT fk_PrilavokOffer_product
        FOREIGN KEY (product_id) REFERENCES Product (id) ON DELETE SET NULL,
    CONSTRAINT chk_PrilavokOffer_draft_item_id CHECK (
        CHAR_LENGTH(draft_item_id) > 0 AND NOT REGEXP_LIKE(draft_item_id, '[^A-Za-z0-9_-]', 'c')
    ),
    CONSTRAINT chk_PrilavokOffer_name CHECK (CHAR_LENGTH(TRIM(name)) > 0),
    CONSTRAINT chk_PrilavokOffer_price CHECK (price >= 0),
    CONSTRAINT chk_PrilavokOffer_stock CHECK (stock >= 0),
    CONSTRAINT chk_PrilavokOffer_currency CHECK (
        (price IS NULL AND currency IS NULL)
        OR (price IS NOT NULL AND currency IS NOT NULL AND currency IN ('RUB', 'UZS', 'MAD', 'EUR', 'USD'))
    )
) ENGINE = InnoDB
  DEFAULT CHARSET = utf8mb4
  COLLATE = utf8mb4_0900_ai_ci;
