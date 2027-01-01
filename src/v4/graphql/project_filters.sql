    FROM forge_visible_projects($1) p
    JOIN forge_projects pr ON pr.id=p.id
    JOIN namespaces n ON n.id=p.namespace_id
    WHERE ($2='' OR strpos(lower(p.display_name),lower($2))>0 OR strpos(lower(p.name),lower($2))>0
        OR strpos(lower(p.description),lower($2))>0
        OR ($3 AND (strpos(lower(p.owner||'/'||p.name),lower($2))>0 OR strpos(lower(n.name),lower($2))>0)))
    AND ($4::int IS NULL OR greatest(p.direct_level,p.group_level)>=$4)
    AND pr.topics @> $5::text[]
    AND (NOT $6 OR (p.owner=$1 AND n.kind='user'))
    AND ($7::text IS NULL OR lower(p.owner)=lower($7))
    AND ($8::bigint[] IS NULL OR p.api_id=ANY($8))
    AND ($9::text[] IS NULL OR lower(p.owner||'/'||p.name)=ANY($9))
    AND (NOT $10 OR forge_merge_requests_available(p.id,$1))
    AND ($11::boolean IS NULL OR (pr.archived OR forge_group_archived(p.namespace_id))=$11)
    AND (NOT $12 OR pr.deletion_marked_at IS NOT NULL)
    AND (NOT $13 OR pr.deletion_marked_at IS NULL)
    AND ($14::date IS NULL OR (pr.deletion_marked_at AT TIME ZONE 'UTC')::date=$14)
    AND ($15::boolean IS NULL OR (NOT pr.archived AND NOT forge_group_archived(p.namespace_id)
        AND pr.deletion_marked_at IS NULL)=$15)
    AND ($16::text IS NULL OR p.visibility=$16)
    AND (NOT $17 OR forge_issues_available(p.id,$1))
