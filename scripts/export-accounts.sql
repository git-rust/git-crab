\set ON_ERROR_STOP on
\if :{?username}
\else
  \set username ''
\endif
\if :{?include_verified_email}
\else
  \set include_verified_email false
\endif
BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;

SELECT json_build_object(
    'id', u.id,
    'username', u.username,
    'name', u.name,
    'state', u.state,
    'user_type', u.user_type,
    'external', u.external,
    'verified_primary_email', CASE
        WHEN :'include_verified_email'::boolean AND u.confirmed_at IS NOT NULL THEN u.email
    END,
    'profile', json_build_object(
        'bio', coalesce(d.bio, ''),
        'location', coalesce(d.location, ''),
        'website_url', coalesce(d.website_url, ''),
        'organization', coalesce(d.company, ''),
        'job_title', coalesce(d.job_title, ''),
        'pronouns', d.pronouns,
        'preferred_language', u.preferred_language,
        'private_profile', u.private_profile
    )::jsonb || jsonb_strip_nulls(jsonb_build_object(
        'pronunciation', nullif(d.pronunciation, ''),
        'linkedin', nullif(d.linkedin, ''),
        'twitter', nullif(d.twitter, ''),
        'discord', nullif(d.discord, ''),
        'bluesky', nullif(d.bluesky, ''),
        'mastodon', nullif(d.mastodon, ''),
        'github', nullif(d.github, ''),
        'orcid', nullif(d.orcid, ''),
        'appearance', CASE u.layout
            WHEN 0 THEN jsonb_build_object('layout', 'fixed')
            WHEN 1 THEN jsonb_build_object('layout', 'fluid')
        END,
        'achievements_enabled', p.achievements_enabled,
        'text_editor', CASE p.text_editor_type
            WHEN 0 THEN 'not_set'
            WHEN 1 THEN 'plain_text_editor'
            WHEN 2 THEN 'rich_text_editor'
        END
    ))
)
FROM users u
LEFT JOIN user_details d ON d.user_id = u.id
LEFT JOIN user_preferences p ON p.user_id = u.id
WHERE (:'username' = '' OR u.username = :'username')
ORDER BY u.id;

COMMIT;
