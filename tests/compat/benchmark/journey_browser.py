"""Shared UI observations. The child process imports the visual suite in isolation."""

from html.parser import HTMLParser
from urllib.parse import urldefrag, urljoin

STATES = {"mr": "merge requests/detail", "issue": "issues/detail", "file": "repository/text"}
SCHEDULE = {
    "merged": [("owner", "desktop"), ("developer", "mobile")],
    "reloaded": [("developer", "desktop")],
    "after_restart": [("developer", "desktop")],
    "after_revoked": [("owner", "mobile"), ("developer", "mobile")],
}


def selectors():
    return [
        f"{step}.{actor}.{page}.{view}"
        for step, roles in SCHEDULE.items()
        for actor, size in roles
        for page in STATES
        for view in views(step, actor, page)
    ]


def views(step, actor, page):
    if page == "mr" or (page == "issue" and actor == "developer"):
        return ("open", "reload")
    if page == "file" and step in ("merged", "after_revoked"):
        return ("open", "reload")
    return ("open",)


def title_link(links, expected, title):
    # A same-page title link may point to a fragment on that same resource.
    return any(urldefrag(url).url == expected and label.strip() == title for url, label in links)


def reference(links, base, path):
    return len(links) == 1 and links[0] in (
        base + path,
        base + path.replace("/work_items/", "/issues/"),
    )


class Description(HTMLParser):
    def __init__(self):
        super().__init__()
        self.depth = 0
        self.links = []
        self.text = []
        self.active = None
        self.in_textarea = False

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == "div" and (self.depth or values.get("data-testid") == "description-content"):
            self.depth += 1
        if not self.depth:
            return
        if tag == "textarea":
            self.in_textarea = True
        if tag == "a" and values.get("href"):
            self.active = (values["href"], [])

    def handle_endtag(self, tag):
        if tag == "div" and self.depth:
            self.depth -= 1
        if tag == "a" and self.active:
            self.links.append(self.active)
            self.active = None
        if tag == "textarea":
            self.in_textarea = False

    def handle_data(self, data):
        if self.depth and not self.in_textarea:
            self.text.append(data)
            if self.active:
                self.active[1].append(data)


def description(html, ref, base):
    parser = Description()
    parser.feed(html)
    parser.close()
    return (
        "Related to " + ref in "".join(parser.text),
        [urljoin(base, h) for h, t in parser.links if "".join(t).strip() == ref],
    )


def differences(row):
    allowed = row["authorized"]
    status = 200 if allowed else 404
    checks = dict(
        status=row["status"] == status,
        api=row["api"] == status,
        route=row["route"],
        errors=row["errors"] == 0,
    )
    if allowed:
        checks.update(content=row["content"], identity=row["identity"], asset=row["asset"])
        if "dom_reference" in row:
            checks.update(dom_reference=row["dom_reference"], ssr_reference=row["ssr_reference"])
    else:
        checks["private_content"] = row["private_content"] is False
    return sorted(k for k, ok in checks.items() if not ok)
