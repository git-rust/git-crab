# Read Compose's interpolated environment on stdin. Never echo it.
BEGIN { FS = "=" }
$1 == "DEPLOY_SSH_PORT" { admin = $2 }
$1 == "GITCRAB_SSH_PORT" { local_port = $2 }
$1 == "GITCRAB_SSH_PUBLIC_PORT" { public_port = $2 }
function valid(port) {
    return port ~ /^[1-9][0-9]*$/ && port + 0 <= 65535
}
END {
    if (public_port == "") public_port = local_port
    if (!valid(admin) || !valid(local_port) || !valid(public_port) ||
        admin == local_port || admin == public_port) {
        print "Set valid Git SSH ports distinct from DEPLOY_SSH_PORT" > "/dev/stderr"
        exit 1
    }
}
