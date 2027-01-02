CREATE OR REPLACE FUNCTION public.forge_group_archived(group_id bigint) RETURNS boolean
LANGUAGE sql STABLE
AS $$
    SELECT EXISTS (
        SELECT FROM public.namespaces n
        CROSS JOIN unnest(n.traversal_ids) AS ancestor(id)
        WHERE n.id=group_id AND (
            SELECT s.archived FROM public.namespace_settings s WHERE s.namespace_id=ancestor.id
        ) IS NOT FALSE
    )
$$;
