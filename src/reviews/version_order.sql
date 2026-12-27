-- Keep local pushes ahead of CE history even when it was imported later.
-- Order imported versions by ID even if the source clock moved backwards.
ORDER BY CASE WHEN d.version_id IS NULL THEN v.created_at END DESC NULLS LAST, v.id DESC
