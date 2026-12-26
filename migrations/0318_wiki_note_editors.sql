ALTER TABLE wiki_notes ADD COLUMN last_edited_by text
    REFERENCES accounts(username) ON UPDATE CASCADE ON DELETE SET NULL;
