ALTER TABLE strategies ADD COLUMN scanner_profile JSON NULL;
ALTER TABLE strategies ADD COLUMN scanner_schedule JSON NULL;
ALTER TABLE strategies ADD COLUMN child_strategy_type VARCHAR(191) NULL;
ALTER TABLE strategies ADD COLUMN child_parameters JSON NULL;
ALTER TABLE strategies ADD COLUMN max_children INT NULL;
ALTER TABLE strategies ADD COLUMN selection_limit INT NULL;
