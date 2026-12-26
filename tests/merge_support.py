"""Shared controls for the merge policy scenarios."""
import shlex
import shutil
from urllib.parse import urlsplit

from playwright.sync_api import expect


def merge_tree_gate(root):
    """Pause one merge-tree computation for the armed pair of reviewed commits."""
    bindir = root / "wrappers"
    bindir.mkdir()
    armed, waiting, resume = (root / name for name in ("armed", "waiting", "resume"))
    wrapper = bindir / "git"
    arm, held, release = (shlex.quote(str(path)) for path in (armed, waiting, resume))
    wrapper.write_text(f"""#!/bin/sh
if [ "$3" = merge-tree ] && [ "$4" = --write-tree ] && [ -f {arm} ] &&
   [ "$(cat {arm})" = "$8 $9" ] && mv {arm} {held} 2>/dev/null; then
    for i in $(seq 1 450); do [ -f {release} ] && break; sleep .025; done
    [ -f {release} ] || exit 1
fi
exec {shlex.quote(shutil.which("git"))} "$@"
""")
    wrapper.chmod(0o700)
    return bindir, armed, waiting, resume


def submit_merge(page, url, head, *, squash, required=False, squash_message=None, merge_message=None):
    """Submit an immediate merge in the CE widget, keeping the source branch."""
    assert page.goto(url).status == 200
    widget = page.locator("#js-vue-mr-widget")
    button = widget.get_by_test_id("merge-button")
    expect(button).to_be_enabled(timeout=20000)
    remove = widget.locator("#remove-source-branch-input")
    if remove.is_checked():
        widget.locator('label[for="remove-source-branch-input"]').click()
    expect(remove).not_to_be_checked()

    checkbox = widget.locator('input[name="squash"]')
    if required:
        expect(checkbox).to_be_disabled()
        expect(checkbox).to_be_checked()
    else:
        expect(checkbox).to_be_enabled()
        expect(checkbox).not_to_be_checked()
        if squash:
            widget.get_by_text("Squash commits", exact=True).click()
            expect(checkbox).to_be_checked()
    if squash_message is not None or merge_message is not None:
        widget.get_by_text("Edit commit message", exact=True).click()
        if squash_message is not None:
            widget.get_by_label("Squash commit message", exact=True).fill(squash_message)
        if merge_message is not None:
            widget.get_by_label("Merge commit message", exact=True).fill(merge_message)

    action = urlsplit(url).path + "/merge"
    with page.expect_response(lambda response: response.request.method == "POST"
                              and urlsplit(response.url).path == action) as submitted:
        button.click()
    response = submitted.value
    assert response.status == 200 and response.json()["status"] == "success"
    payload = response.request.post_data_json
    assert payload["sha"] == head and payload["squash"] is squash
    assert payload["should_remove_source_branch"] is False
    for key, message in (("squash_commit_message", squash_message), ("commit_message", merge_message)):
        if message is None:
            assert key not in payload
        else:
            assert payload[key] == message
    assert page.reload().status == 200
    expect(page.get_by_test_id("merged-status-content")).to_be_visible(timeout=20000)
