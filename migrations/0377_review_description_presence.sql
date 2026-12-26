-- Preserve historical empty strings. Only new reviews record omission.
ALTER TABLE reviews ADD COLUMN description_is_null boolean NOT NULL DEFAULT false,
    ADD CONSTRAINT review_description_null_check CHECK (NOT description_is_null OR description='');
