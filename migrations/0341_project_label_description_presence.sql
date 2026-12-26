-- Earlier writers stored both omitted and explicitly empty descriptions as ''.
-- Preserve their values and keep the text column readable by existing clients.
ALTER TABLE project_labels
    ADD COLUMN description_provided boolean NOT NULL DEFAULT true;
