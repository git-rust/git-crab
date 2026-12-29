#!/usr/bin/env bash
# Both event checks listen on loopback in the sender’s own network namespace.
receiver() {
    if [[ $E7_SIDE == ce ]]; then
        docker exec -u git "$E7_CE_CONTAINER" timeout 45 /opt/gitlab/embedded/bin/ruby -rwebrick -e '
            STDOUT.sync = true
            server = WEBrick::HTTPServer.new(BindAddress:"127.0.0.1",Port:39623,AccessLog:[])
            server.mount_proc("/issue") do |request, response|
                unless request.request_method == "POST" && request.path == "/issue"
                    response.status = 405
                    next
                end
                response.body = "OK"
                puts request.body
                server.shutdown
            end
            puts "ready"
            server.start'
    else
        timeout 45 node -e '
            const server = require("node:http").createServer((req, res) => {
                if (req.method !== "POST" || req.url !== "/issue") return res.writeHead(404).end();
                const chunks = [];
                req.on("data", chunk => chunks.push(chunk)).on("end", () => {
                    const data = Buffer.concat(chunks);
                    const env = process.env;
                    if (env.E8_PAIRED === "1" && env.E8_REPLAY !== "1") {
                        const name = req.headers["x-gitlab-event"];
                        const key = req.headers["idempotency-key"];
                        if (!["Push Hook","Issue Hook"].includes(name) || !key || req.headers["webhook-id"] !== key) {
                            res.writeHead(400).end();
                            return server.close();
                        }
                        const kind = name === "Push Hook" ? "push" : "issue";
                        const digest = require("node:crypto").createHash("sha256").update(data).digest("hex");
                        require("node:fs").writeFileSync(env.E7_ROOT + "/" + kind + ".wire",
                            JSON.stringify({source_id:key,payload_sha256:digest}), {flag:"wx",mode:0o600});
                    }
                    console.log(data.toString("utf8"));
                    res.end("OK");
                    server.close();
                });
            });
            server.listen(39623,"127.0.0.1", () => console.log("ready"))'
    fi
}
receiver > "$E7_ROOT/receipt" 2> "$E7_ROOT/sink.log" &
listener=$!
for _ in {1..100}; do
    kill -0 "$listener"
    if grep -q '^ready$' "$E7_ROOT/receipt"; then break; fi
    sleep 0.1
done
grep -q '^ready$' "$E7_ROOT/receipt"
