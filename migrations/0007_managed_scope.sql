ALTER TABLE governance.grant_record
    DROP CONSTRAINT grant_record_check,
    ADD COLUMN dataset_id uuid REFERENCES storage.dataset,
    ADD COLUMN content_id uuid REFERENCES storage.revision,
    ADD CHECK (num_nonnulls(definition_id,revision_id,source_id,submission_id,dataset_id,content_id)<=1);

DROP INDEX governance.current_grant;
CREATE UNIQUE INDEX current_grant ON governance.grant_record
    (organization,domain_key,subject,purpose,actor,delegation,role_key,
     definition_id,revision_id,source_id,binding_revision,submission_id,dataset_id,content_id)
    NULLS NOT DISTINCT WHERE closed_at IS NULL;

ALTER TABLE governance.restriction
    DROP CONSTRAINT restriction_check,
    DROP CONSTRAINT restriction_check2,
    ADD COLUMN dataset_id uuid REFERENCES storage.dataset,
    ADD COLUMN content_id uuid REFERENCES storage.revision,
    ADD CHECK (num_nonnulls(definition_id,revision_id,source_id,submission_id,dataset_id,content_id)<=1),
    ADD CHECK (member_position IS NULL OR
        (member_position>=0 AND (submission_id IS NOT NULL OR content_id IS NOT NULL)));
CREATE INDEX restrictions_managed ON governance.restriction (organization,domain_key,dataset_id,content_id)
    WHERE dataset_id IS NOT NULL OR content_id IS NOT NULL;

ALTER TABLE service.delivery_input
    ALTER COLUMN submission_id DROP NOT NULL,
    ALTER COLUMN contract_revision DROP NOT NULL,
    ADD COLUMN content_id uuid,
    ADD FOREIGN KEY (content_id,model_revision) REFERENCES storage.revision(id,model_revision),
    ADD CHECK (num_nonnulls(content_id,submission_id)=1 AND
        (submission_id IS NULL)=(contract_revision IS NULL));
CREATE INDEX delivery_by_content ON service.delivery_input(content_id,delivery_id) WHERE content_id IS NOT NULL;
