# Every source grant in the E8 checkpoint is permanent. A retry or restart
# must reject a missing expiry field or a future loss of access.
if type == "array" and all(.[]; has("expires_at") and .expires_at == null) then
    .[] | [$id, .username, .access_level] | @tsv
else
    error("Expected explicit null expires_at on every recovered project grant")
end
