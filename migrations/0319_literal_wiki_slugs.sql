-- Git-pushed pages were indexed with title normalization even though their
-- file names retained spaces. Repair historical and current lookups together.
UPDATE wiki_edits
SET slug = regexp_replace(file_path, '[.][^.]+$', '')
WHERE file_path LIKE '% %' AND slug NOT LIKE '% %';
