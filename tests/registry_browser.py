"""CE's registry explorer lists the current project's images and signed provider tags."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import tempfile
import threading
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

import smoke
from work_item_session import password, sign_in


class Registry(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if not self.headers.get("Authorization", "").startswith("Bearer "):
            self.send_error(401)
            return
        if urlsplit(self.path).path != "/v2/owner/images/runner/tags/list":
            self.send_error(404)
            return
        data = json.dumps({"name": "owner/images/runner", "tags": ["stable", "staging"]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def exercise(root, registry):
    key, cert = root / "key.pem", root / "cert.pem"
    smoke.run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
              "-keyout", key, "-out", cert, "-subj", "/CN=registry.local")
    env = os.environ | {
        "FORGE_REGISTRY_KEY_FILE": str(key),
        "FORGE_REGISTRY_CERT_FILE": str(cert),
        "FORGE_REGISTRY_ISSUER": "test-registry",
        "FORGE_REGISTRY_PUBLIC_URL": "https://registry.local",
        "FORGE_REGISTRY_API_URL": f"http://127.0.0.1:{registry.server_port}",
    }
    with smoke.cluster(root, env) as db:
        env["DATABASE_URL"] = db
        def create(name):
            token = smoke.run(smoke.BINARY, "create-user", name, env=env).stdout.decode().strip()
            return smoke.auth(name, token)

        owner, outsider = create("owner"), create("outsider")
        with smoke.application(root, env) as base, sync_playwright() as driver:
            code, raw = smoke.api(base, "/api/v4/projects", owner, "POST",
                                  {"name": "images", "initialize_with_readme": True})
            assert code == 201
            project = json.loads(raw)["id"]
            site = "/owner/images/container_registry"
            assert smoke.api(base, site, outsider)[0] == 404
            browser = driver.chromium.launch(executable_path=env.get("CHROMIUM", "/usr/bin/chromium"))
            try:
                page = browser.new_page(locale="en-US")
                sign_in(page, base, "owner", password(env, "owner"))
                page.goto(base + "/owner/images")
                sidebar = page.get_by_test_id("super-sidebar")
                sidebar.get_by_role("button", name="Deploy").click()
                sidebar.get_by_role("link", name="Container registry").click()
                expect(page).to_have_url(base + site)
                expect(page.get_by_label("Docker login command")).to_have_value("docker login registry.local")
                image = smoke.run("psql", db, "-Atq", "-c",
                    "INSERT INTO container_registry_repositories(project_id,name) "
                    f"SELECT storage_id,'runner' FROM projects WHERE id={project} RETURNING id",
                    env=env).stdout.decode().strip()
                assert image.isdigit()
                assert smoke.api(base, site + "/" + image, outsider)[0] == 404
                page.reload()
                expect(page.get_by_test_id("tags-count")).to_contain_text("2")
                page.get_by_test_id("details-link").filter(has_text="runner").click()
                expect(page).to_have_url(base + site + "/" + image)
                page.reload()
                for tag in ("stable", "staging"):
                    expect(page.get_by_test_id("name").filter(has_text=tag)).to_be_visible()
            finally:
                browser.close()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="forge-registry-") as tmp, ThreadingHTTPServer(("127.0.0.1", 0), Registry) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            exercise(Path(tmp), server)
        finally:
            server.shutdown()
            thread.join()
    print("PASS container registry visibility, listing, repository links and provider tags")
