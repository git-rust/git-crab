-- Read-only physical projections. Keep schema, relation, kind and local name separate.
BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL search_path = pg_catalog, public;
SET LOCAL timezone = 'UTC';
WITH namespaces AS (
  SELECT oid, nspname::text AS ns FROM pg_namespace
  WHERE nspname !~ '^pg_' AND nspname <> 'information_schema'
), relations AS MATERIALIZED (
  SELECT r.oid, n.ns, r.relname::text AS rel, r.relkind, r.relispartition, r.relpartbound
  FROM pg_class r JOIN namespaces n ON n.oid=r.relnamespace
  WHERE r.relkind IN ('r','p','f','v','m','S')
    AND NOT EXISTS (SELECT FROM pg_depend d WHERE d.classid='pg_class'::regclass
                    AND d.objid=r.oid AND d.deptype='e')
), inventory(kind,ns,rel,object,facts) AS (
  SELECT 'database'::text, ''::text, ''::text, ''::text, jsonb_build_object(
    'encoding',pg_encoding_to_char(encoding),'collation',datcollate,'ctype',datctype,
    'provider',datlocprovider,'version',current_setting('server_version_num'))
  FROM pg_database WHERE datname=current_database()
  UNION ALL
  SELECT 'extension', n.ns, '', e.extname, jsonb_build_object('version',e.extversion)
  FROM pg_extension e JOIN namespaces n ON n.oid=e.extnamespace
  UNION ALL
  SELECT 'table', ns, rel, '', jsonb_build_object('kind',relkind,'partition',relispartition,
    'key',pg_get_partkeydef(oid),'bound',pg_get_expr(relpartbound,oid),
    'parents',(SELECT jsonb_agg(i.inhparent::regclass::text ORDER BY i.inhseqno)
               FROM pg_inherits i WHERE i.inhrelid=r.oid))
  FROM relations r WHERE relkind IN ('r','p','f')
  UNION ALL
  SELECT 'view', ns, rel, '', jsonb_build_object('kind',relkind,'definition',pg_get_viewdef(oid))
  FROM relations WHERE relkind IN ('v','m')
  UNION ALL
  SELECT CASE WHEN r.relkind IN ('v','m') THEN 'view_column' ELSE 'column' END,
    r.ns, r.rel, a.attname, jsonb_build_object(
      'type',format_type(a.atttypid,a.atttypmod),'dimensions',a.attndims,'ordinal',a.attnum,
      'nullable',NOT a.attnotnull,'default',pg_get_expr(d.adbin,d.adrelid),
      'identity',a.attidentity,'generated',a.attgenerated,'collation',nullif(a.attcollation,0)::regcollation::text)
  FROM relations r JOIN pg_attribute a ON a.attrelid=r.oid
  LEFT JOIN pg_attrdef d ON d.adrelid=r.oid AND d.adnum=a.attnum
  WHERE r.relkind <> 'S' AND a.attnum>0 AND NOT a.attisdropped
  UNION ALL
  SELECT 'sequence', r.ns, r.rel, '', jsonb_build_object(
    'type',format_type(s.seqtypid,NULL),'start',s.seqstart,'step',s.seqincrement,
    'min',s.seqmin,'max',s.seqmax,'cache',s.seqcache,'cycle',s.seqcycle,
    'owned_by',d.refobjid::regclass::text||'.'||quote_ident(a.attname))
  FROM relations r JOIN pg_sequence s ON r.oid=s.seqrelid
  LEFT JOIN pg_depend d ON d.objid=s.seqrelid AND d.classid='pg_class'::regclass
    AND d.refclassid='pg_class'::regclass AND d.refobjsubid>0 AND d.deptype IN ('a','i')
  LEFT JOIN pg_attribute a ON a.attrelid=d.refobjid AND a.attnum=d.refobjsubid
  UNION ALL
  SELECT 'index',r.ns,r.rel,i.relname,jsonb_build_object('primary',x.indisprimary,'unique',x.indisunique,
    'valid',x.indisvalid,'definition',pg_get_indexdef(i.oid))
  FROM relations r JOIN pg_index x ON x.indrelid=r.oid JOIN pg_class i ON i.oid=x.indexrelid
  UNION ALL
  SELECT CASE WHEN c.contype='f' THEN 'foreign_key' ELSE 'constraint' END,r.ns,r.rel,c.conname,
    jsonb_build_object('type',c.contype,'validated',c.convalidated,'definition',pg_get_constraintdef(c.oid))
  FROM relations r JOIN pg_constraint c ON c.conrelid=r.oid
  UNION ALL
  SELECT 'trigger',r.ns,r.rel,t.tgname,jsonb_build_object('enabled',t.tgenabled,'definition',pg_get_triggerdef(t.oid))
  FROM relations r JOIN pg_trigger t ON t.tgrelid=r.oid WHERE NOT t.tgisinternal
  UNION ALL
  SELECT 'enum', n.ns, '', t.typname, jsonb_build_object('labels',
    (SELECT jsonb_agg(e.enumlabel ORDER BY e.enumsortorder) FROM pg_enum e WHERE e.enumtypid=t.oid))
  FROM pg_type t JOIN namespaces n ON n.oid=t.typnamespace WHERE t.typtype='e'
  UNION ALL
  SELECT 'domain', n.ns, '', t.typname, jsonb_build_object('base',format_type(t.typbasetype,t.typtypmod),
    'nullable',NOT t.typnotnull,'default',t.typdefault,'constraints',
    (SELECT jsonb_agg(pg_get_constraintdef(c.oid) ORDER BY c.conname) FROM pg_constraint c WHERE c.contypid=t.oid))
  FROM pg_type t JOIN namespaces n ON n.oid=t.typnamespace WHERE t.typtype='d'
  UNION ALL
  SELECT 'function',n.ns,'',p.proname||'('||pg_get_function_identity_arguments(p.oid)||')',
    jsonb_build_object('kind',p.prokind,'result',pg_get_function_result(p.oid),
      'definition_sha256',encode(sha256(convert_to(pg_get_functiondef(p.oid),'UTF8')),'hex'))
  FROM pg_proc p JOIN namespaces n ON n.oid=p.pronamespace WHERE p.prokind IN ('f','p')
    AND NOT EXISTS (SELECT FROM pg_depend d WHERE d.classid='pg_proc'::regclass AND d.objid=p.oid AND d.deptype='e')
)
SELECT jsonb_build_array(kind,ns,rel,object,facts) FROM inventory;
ROLLBACK;
