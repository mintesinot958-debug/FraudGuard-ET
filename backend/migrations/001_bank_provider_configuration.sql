ALTER TABLE api_providers
    ADD COLUMN built_in BOOLEAN NOT NULL DEFAULT FALSE;

ALTER TABLE api_verification_history
    ADD COLUMN bank_slug VARCHAR(40);

CREATE TABLE bank_provider_configs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bank_slug VARCHAR(40) NOT NULL UNIQUE,
    bank_name VARCHAR(100) NOT NULL,
    provider_id INTEGER NOT NULL,
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    connection_status VARCHAR(30) NOT NULL DEFAULT 'not_tested',
    configuration_status VARCHAR(30) NOT NULL DEFAULT 'configured',
    last_successful_verification_at DATETIME,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (provider_id) REFERENCES api_providers(id) ON DELETE RESTRICT
);

CREATE TABLE bank_provider_configuration_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bank_config_id INTEGER NOT NULL,
    bank_slug VARCHAR(40) NOT NULL,
    previous_provider_id INTEGER,
    previous_provider_name VARCHAR(100),
    provider_id INTEGER,
    provider_name VARCHAR(100) NOT NULL,
    enabled BOOLEAN NOT NULL,
    changed_by INTEGER NOT NULL,
    changed_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (bank_config_id) REFERENCES bank_provider_configs(id) ON DELETE CASCADE,
    FOREIGN KEY (previous_provider_id) REFERENCES api_providers(id) ON DELETE SET NULL,
    FOREIGN KEY (provider_id) REFERENCES api_providers(id) ON DELETE SET NULL,
    FOREIGN KEY (changed_by) REFERENCES users(id)
);

CREATE INDEX ix_bank_provider_configs_provider_id
    ON bank_provider_configs (provider_id);
CREATE INDEX ix_api_verification_history_bank_slug
    ON api_verification_history (bank_slug);
CREATE INDEX ix_bank_provider_configuration_history_bank_config_id
    ON bank_provider_configuration_history (bank_config_id);
CREATE INDEX ix_bank_provider_configuration_history_bank_slug
    ON bank_provider_configuration_history (bank_slug);
CREATE INDEX ix_bank_provider_configuration_history_changed_at
    ON bank_provider_configuration_history (changed_at);

INSERT INTO api_providers (
    slug, name, provider_type, base_url, verification_endpoint, auth_type,
    request_method, request_format, request_mapping, response_mapping,
    timeout_seconds, active, built_in, connection_status, created_at, updated_at
)
VALUES (
    'cheki', 'Cheki (Temporary Provider)', 'bank', 'https://cheki.et/api',
    '/verify', 'none', 'POST', 'JSON',
    '{"reference":"reference","amount":"amount"}', '{}',
    15, TRUE, TRUE, 'not_tested', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
);

INSERT INTO bank_provider_configs (
    bank_slug, bank_name, provider_id, enabled, connection_status,
    configuration_status, created_at, updated_at
)
SELECT 'cbe', 'Commercial Bank of Ethiopia (CBE)', id, TRUE, 'not_tested',
       'configured', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
FROM api_providers WHERE slug = 'cheki'
UNION ALL
SELECT 'awash', 'Awash Bank', id, TRUE, 'not_tested', 'configured',
       CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
FROM api_providers WHERE slug = 'cheki'
UNION ALL
SELECT 'dashen', 'Dashen Bank', id, TRUE, 'not_tested', 'configured',
       CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
FROM api_providers WHERE slug = 'cheki'
UNION ALL
SELECT 'boa', 'Bank of Abyssinia (BOA)', id, TRUE, 'not_tested',
       'configured', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
FROM api_providers WHERE slug = 'cheki'
UNION ALL
SELECT 'wegagen', 'Wegagen Bank', id, TRUE, 'not_tested', 'configured',
       CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
FROM api_providers WHERE slug = 'cheki'
UNION ALL
SELECT 'hibret', 'Hibret Bank', id, TRUE, 'not_tested', 'configured',
       CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
FROM api_providers WHERE slug = 'cheki'
UNION ALL
SELECT 'nib', 'Nib International Bank', id, TRUE, 'not_tested',
       'configured', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
FROM api_providers WHERE slug = 'cheki'
UNION ALL
SELECT 'zemen', 'Zemen Bank', id, TRUE, 'not_tested', 'configured',
       CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
FROM api_providers WHERE slug = 'cheki';
