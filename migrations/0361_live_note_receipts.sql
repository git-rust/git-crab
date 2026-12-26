-- Deleting an imported note clears its target ID but retains the receipt.
CREATE INDEX gitlab_issue_note_imports_live_target
    ON gitlab_issue_note_imports (target_project, note_id)
    WHERE note_id IS NOT NULL;

CREATE INDEX gitlab_review_note_imports_live_target
    ON gitlab_review_note_imports (target_project, comment_id)
    WHERE comment_id IS NOT NULL;
