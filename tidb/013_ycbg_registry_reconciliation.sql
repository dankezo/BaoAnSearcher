ALTER TABLE data_registry_meta
  ADD COLUMN IF NOT EXISTS last_reconciled_at TIMESTAMP NULL DEFAULT NULL;

-- Carry the most recent verified finish into the registry during rollout.
UPDATE data_registry_meta AS registry
JOIN app_metadata AS legacy ON legacy.key_name = 'msc_ycbg_reconciled_at'
SET registry.last_reconciled_at = legacy.updated_at
WHERE registry.dataset_code = 'MSC_YCBG'
  AND (registry.last_reconciled_at IS NULL OR registry.last_reconciled_at < legacy.updated_at);
