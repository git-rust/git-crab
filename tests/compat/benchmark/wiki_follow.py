"""T04/W06. Identity checks for a project wiki move. No paired verdicts."""

from urllib.parse import parse_qs, urlsplit

import ledger
import ui

PROJECT = "wikiowner/wiki-journey"
PREFIX = "/" + PROJECT + "/-/wikis/"
HOME, OLD, NEW, OTHER = "home", "Docs/Start-Here", "Guide/Install", "Other/Install"
LINK = "Руководство"
PHASES = ("original", "moved", "restarted")
WRONG = {"active", "response", "info", "api_slug", "identity"}


def marker(slug):
    if slug == HOME:
        return LINK
    return "wikifrozenmarker" if slug == OLD else "wikirevisedmarker"


def body(slug, moved):
    if slug == HOME:
        return f"# Project handbook\n\n[{LINK}]({NEW if moved else OLD})\n"
    return f"# Install\n\n{marker(slug)} — Установка\n"


def steps(phase):
    return ["home", "follow", "reload"] + ([] if phase == "original" else ["legacy", "decoy"])


def expected():
    return [
        f"{phase}.{size}.{step}" for phase in PHASES for size in ui.SIZES for step in steps(phase)
    ]


def failures(row, base, ids, size, step, moved):
    target = NEW if moved else OLD
    slug = HOME if step == "home" else target
    path = PREFIX + slug
    text = body(slug, moved)
    info = row.get("info", {})
    api = row.get("api", {})
    ident = api.get("wiki_page_meta_id")
    legacy = step == "legacy"

    def destination(url):
        if not legacy:
            return url == base + path
        parts = urlsplit(url)
        return url == base + path + "?" + parts.query and parse_qs(
            parts.query, keep_blank_values=True
        ) == {"redirected_from": [OLD]}

    redirects = row["redirects"]
    checks = {
        "status": row["status"] == 200,
        "active": destination(row["active"]),
        "response": destination(row["response"]),
        "redirect": (
            len(redirects) == 1
            and redirects[0][:2] == (base + PREFIX + OLD, 302)
            and destination(redirects[0][2])
            if legacy
            else not redirects
        ),
        "notice": not legacy or row.get("notice") is True,
        "old_api": not legacy or row.get("old_api_status") == 404,
        "page": row.get("page") == "projects:wikis:show" and row.get("entry") is True,
        "viewport": row.get("size") == list(ui.SIZES[size]),
        "info": info.get("persisted") is True
        and info.get("slug") == slug
        and info.get("content") == text
        and info.get("format") == "markdown"
        and info.get("container_full_path") == PROJECT
        and info.get("path") == path,
        "api": row.get("api_status") == 200
        and api.get("format") == "markdown"
        and api.get("content") == text,
        "api_slug": api.get("slug") == slug,
        "identity": type(ident) is int and ident == ids[slug],
        "content": marker(slug) in row.get("visible", ""),
        "link": slug != HOME or row.get("link") == base + PREFIX + target,
        "browser": row["errors"] == 0,
    }
    return [key for key, ok in checks.items() if not ok]


def rejected_decoy(row, failures, base, ids):
    ident = row.get("api", {}).get("wiki_page_meta_id")
    return (
        set(failures) == WRONG
        and type(ident) is int
        and ident == ids[OTHER]
        and row["active"] == row["response"] == base + PREFIX + OTHER
        and row["api"].get("slug") == row["info"].get("slug") == OTHER
    )


def differences(rows):
    ledger.require(
        [row["selector"] for row in rows] == expected(), "incomplete wiki browser journey"
    )
    return [row["selector"] for row in rows if row["failures"]]
