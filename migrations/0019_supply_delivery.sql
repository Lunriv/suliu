-- 同一交接只有一次发送。直读不产生选择，正式供数按选择回查清单。
ALTER TABLE service.handoff ADD COLUMN selection_id uuid REFERENCES service.selection;
CREATE INDEX handoff_by_selection ON service.handoff(selection_id,id) WHERE selection_id IS NOT NULL;
ALTER TABLE service.delivery_input
    ALTER COLUMN ordinal TYPE bigint,
    ADD COLUMN port text,
    ADD COLUMN disclosure_id uuid REFERENCES governance.audit,
    ADD COLUMN mapping_revision uuid REFERENCES model.revision,
    ADD COLUMN mapping_grant uuid REFERENCES governance.grant_record,
    ADD CHECK ((mapping_revision IS NULL)=(mapping_grant IS NULL)),
    ADD CHECK ((port IS NULL)=(disclosure_id IS NULL)),
    ADD CHECK (port IS NOT NULL OR mapping_revision IS NULL);
CREATE INDEX inputs_by_mapping ON service.delivery_input(mapping_revision,delivery_id) WHERE mapping_revision IS NOT NULL;
