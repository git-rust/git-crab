-- CE stores the syntax scheme separately from the interface theme.
ALTER TABLE instance_settings ADD COLUMN default_syntax_highlighting_theme integer
    NOT NULL DEFAULT 1 CHECK (default_syntax_highlighting_theme BETWEEN 1 AND 7);

CREATE FUNCTION forge_default_syntax_highlighting_theme() RETURNS bigint LANGUAGE sql STABLE AS $$
    SELECT default_syntax_highlighting_theme::bigint FROM instance_settings WHERE singleton
$$;

-- A new local user inherits the current setting at creation. There is no
-- reliable historical value for existing accounts or incomplete imports.
ALTER TABLE accounts ADD COLUMN color_scheme_id bigint CHECK (color_scheme_id BETWEEN 1 AND 7);
ALTER TABLE accounts ALTER COLUMN color_scheme_id SET DEFAULT forge_default_syntax_highlighting_theme();
