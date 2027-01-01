"""One local, disposable GitLab QA target per attempt."""
from contextlib import contextmanager, ExitStack
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import sys
import tempfile
import threading

if __package__:
    from . import services as integrations
else:
    import services as integrations

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "deploy"))
import ce_lab
import ce_native_qa as native


# The non-cluster moves use the two local Gitaly paths from gitlab-qa's RepositoryStorage.
REPOSITORY_STORAGE = """
require 'securerandom'
gitlab_rails['repositories_storages'] = {
  'default' => { 'gitaly_address' => 'tcp://127.0.0.1:8075' },
  'secondary' => { 'gitaly_address' => 'tcp://127.0.0.1:8075' }
}
gitlab_rails['gitaly_token'] = SecureRandom.hex(32)
gitaly['enable'] = true
gitaly['configuration'] = {
  auth: { token: gitlab_rails['gitaly_token'] },
  listen_addr: '127.0.0.1:8075',
  storage: [
    { name: 'default', path: '/var/opt/gitlab/git-data/gitaly/repositories' },
    { name: 'secondary', path: '/var/opt/gitlab/git-data/secondary/repositories' }
  ]
}
"""


@contextmanager
def gitcrab(work, binary, env, password):
    ce_lab.require(binary.is_file() and os.access(binary, os.X_OK))
    ce_lab.require(re.search(r"\b16\.", ce_lab.run("postgres", "--version")))
    with native.smoke.cluster(work, env) as database:
        env["DATABASE_URL"] = database

        def account(name, secret):
            token = ce_lab.run(binary, "create-user", name, env=env).strip()
            ce_lab.run(binary, "set-password", name, data=(secret + "\n").encode(), env=env)
            ce_lab.run(binary, "set-primary-email", name, name + "@example.invalid", env=env)
            ce_lab.run(binary, "set-commit-email", name, "primary", env=env)
            return token

        admin = account("qaadmin", password)
        ce_lab.run(binary, "grant-instance-admin", "qaadmin", env=env)
        peer_password = secrets.token_hex(32) + "Qa!"
        peer = account("rollbackpeer", peer_password)
        with native.smoke.application(work, env, binary=binary) as url:
            yield dict(FORGE_TEST_CE_URL=url, QA_TOKEN=admin, QA_PEER_USERNAME="rollbackpeer",
                       QA_PEER_PASSWORD=peer_password, QA_PEER_TOKEN=peer)


@contextmanager
def disposable_ce(**options):
    # The original standalone lab changes its process environment, directory and umask.
    cwd, mask = Path.cwd(), os.umask(0o077)
    try:
        with native.isolated(os.environ.copy()), ce_lab.disposable(**options) as instance:
            yield instance
    finally:
        os.umask(mask)
        os.chdir(cwd)


def create_admin(private, password):
    url, bootstrap = private["FORGE_TEST_CE_URL"], private["QA_TOKEN"]
    ce_lab.require(native.paired.loopback_origin(url))
    status, user = native.api(url, bootstrap, "/users", "POST", {
        "username": "qaadmin", "name": "QA administrator", "email": "qaadmin@example.invalid",
        "password": password, "admin": True, "skip_confirmation": True,
    })
    ce_lab.require(status == 201 and user["username"] == "qaadmin" and user["is_admin"] is True)
    return user["id"]


def ce_admin(private, password, runner):
    user_id = create_admin(private, password)
    url, bootstrap = private["FORGE_TEST_CE_URL"], private["QA_TOKEN"]
    scopes = ["api", "create_runner", "manage_runner"] if runner else ["api"]
    status, token = native.api(url, bootstrap, f"/users/{user_id}/personal_access_tokens",
                               "POST", {"name": "Disposable admin", "scopes": scopes})
    ce_lab.require(status == 201 and token["token"] and token["token"] != bootstrap)
    return token["token"]


def bridge_address(cid):
    container, = json.loads(ce_lab.run("docker", "inspect", cid))
    network, = container["NetworkSettings"]["Networks"].values()
    return integrations.private_ip(network["IPAddress"])


def import_source(stack, network, env):
    ce_lab.require(network)
    private, cid = stack.enter_context(disposable_ce(ce_network=network, with_container=True))
    create_admin(private, env["GITLAB_ADMIN_PASSWORD"])
    # GitLab's group migration context uses the same admin API token on both instances.
    ce_lab.run("docker", "exec", "-i", cid, "gitlab-rails", "runner", """
abort if Project.exists?
user = User.find_by_username!('qaadmin')
token = user.personal_access_tokens.build(name: 'Disposable import', scopes: [:api], expires_at: Date.current + 2.days)
token.set_token(STDIN.read)
token.save!
""", data=env["GITLAB_QA_ADMIN_ACCESS_TOKEN"].encode(), timeout=240)
    status, user = native.api(private["FORGE_TEST_CE_URL"], env["GITLAB_QA_ADMIN_ACCESS_TOKEN"], "/user")
    ce_lab.require(status == 200 and user["username"] == "qaadmin" and user["is_admin"] is True)
    address = bridge_address(cid)
    env["QA_IMPORT_SOURCE_URL"] = f"http://{address}:8080"
    for key in ("no_proxy", "NO_PROXY"):
        env[key] += "," + address


def metrics(stack, cid):
    address = bridge_address(cid)
    for port in (8082, 8083):
        relay = stack.enter_context(ce_lab.Lab(("127.0.0.1", port), ce_lab.Relay))
        relay.target = (address, port)
        threading.Thread(target=relay.serve_forever, daemon=True).start()
        stack.callback(relay.shutdown)


def isolate_webhook_driver(work: Path, env: dict, driver: Path) -> None:
    # Ruby needs the Smocker resolver, but ChromeDriver and Chrome inherit Ruby's environment.
    ce_lab.require(driver.is_absolute() and driver.name == "chromedriver"
                   and driver.is_file() and os.access(driver, os.X_OK))
    directory = work / "webdriver"
    directory.mkdir(mode=0o700)
    launcher = directory / "chromedriver"
    launcher.write_text("#!/bin/sh\nunset LD_PRELOAD NSS_WRAPPER_HOSTS\n"
                        f'exec {shlex.quote(str(driver))} "$@"\n')
    launcher.chmod(0o700)
    env["PATH"] = str(directory) + os.pathsep + env["PATH"]


@contextmanager
def lab(root: Path, target: str, profile: str, browser: str, *, services=()):
    ce_lab.require(target in {"gitlab", "gitcrab"} and browser in {"chrome", "firefox"})
    storage = profile == "repository_storage"
    ce_lab.require(not storage or target == "gitlab")
    root = root.resolve()
    binary = Path(os.environ.get("FORGE_BIN", ROOT / "target/debug/forge-server")).resolve()
    runner = "runner" in services or "privileged_runner" in services
    with tempfile.TemporaryDirectory(prefix="gitlab-e2e-", dir="/tmp") as directory:
        work = Path(directory)
        env = native.environment(work, root, binary)
        env.update(PATH=os.pathsep.join([str(root / "ruby/bin"), str(root), env["PATH"]]),
                   QA_BROWSER=browser, QA_NO_ADMIN_ENV="false",
                   BUNDLE_GEMFILE=str(root / "source/qa/Gemfile"),
                   GIT_CONFIG_GLOBAL=str(work / ".gitconfig"))
        if browser == "chrome":
            driver = root / "chromedriver"
            if driver.is_symlink():
                driver = driver.readlink()
            ce_lab.require(driver.is_absolute() and driver.name == "chromedriver")
            chrome = driver.with_name("chrome")
            if os.environ.get("GITHUB_ACTIONS") == "true":
                ce_lab.require(driver == Path(os.environ["RUNNER_TEMP"]) / "qa-browser/bin/chromedriver")
            elif not os.access(chrome, os.X_OK):
                local = shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("chromium-browser")
                ce_lab.require(local)
                chrome = Path(local)
            ce_lab.require(chrome.is_file() and os.access(chrome, os.X_OK))
            env.update(SE_BROWSER_PATH=str(chrome), CHROME_BIN=str(chrome),
                       PATH=os.pathsep.join([str(root / "ruby/bin"), str(driver.parent), str(root), os.environ["PATH"]]))
        keys = ("GITHUB_EVENT_NAME", "GITHUB_REF", "GITHUB_REPOSITORY", "RUNNER_ENVIRONMENT",
                "GITLAB_E2E_TRUSTED_RUNNER")
        host = {key: os.environ[key] for key in keys if key in os.environ}
        host["DOCKER_HOST"] = "unix:///var/run/docker.sock"
        with native.isolated(env | host), ExitStack() as stack:
            # tempfile caches its first TMPDIR lookup across attempts, even after the lab is removed.
            stack.callback(setattr, tempfile, "tempdir", tempfile.tempdir)
            tempfile.tempdir = directory
            env.update(ce_lab.qa_browser(root))
            config = stack.enter_context(integrations.services(work, target, profile))
            network = config["ce_network"]
            password = secrets.token_hex(32) + "Qa!"
            if target == "gitlab":
                ce_config = config["ce_config"]
                if storage:
                    ce_config += REPOSITORY_STORAGE
                    env.update(QA_GITALY_NON_CLUSTER_STORAGE="default",
                               QA_ADDITIONAL_REPOSITORY_STORAGE="secondary", DOCKER_HOST=host["DOCKER_HOST"])
                private, cid = stack.enter_context(disposable_ce(
                    peer=True, with_container=True, ce_network=network, ce_config=ce_config, repository_storage=storage
                ))
                admin = ce_admin(private, password, runner)
                if profile == "metrics":
                    metrics(stack, cid)
            else:
                private = stack.enter_context(gitcrab(work, binary, env | config["forge_env"], password))
                admin = private["QA_TOKEN"]
            url, account, group = native.ce_sandbox(private)
            ce_lab.require(admin and admin != account["GITLAB_QA_ACCESS_TOKEN"])
            env.update(config["qa_env"])
            if profile == "webhooks" and browser == "chrome":
                isolate_webhook_driver(work, env, driver)
            env.update(account, QA_GITLAB_URL=url, GITLAB_SANDBOX_NAME=group,
                       GITLAB_ADMIN_USERNAME="qaadmin", GITLAB_ADMIN_PASSWORD=password,
                       GITLAB_QA_ADMIN_ACCESS_TOKEN=admin)
            if profile == "migrations":
                import_source(stack, network, env)
            if runner:
                env.update(stack.enter_context(integrations.runner(work, target, profile, url, admin,
                                                                    network=network)))
            yield url, env
