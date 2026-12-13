-- A Prilavok display name never overwrites the shared platform account or
-- the original registration payload used to check request_id replays.
CREATE TABLE IF NOT EXISTS PrilavokSellerDisplayName (
    seller_id BIGINT UNSIGNED NOT NULL,
    name VARCHAR(200) NOT NULL,
    updated_by BIGINT UNSIGNED NOT NULL,
    updated_at DATETIME(6) NOT NULL,
    PRIMARY KEY (seller_id),
    CONSTRAINT fk_PrlDisplayName_seller FOREIGN KEY (seller_id)
        REFERENCES PrilavokSellerMarket (seller_id) ON DELETE CASCADE,
    CONSTRAINT fk_PrlDisplayName_admin FOREIGN KEY (updated_by)
        REFERENCES Administrator (id) ON DELETE RESTRICT
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COLLATE = utf8mb4_0900_ai_ci;
