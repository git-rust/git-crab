"""Use Chromium's CTAP2 virtual authenticator for an discoverable WebAuthn credential."""
import os
from pathlib import Path
import secrets
import socket
import subprocess
import tempfile

from playwright.sync_api import expect, sync_playwright

import smoke


def exercise(root,env):
    with smoke.cluster(root,env) as dsn:
        env |= {"DATABASE_URL":dsn}
        token = smoke.run(smoke.BINARY,"create-user","alice",env=env).stdout.decode().strip()
        password=secrets.token_urlsafe(24)
        subprocess.run([smoke.BINARY,"set-password","alice"],env=env,input=password+"\n",text=True,check=True,capture_output=True)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1",0))
            port=sock.getsockname()[1]
        base=f"http://localhost:{port}"
        logfile=root/"passkeys.log"
        with smoke.process([smoke.BINARY,"serve","--listen",f"127.0.0.1:{port}","--public-url",base,"--repos",str(root/"repos")],env,logfile) as app, sync_playwright() as driver:
            smoke.wait_for(lambda: f"Listening on 127.0.0.1:{port}" in logfile.read_text(),app,logfile)
            browser=driver.chromium.launch(executable_path=env["CHROMIUM"])
            ctx=browser.new_context()
            page=ctx.new_page()
            cdp=ctx.new_cdp_session(page)
            cdp.send("WebAuthn.enable")
            device=cdp.send("WebAuthn.addVirtualAuthenticator",{"options":{
                "protocol":"ctap2","transport":"internal","hasResidentKey":True,
                "hasUserVerification":True,"isUserVerified":True,"automaticPresenceSimulation":True}})
            def login(secret):
                page.goto(base+"/users/sign_in")
                page.get_by_test_id("username-field").fill("alice")
                page.get_by_test_id("password-field").fill(secret)
                page.get_by_test_id("sign-in-button").click();page.wait_for_url(base+"/")

            manage = "/-/profile/two_factor_auth"

            def enroll(name):
                page.get_by_text("Add passkey").click()
                expect(page.get_by_test_id("passkey-registration-success")).to_be_visible()
                page.get_by_test_id("device-name-input").fill(name)
                page.get_by_test_id("current-password-input").fill(password)
                page.get_by_role("button",name="Add passkey").click()
                page.wait_for_url(base+manage)
                expect(page.get_by_role("cell",name=name)).to_be_visible()

            login(password)
            page.get_by_test_id("user-menu-toggle").click()
            page.get_by_test_id("edit-profile-link").click()
            page.get_by_role("button", name="Access", exact=True).click()
            page.get_by_role("link", name="Password and authentication", exact=True).click()
            expect(page.get_by_role("heading", name="Manage authentication")).to_be_visible()
            expect(page.get_by_text("No passkeys added.")).to_be_visible()
            enroll("Chromium test device")
            keys=cdp.send("WebAuthn.getCredentials",device)["credentials"]
            assert len(keys)==1 and keys[0]["isResidentCredential"]
            old_cookies=ctx.cookies()
            ctx.clear_cookies()
            page.goto(base+"/users/sign_in")
            assert "forge_login_form" in {entry["name"] for entry in ctx.cookies()}
            page.get_by_role("checkbox", name="Remember me").press("Space")
            expect(page.get_by_role("checkbox", name="Remember me")).to_be_checked()
            page.get_by_test_id("passkey-login-button").click()
            page.wait_for_url(base+"/")
            assert ctx.request.get(base+"/api/v4/user").json()["username"]=="alice"
            cookie_names = {entry["name"] for entry in ctx.cookies()}
            assert "forge_session" in cookie_names and "forge_login_form" not in cookie_names, cookie_names
            assert ctx.request.post(base+"/users/passkeys/sign_in",form={"remember_me":"0"},headers={"Origin":"https://different.example"}).status==403
            page.goto(base+manage)
            page.get_by_role("button",name="Disable passkey sign-in").click()
            page.get_by_label("Current password").fill(password)
            page.get_by_test_id("2fa-action-primary").click()
            expect(page.get_by_text("No passkeys added.")).to_be_visible()
            assert ctx.request.get(base+"/api/v4/user").status==200
            other=browser.new_context()
            other.add_cookies(old_cookies)
            assert other.request.get(base+"/api/v4/user").status==401
            other.close()
            ctx.clear_cookies()
            page.goto(base+"/users/sign_in")
            page.get_by_test_id("passkey-login-button").click()
            page.get_by_text("Passkey verification could not be completed",exact=False).wait_for()
            assert ctx.request.get(base+"/api/v4/user").status==401

            cdp.send("WebAuthn.clearCredentials", device)
            ctx.clear_cookies()
            login(password)
            page.goto(base+manage)
            enroll("API removal test device")
            page.get_by_role("button",name="Disable passkey sign-in").click()
            action = page.get_by_role("dialog").locator('form[action^="/-/profile/passkeys/"]').get_attribute("action")
            page.get_by_role("button",name="Cancel",exact=True).click()
            live_cookie = next(c["value"] for c in ctx.cookies() if c["name"] == "forge_session")
            stale_cookie = next(c["value"] for c in old_cookies if c["name"] == "forge_session")
            replacement = smoke.run(smoke.BINARY,"rotate-token","alice",env=env).stdout.decode().strip()
            api = driver.request.new_context()
            try:
                def remove(credential, cookie, current_password):
                    return api.post(base+action, form={"current_password": current_password}, max_redirects=0,
                                    headers={"Origin": base, "Authorization": smoke.auth("alice", credential),
                                             "Cookie": "forge_session="+cookie})

                delete_status = remove(token, live_cookie, password).status
                assert delete_status == 401, delete_status
                delete_status = remove(replacement, stale_cookie, "wrong password").status
                assert delete_status == 422, delete_status
                page.reload()
                expect(page.get_by_role("cell",name="API removal test device")).to_be_visible()
                removed = remove(replacement, stale_cookie, password)
                assert removed.status == 303 and removed.headers["location"] == manage
                assert ctx.request.get(base+"/api/v4/user").status == 401
            finally:
                api.dispose()
            browser.close()
    print("PASS: real CTAP2 registration, discoverable user-verified sign-in, origin enforcement, credential precedence and session invalidation")


if __name__=="__main__":
    with tempfile.TemporaryDirectory(prefix="forge-webauthn-") as folder:exercise(Path(folder),os.environ.copy())
