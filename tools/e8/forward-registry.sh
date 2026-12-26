#!/usr/bin/env bash
# Restore generic packages and OCI from the same fenced CE database and storage.
set -euo pipefail
umask 077
case ${1:-} in
    checkpoint-verify|checkpoint-restore|checkpoint-client)
        action=${1#checkpoint-}
        shift
        exec python3 "$(dirname "$0")/registry_checkpoint.py" "$action" "$@"
        ;;
esac
source "$(dirname "$0")/registry-conversion.sh"
registry_target forge "${E8_FORGE_REGISTRY_PORT:-18568}" "$E8_URL" "$E8_OUTPUT/registries"
case "$1" in
    start) registry_start_restored; exit ;;
    stop) registry_stop; exit ;;
    verify) registry_verify "$E8_OUTPUT/credentials.json" "$(cat "$root/project")"; exit ;;
    import) ;;
    *) exit 2 ;;
esac
id=$(jq -er '.projects.registry' "$E8_MANIFEST")
owner=$(jq -er '.owner.username' "$E7_CE_CREDS")
name=$E7_LABEL-registry
[[ $id =~ ^[1-9][0-9]*$ && $owner =~ ^[a-zA-Z0-9_-]+$ && $E7_LABEL =~ ^e7[a-f0-9]{8}$ ]]
sql=(psql -XqAt -v ON_ERROR_STOP=1)
ce=("${sql[@]}" "$E8_SOURCE")
work=$(mktemp -d "$root/export.XXXXXXXX")
mkdir "$work/files" "$work/project"
"${ce[@]}" -c "SELECT json_build_object('id',p.id,'project_id',p.project_id,
    'name',p.name,'version',p.version,'creator_id',p.creator_id,'created_at',p.created_at,
    'package_type',CASE WHEN p.package_type=7 THEN 'generic' END,
    'status',CASE WHEN p.status=0 THEN 'default' END,'last_downloaded_at',p.last_downloaded_at,
    'files',json_build_array(json_build_object('id',CASE WHEN f.status=0 AND f.file_store=1 THEN f.id END,
      'package_id',f.package_id,
      'path',f.file_name,'file_name',f.file,'size',f.size,'created_at',f.created_at,
      'file_sha256',convert_from(f.file_sha256,'UTF8'),'file_sha1',convert_from(f.file_sha1,'UTF8'),
      'file_md5',convert_from(f.file_md5,'UTF8'))))
    FROM packages_packages p LEFT JOIN packages_package_files f
      ON p.id=f.package_id AND p.project_id=f.project_id
    WHERE p.project_id=$id ORDER BY p.id" > "$work/packages"
jq -es 'length>0 and all(.[]; .name=="demo" and .package_type=="generic" and .status=="default"
  and .files[0].file_name=="payload.bin" and .files[0].size==65536
  and (.files[0].file_sha256|test("^[a-f0-9]{64}$"))
  and .files[0].path=="payload.bin" and (.files[0].id|type)=="number"
  and (.version|test("^[0-9]+[.][0-9]+[.][0-9]+$")))' "$work/packages" >/dev/null
jq -r '[.version,.files[0].file_sha256]|@tsv' "$work/packages" | LC_ALL=C sort > "$work/files.tsv"
cut -f1 "$work/files.tsv" > "$root/versions"
hash=$(printf %s "$id" | sha256sum | cut -d' ' -f1)
prefix=gitlab-rails/shared/packages/${hash:0:2}/${hash:2:2}/$hash/packages
tar -xf "$E8_CHECKPOINT/ce.tar" -C "$work" --no-same-owner "$prefix"
while read -r pkg file; do
    mv "$work/$prefix/$pkg/files/$file/payload.bin" "$work/files/$file.bin"
done < <(jq -r '[.id,.files[0].id]|@tsv' "$work/packages")
[[ $(find "$work/files" -type f -size 65536c | wc -l) == $(wc -l < "$work/packages") ]]
(cd "$work/files" && jq -r '.files[0] | .file_sha256+"  "+(.id|tostring)+".bin"' ../packages | sha256sum --quiet -c -)
"${ce[@]}" -c "SELECT jsonb_build_object('id',id,'name',CASE WHEN status IS NULL THEN name END,'project_id',project_id,
    'created_at',created_at AT TIME ZONE 'UTC') FROM container_repositories WHERE project_id=$id" > "$work/repos"
jq -se 'length==1 and .[0].name==""' "$work/repos" >/dev/null
registry_stage "$E8_CHECKPOINT/ce-registry.tar" "$owner/$name" forge-e8
target=(--owner "$owner" --name "$name" --source-project "$id")
"$FORGE_BIN" import-project-policies "${target[@]}" --source "$work/project" \
    --registry-repositories "$work/repos" > "$work/policy.json"
"$FORGE_BIN" import-generic-packages "${target[@]}" --source "$work/packages" --files "$work/files" \
    --users "$E8_OUTPUT/users.tsv" --source-instance "$E7_LABEL" > "$work/map.json"
"${sql[@]}" -F $'\t' -c "SELECT p.version,encode(sha256(f.data),'hex')
    FROM generic_packages p JOIN generic_package_files f ON p.id=f.package_id
    JOIN projects pr ON pr.id=p.project_id WHERE pr.api_id=$id AND pr.visibility='private'
    ORDER BY p.version COLLATE \"C\"" | cmp "$work/files.tsv" - >&2
cp "$work/files.tsv" "$root/files"
cp "$work/map.json" "$root/map.json"
echo "$id" > "$root/project"
cat > "$E8_OUTPUT/registry.env" <<CONFIG
export FORGE_REGISTRY_KEY_FILE=$service/issuer.key FORGE_REGISTRY_CERT_FILE=$service/issuer.crt
export FORGE_REGISTRY_ISSUER=forge-e8 FORGE_REGISTRY_PUBLIC_URL=$registry_url FORGE_REGISTRY_API_URL=$registry_url
CONFIG
jq -cn --argjson count "$(wc -l < "$root/tags")" --slurpfile policy "$work/policy.json" \
    '{packages:$count,tags:$count,registry:$policy[0].registry_repositories}'
