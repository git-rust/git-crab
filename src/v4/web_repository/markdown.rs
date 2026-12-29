mod references;

use self::references::References;
use crate::web::escape;
use crate::{
    App,
    access::{WebResult, internal, missing},
    lfs::pointers::pointer,
    repository::Repo,
    v4::{
        Project, archive::short_reference, files::lookup_blob, integrations::tracker,
        wiki::attachments,
    },
};
use axum::{
    Json,
    http::header,
    response::{IntoResponse, Response},
};
use percent_encoding::percent_decode_str;
use pulldown_cmark::{Event, LinkType, Options, Parser, Tag, TagEnd, html::push_html};
use regex::Regex;
use serde_json::json;
use std::{collections::HashMap, sync::LazyLock};
use url::{ParseError, Position, Url, form_urlencoded};

const MARKDOWN_LIMIT: u64 = 512 * 1024;
// Limit amplification when many short links share a deep document path.
const RESOLVED_LINKS_LIMIT: usize = 8 * 1024 * 1024;
/// The GFM syntax that CE renders on top of CommonMark. Task list checkboxes stay disabled
/// and without CE's classes, which would make its scripts offer to toggle them.
const EXTENSIONS: Options = Options::ENABLE_TABLES
    .union(Options::ENABLE_STRIKETHROUGH)
    .union(Options::ENABLE_TASKLISTS);

/// `wiki` is the wiki's path when the text belongs to a wiki page.
pub(in crate::v4) fn preview(text: &str, wiki: Option<&str>) -> WebResult<Json<serde_json::Value>> {
    crate::v4::issues::validate_text(text, 65536, false)?;
    Ok(Json(json!({
        "body": render_from(text, wiki.map(Uploads::Wiki), None),
        "references": {"users": [], "suggestions": [], "commands": ""}
    })))
}

pub(in crate::v4) fn supports_path(path: &str) -> bool {
    let extension = std::path::Path::new(path)
        .extension()
        .and_then(|value| value.to_str())
        .map(str::to_ascii_lowercase);
    matches!(
        extension.as_deref(),
        Some("md" | "markdown" | "mdown" | "mkd" | "mkdn" | "rmd")
    )
}

pub(in crate::v4) fn supports_size(size: u64) -> bool {
    (1..=MARKDOWN_LIMIT).contains(&size)
}

pub(in crate::v4) fn source(bytes: &[u8]) -> Option<&str> {
    if !supports_size(bytes.len() as u64) || bytes.contains(&0) || pointer(bytes).is_some() {
        return None;
    }
    std::str::from_utf8(bytes).ok()
}

pub(super) async fn load(repo: &Repo, commit: &str, path: &str) -> WebResult<Option<String>> {
    if !supports_path(path) {
        return Ok(None);
    }
    read_text(repo, commit, path, MARKDOWN_LIMIT).await
}

pub(super) async fn read_text(
    repo: &Repo,
    commit: &str,
    path: &str,
    limit: u64,
) -> WebResult<Option<String>> {
    let blob = lookup_blob(repo, commit, path).await?;
    let bytes = repo.read(&["cat-file", "blob", &blob.id], limit).await?;
    if bytes.is_empty() || bytes.contains(&0) || pointer(&bytes).is_some() {
        return Ok(None);
    }
    Ok(String::from_utf8(bytes).ok())
}

pub(in crate::v4) fn png_path(path: &str) -> bool {
    path.rsplit_once('.')
        .is_some_and(|(_, ext)| ext.eq_ignore_ascii_case("png"))
}

pub(in crate::v4) fn png_header(prefix: &[u8]) -> bool {
    prefix.starts_with(b"\x89PNG\r\n\x1a\n")
}

pub(super) async fn page(
    repo: &Repo,
    commit: &str,
    path: &str,
    project: i64,
    links: &RepositoryLinks<'_>,
) -> WebResult<Response> {
    let html = if png_path(path) {
        let entry = lookup_blob(repo, commit, path).await?;
        if !png_header(&repo.blob_prefix(&entry.id, 8).await?) {
            return Err(missing());
        }
        let raw = links
            .resolve(links.document.path(), true)
            .ok_or_else(missing)?;
        let alt = path.rsplit('/').next().unwrap_or(path);
        format!(
            r#"<div class="file-content image_file"><img src="{}" alt="{}"></div>"#,
            escape(&raw),
            escape(alt)
        )
    } else if crate::v4::project_summary::plain_readme(path) {
        // CE PreviewIndex requests viewer=rich for every README, including
        // text files. Preserve whitespace without interpreting Markdown or HTML.
        let text = read_text(repo, commit, path, MARKDOWN_LIMIT)
            .await?
            .ok_or_else(missing)?;
        format!(
            r#"<div class="file-content"><pre>{}</pre></div>"#,
            escape(&text)
        )
    } else {
        let text = load(repo, commit, path).await?.ok_or_else(missing)?;
        // CE projects/blob/viewers/_markup supplies this wrapper for the blob
        // and repository README. Work-item descriptions own their own .md root.
        format!(
            r#"<div class="file-content js-markup-content md">{}</div>"#,
            render_document(
                &text,
                Some(Uploads::Project(project)),
                References::default(),
                Some(links)
            )
        )
    };
    Ok((
        [
            (header::CACHE_CONTROL, "no-store"),
            (header::X_CONTENT_TYPE_OPTIONS, "nosniff"),
        ],
        Json(json!({"html": html})),
    )
        .into_response())
}

fn safe_destination(value: &str) -> bool {
    if value.trim() != value
        || value.starts_with("//")
        || value.contains('\\')
        || value.chars().any(char::is_control)
    {
        return false;
    }
    match Url::parse(value) {
        Ok(url) => matches!(url.scheme(), "http" | "https" | "mailto"),
        Err(ParseError::RelativeUrlWithoutBase) => true,
        Err(_) => false,
    }
}

/// Resolves relative links of a repository document to the revision it is shown at.
pub(super) struct RepositoryLinks<'a> {
    /// The document's URL if the repository root were the root of the site, so `..` stops there.
    document: Url,
    blob: String,
    raw: String,
    ref_type: Option<&'a str>,
}

impl<'a> RepositoryLinks<'a> {
    pub(super) fn new(
        repo: &Repo,
        reference: &str,
        ref_type: Option<&'a str>,
        path: &str,
    ) -> WebResult<Self> {
        let project = repo
            .project_url
            .as_ref()
            .ok_or_else(|| internal("missing repository URL"))?;
        let root = |kind| -> WebResult<String> {
            let mut url = project.clone();
            url.path_segments_mut()
                .map_err(|_| internal("invalid repository URL"))?
                .extend(["-", kind])
                .extend(short_reference(reference).split('/'));
            Ok(url.path().to_owned())
        };
        let mut document = project.clone();
        document
            .path_segments_mut()
            .map_err(|_| internal("invalid repository URL"))?
            .clear()
            .extend(path.split('/'));
        Ok(Self {
            document,
            blob: root("blob")?,
            raw: root("raw")?,
            // Without it a longer tag or branch name could claim the start of a linked path.
            ref_type: ref_type.or_else(|| super::reference_type(reference)),
        })
    }

    /// Directories also get a blob URL, which redirects to the tree.
    fn resolve(&self, destination: &str, image: bool) -> Option<String> {
        if destination.is_empty()
            || destination.starts_with(['#', '?'])
            || Url::parse(destination).is_ok()
        {
            return None;
        }
        let mut target = self.document.join(destination).ok()?;
        let query = target
            .query()
            .unwrap_or_default()
            .split('&')
            .filter(|pair| {
                form_urlencoded::parse(pair.as_bytes()).any(|(key, _)| key != "ref_type")
            })
            .map(str::to_owned)
            .chain(self.ref_type.map(|ref_type| format!("ref_type={ref_type}")))
            .collect::<Vec<_>>()
            .join("&");
        target.set_query((!query.is_empty()).then_some(&query));
        let root = if image { &self.raw } else { &self.blob };
        Some(format!("{root}{}", &target[Position::BeforePath..]))
    }
}

/// Stands in for the text of a heading that has no letters or digits.
const EMPTY_SLUG: &str = "heading";

/// Gives headings the ids and permalinks that CE's scripts and styles look for.
#[derive(Default)]
struct Headings {
    /// Slugs in use, with the last number appended to each.
    used: HashMap<String, usize>,
    /// Output position and text of the heading being read.
    open: Option<(usize, String)>,
}

impl Headings {
    /// Call before `event` is added to `output`.
    fn observe(&mut self, event: &Event<'_>, output: &mut Vec<Event<'_>>) {
        match event {
            Event::Start(Tag::Heading { .. }) => self.open = Some((output.len(), String::new())),
            Event::End(TagEnd::Heading(_)) => {
                let Some((start, text)) = self.open.take() else {
                    return;
                };
                let slug = self.slug(&text);
                if let Event::Start(Tag::Heading { id, .. }) = &mut output[start] {
                    *id = Some(format!("user-content-{slug}").into());
                }
                let label = escape(&text);
                // A slug has no characters that need escaping in an attribute.
                let permalink = format!(
                    r##"<a class="anchor" href="#{slug}" aria-label="Link to heading '{label}'"></a>"##
                );
                // CE's table of contents takes the first link of a heading.
                output.insert(start + 1, Event::InlineHtml(permalink.into()));
            }
            Event::Text(part) | Event::Code(part) => {
                if let Some((_, text)) = &mut self.open {
                    text.push_str(part);
                }
            }
            Event::SoftBreak | Event::HardBreak => {
                if let Some((_, text)) = &mut self.open {
                    text.push(' ');
                }
            }
            _ => {}
        }
    }

    /// GLFM keeps letters, marks, numbers, connectors, hyphens and spaces, and numbers repeats from 1.
    fn slug(&mut self, text: &str) -> String {
        static REJECTED: LazyLock<Regex> =
            LazyLock::new(|| Regex::new(r"[^\p{L}\p{M}\p{N}\p{Pc} -]").unwrap());
        let mut base = REJECTED
            .replace_all(&text.to_lowercase(), "")
            .replace(' ', "-");
        // An emoji can leave an invisible variation selector behind.
        if !base.contains(char::is_alphanumeric) {
            base = EMPTY_SLUG.to_owned();
        }
        let mut slug = base.clone();
        while self.used.contains_key(&slug) {
            let count = self.used.entry(base.clone()).or_default();
            *count += 1;
            slug = format!("{base}-{count}");
        }
        self.used.insert(slug.clone(), 0);
        slug
    }
}

/// Where the attachments of a document are served.
#[derive(Clone, Copy)]
enum Uploads<'a> {
    Project(i64),
    Wiki(&'a str),
}

impl Uploads<'_> {
    /// The editor stores relative upload URLs. Serve links via the project's ACL.
    fn resolve(self, destination: &str) -> Option<String> {
        match self {
            Self::Project(id) => {
                let (secret, name) = destination.strip_prefix("/uploads/")?.split_once('/')?;
                (secret.len() == 32
                    && secret.bytes().all(|c| c.is_ascii_hexdigit())
                    && !name.is_empty()
                    && !name.contains('/'))
                .then(|| format!("/-/project/{id}{destination}"))
            }
            Self::Wiki(base) => {
                let path = destination.split(['?', '#']).next()?;
                let path = percent_decode_str(path).decode_utf8().ok()?;
                attachments::is_path(&path).then(|| format!("{base}/{destination}"))
            }
        }
    }
}

pub(in crate::v4) fn render(source: &str) -> String {
    render_with_uploads(source, None)
}

pub(in crate::v4) fn render_with_uploads(source: &str, project: Option<i64>) -> String {
    render_tracked(source, project, None)
}

/// Renders a page of the wiki at `base`.
pub(in crate::v4) fn render_wiki(source: &str, base: &str) -> String {
    render_from(source, Some(Uploads::Wiki(base)), None)
}

pub(in crate::v4) async fn render_project_wiki(
    app: &App,
    actor: &str,
    project: &Project,
    source: &str,
    base: &str,
) -> WebResult<String> {
    let references = References {
        issues: references::visible_links(app, actor, project, source).await?,
        ..Default::default()
    };
    Ok(render_document(
        source,
        Some(Uploads::Wiki(base)),
        references,
        None,
    ))
}

pub(in crate::v4) fn render_tracked(
    source: &str,
    project: Option<i64>,
    tracker: Option<&tracker::Tracker>,
) -> String {
    render_from(source, project.map(Uploads::Project), tracker)
}

pub(super) async fn render_merge_request_description(
    app: &App,
    actor: &str,
    project: &Project,
    source: &str,
    tracker: Option<&tracker::Tracker>,
) -> WebResult<String> {
    let mut references = References {
        tracker,
        ..Default::default()
    };
    if tracker.is_none() {
        references.issues = references::visible_links(app, actor, project, source).await?;
    }
    Ok(render_document(source, None, references, None))
}

fn render_from(
    source: &str,
    uploads: Option<Uploads<'_>>,
    tracker: Option<&tracker::Tracker>,
) -> String {
    let references = References {
        tracker,
        ..Default::default()
    };
    render_document(source, uploads, references, None)
}

pub(in crate::v4) async fn render_gfm(
    app: &App,
    actor: &str,
    project: Option<&Project>,
    source: &str,
) -> WebResult<String> {
    let tracker = match project {
        Some(project) => tracker::load(app, project).await?,
        None => None,
    };
    let mut references = References {
        tracker: tracker.as_ref(),
        remaining_emoji: references::LIMIT,
        ..Default::default()
    };
    if let Some(project) = project
        && tracker.is_none()
    {
        references.issues = references::visible_links(app, actor, project, source).await?;
    }
    let uploads = project.map(|p| Uploads::Project(p.api_id));
    Ok(render_document(source, uploads, references, None))
}

fn render_document(
    source: &str,
    uploads: Option<Uploads<'_>>,
    mut references: References<'_>,
    links: Option<&RepositoryLinks<'_>>,
) -> String {
    let mut link_budget = RESOLVED_LINKS_LIMIT;
    let mut destinations = Vec::new();
    let mut code = false;
    let mut remaining = references::LIMIT;
    let mut rewrite = |mut event, image| match event {
        Event::Html(data) | Event::InlineHtml(data) => Some(Event::Text(data)),
        Event::Start(Tag::CodeBlock(_)) => {
            code = true;
            Some(event)
        }
        Event::End(TagEnd::CodeBlock) => {
            code = false;
            Some(event)
        }
        Event::Text(ref text) if !code && destinations.is_empty() => {
            if let Some(html) = references.render(text, &mut remaining) {
                Some(Event::InlineHtml(html.into()))
            } else {
                Some(event)
            }
        }
        Event::Start(
            Tag::Link {
                link_type,
                ref mut dest_url,
                ..
            }
            | Tag::Image {
                link_type,
                ref mut dest_url,
                ..
            },
        ) => {
            let safe = safe_destination(dest_url);
            if safe && let Some(url) = uploads.and_then(|uploads| uploads.resolve(dest_url)) {
                *dest_url = url.into();
            } else if safe
                && link_type != LinkType::Email
                && let Some(url) = links.and_then(|links| links.resolve(dest_url, image))
                && let Some(left) = link_budget.checked_sub(url.len())
            {
                link_budget = left;
                *dest_url = url.into();
            }
            destinations.push(safe);
            safe.then_some(event)
        }
        Event::End(TagEnd::Link | TagEnd::Image) => {
            destinations.pop().unwrap_or(false).then_some(event)
        }
        _ => Some(event),
    };
    let mut headings = Headings::default();
    let mut events = Vec::new();
    for event in Parser::new_ext(source, EXTENSIONS) {
        headings.observe(&event, &mut events);
        let image = matches!(event, Event::Start(Tag::Image { .. }));
        events.extend(rewrite(event, image));
    }
    let mut output = String::new();
    push_html(&mut output, events.into_iter());
    output
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn markdown_eligibility_excludes_unhandled_blob_content() {
        assert!(supports_path("docs/README.MD"));
        assert!(!supports_path("docs/README.txt"));
        assert_eq!(source(b"# README"), Some("# README"));
        assert_eq!(source(b""), None);
        assert_eq!(source(b"abc\0"), None);
        assert_eq!(source(&[0xff]), None);
        assert!(!supports_size(MARKDOWN_LIMIT + 1));
        let lfs = format!(
            "version https://git-lfs.github.com/spec/v1\noid sha256:{}\nsize 100\n",
            "a".repeat(64)
        );
        assert_eq!(source(lfs.as_bytes()), None);
    }

    #[test]
    fn renders_markdown_and_removes_unsafe_markup_and_destinations() {
        let output = render(
            "# Example\n\n```rust\nlet sum = 2 + 2;\n```\n\n\
             [guide](./guide.md) [site](https://example.test/) [bad](JaVaScRiPt&colon;alert%281%29)\n\n\
             ![bad image](data:image/svg+xml,bad) ![remote](//example.test/a.png)\n\n\
             <script>example()</script>\n\nA <img src=x onerror=example()> B",
        );
        assert!(
            output.contains(r##"<h1 id="user-content-example"><a class="anchor" href="#example""##)
        );
        assert!(output.contains("<pre><code class=\"language-rust\">let sum = 2 + 2;"));
        assert!(output.contains("href=\"./guide.md\""));
        assert!(output.contains("href=\"https://example.test/\""));
        assert!(output.contains("&lt;script&gt;"));
        assert!(output.contains("&lt;img"));
        assert_eq!(output.matches("href=").count(), 3);
        assert!(!output.contains("<img"));
    }

    #[test]
    fn renders_gfm_tables_task_lists_and_strikethrough() {
        let output = render(
            "| one | two |\n| --- | --- |\n| ~~old~~ | <img src=x> [bad](javascript:alert%281%29) |\n\n\
             - [x] done\n- [ ] open",
        );
        assert!(output.contains("<table><thead><tr><th>one</th><th>two</th></tr></thead>"));
        assert!(output.contains("<td><del>old</del></td>"));
        assert!(output.contains("&lt;img src=x&gt;"));
        assert!(!output.contains("href="));
        assert!(output.contains(r#"<input disabled="" type="checkbox" checked=""/>"#));
        assert!(output.contains("<input disabled=\"\" type=\"checkbox\"/>"));
    }

    #[test]
    fn gfm_emoji_expand_only_recognized_shortcodes_in_prose() {
        let references = References {
            remaining_emoji: 2,
            ..Default::default()
        };
        let html = render_document(
            ":party_popper: & <img> :unknown: foo:tada: :100:bar `:100:` [link](https://example.test/:tada:)\n\n\
             ```\n:tada:\n```\n\n**:100:** :tada:",
            None,
            references,
            None,
        );
        assert_eq!(html.matches("<gl-emoji ").count(), 2);
        assert!(html.contains(r#"data-name="tada""#));
        assert!(html.contains(r#"data-name="100""#));
        assert!(html.contains("&amp; &lt;img&gt; :unknown: foo:tada: :100:bar"));
        assert!(html.contains("<code>:100:</code>"));
        assert!(html.contains(r#"href="https://example.test/:tada:""#));
        assert!(html.contains("<pre><code>:tada:\n</code></pre>"));
        assert!(html.contains("</strong> :tada:"));
    }

    #[test]
    fn heading_slugs_follow_glfm_and_number_repeats() {
        let mut headings = Headings::default();
        for (text, slug) in [
            (
                "This heading has spaces in it",
                "this-heading-has-spaces-in-it",
            ),
            (
                "This heading has a :thumbsup: in it",
                "this-heading-has-a-thumbsup-in-it",
            ),
            ("한글: Быстрый СТАРТ", "한글-быстрый-старт"),
            (
                "This heading has spaces in it",
                "this-heading-has-spaces-in-it-1",
            ),
            (
                "This heading has spaces in it",
                "this-heading-has-spaces-in-it-2",
            ),
            (
                "Has 3.5 in it (and parentheses)",
                "has-35-in-it-and-parentheses",
            ),
            (
                "Has  multiple spaces and --- hyphens_and_underscores",
                "has--multiple-spaces-and-----hyphens_and_underscores",
            ),
            ("Foo 1", "foo-1"),
            ("Foo", "foo"),
            ("Foo", "foo-2"),
            ("Foo 1", "foo-1-1"),
            ("2026", "2026"),
            ("!?", "heading"),
            ("🚀", "heading-1"),
            ("🚀", "heading-2"),
            ("\u{2764}\u{fe0f}", "heading-3"),
            ("Heading", "heading-4"),
            ("Heading 1", "heading-1-1"),
        ] {
            assert_eq!(headings.slug(text), slug, "{text}");
        }
    }

    #[test]
    fn headings_carry_an_id_and_a_permalink_that_text_cannot_break_out_of() {
        assert_eq!(
            render("Set *up* `x`\nnow\n==="),
            "<h1 id=\"user-content-set-up-x-now\"><a class=\"anchor\" href=\"#set-up-x-now\" \
             aria-label=\"Link to heading 'Set up x now'\"></a>Set <em>up</em> <code>x</code>\nnow</h1>\n"
        );
        assert_eq!(
            render("### [Linked](home)\n\n## 🚀"),
            "<h3 id=\"user-content-linked\"><a class=\"anchor\" href=\"#linked\" \
             aria-label=\"Link to heading 'Linked'\"></a><a href=\"home\">Linked</a></h3>\n\
             <h2 id=\"user-content-heading\"><a class=\"anchor\" href=\"#heading\" \
             aria-label=\"Link to heading '🚀'\"></a>🚀</h2>\n"
        );
        let output = render("## \"'><b onclick=x>location</b> &quot; onfocus=y {#body .z}");
        assert!(
            output.starts_with(r##"<h2 id="user-content-location--onfocusy-body-z">"##),
            "{output}"
        );
        assert!(
            output.contains(r##"href="#location--onfocusy-body-z""##),
            "{output}"
        );
        assert!(
            output.contains(
                r#"aria-label="Link to heading '&quot;&#39;&gt;location &quot; onfocus=y {#body .z}'""#
            ),
            "{output}"
        );
        assert!(!output.contains("<b"), "{output}");
    }

    #[test]
    fn wiki_attachments_start_from_the_wiki_and_other_links_stay_relative() {
        let hash = "a".repeat(32);
        for (destination, expected) in [
            (format!("uploads/{hash}/a.txt"), "/p/-/wikis/"),
            (format!("uploads/{hash}/a.txt?x=1#top"), "/p/-/wikis/"),
            (format!("uploads/{hash}/%D0%B4.txt"), "/p/-/wikis/"),
            (format!("uploads/{hash}/..%2Fadmin"), ""),
            (format!("uploads/{hash}/.hidden"), ""),
            (format!("uploads/{hash}/deep/a.txt"), ""),
            (String::from("uploads/notes"), ""),
            (format!("/uploads/{hash}/a.txt"), ""),
            (String::from("home"), ""),
        ] {
            assert_eq!(
                render_wiki(&format!("[x]({destination})"), "/p/-/wikis"),
                format!("<p><a href=\"{expected}{destination}\">x</a></p>\n")
            );
        }
    }
    fn in_repository(source: &str, reference: &str, ref_type: Option<&str>, path: &str) -> String {
        let mut repo = Repo::for_import(uuid::Uuid::nil(), Default::default(), "owner".into());
        repo.project_url = Some("https://example.test/group/project".parse().unwrap());
        let links = RepositoryLinks::new(&repo, reference, ref_type, path).unwrap();
        render_document(
            source,
            Some(Uploads::Project(7)),
            References::default(),
            Some(&links),
        )
    }

    #[test]
    fn repository_links_resolve_against_the_document_and_stay_in_the_project() {
        let blob = "/group/project/-/blob/topic/a%23b";
        for (destination, expected) in [
            ("guide.md", "/docs/deep/guide.md?ref_type=heads"),
            (
                "./guide.md#install",
                "/docs/deep/guide.md?ref_type=heads#install",
            ),
            (
                "../main.rs?plain=1#L3",
                "/docs/main.rs?plain=1&amp;ref_type=heads#L3",
            ),
            ("../../README.md", "/README.md?ref_type=heads"),
            ("../../../../../../admin", "/admin?ref_type=heads"),
            ("%2e%2e/%2E%2E/%2e%2e/admin", "/admin?ref_type=heads"),
            ("/LICENSE", "/LICENSE?ref_type=heads"),
            ("/../../LICENSE", "/LICENSE?ref_type=heads"),
            ("images/", "/docs/deep/images/?ref_type=heads"),
            ("..", "/docs/?ref_type=heads"),
            ("<two words.md>", "/docs/deep/two%20words.md?ref_type=heads"),
            ("два.md", "/docs/deep/%D0%B4%D0%B2%D0%B0.md?ref_type=heads"),
            (
                "a.md?ref_type=tags&plain&ref%5Ftype=tags&x=%26#L3",
                "/docs/deep/a.md?plain&amp;x=%26&amp;ref_type=heads#L3",
            ),
        ] {
            assert_eq!(
                in_repository(
                    &format!("[x]({destination})"),
                    "refs/heads/topic/a#b",
                    None,
                    "docs/deep/README.md",
                ),
                format!("<p><a href=\"{blob}{expected}\">x</a></p>\n"),
                "{destination}"
            );
        }
        assert_eq!(
            in_repository("![x](a.png)", "refs/tags/v1", Some("tags"), "README.md"),
            "<p><img src=\"/group/project/-/raw/v1/a.png?ref_type=tags\" alt=\"x\" /></p>\n"
        );
        assert_eq!(
            in_repository(
                "[x](a.md?plain=1#L3)",
                "refs/heads/v1",
                Some("heads"),
                "README.md"
            ),
            "<p><a href=\"/group/project/-/blob/v1/a.md?plain=1&amp;ref_type=heads#L3\">x</a></p>\n"
        );
        let sha = "a".repeat(40);
        for reference in ["HEAD", &sha] {
            assert_eq!(
                in_repository("[x](a.md?ref_type=tags#L3)", reference, None, "README.md"),
                format!("<p><a href=\"/group/project/-/blob/{reference}/a.md#L3\">x</a></p>\n")
            );
        }
    }

    #[test]
    fn repository_links_leave_other_destinations_alone() {
        for destination in [
            "https://example.test/a/../b.md",
            "mailto:team@example.test",
            "#install",
            "?plain=1",
            "",
        ] {
            assert_eq!(
                in_repository(
                    &format!("[x]({destination})"),
                    "HEAD",
                    None,
                    "docs/README.md"
                ),
                format!("<p><a href=\"{destination}\">x</a></p>\n")
            );
        }
        assert_eq!(
            in_repository("<team@example.test>", "HEAD", None, "README.md"),
            "<p><a href=\"mailto:team@example.test\">team@example.test</a></p>\n"
        );
        for destination in [
            "javascript:alert(1)",
            "//example.test/a",
            "data:text/html,x",
            "\\\\a",
        ] {
            assert_eq!(
                in_repository(&format!("[x]({destination})"), "HEAD", None, "README.md"),
                "<p>x</p>\n",
                "{destination}"
            );
        }
        let upload = format!("/uploads/{}/a.png", "a".repeat(32));
        assert_eq!(
            in_repository(&format!("[x]({upload})"), "HEAD", None, "README.md"),
            format!("<p><a href=\"/-/project/7{upload}\">x</a></p>\n")
        );
        assert_eq!(
            render("[x](guide.md)"),
            "<p><a href=\"guide.md\">x</a></p>\n"
        );
    }

    #[test]
    fn deep_paths_cannot_inflate_a_page_of_short_links() {
        let output = in_repository(
            &"[](a)".repeat(20_000),
            "HEAD",
            None,
            &format!("{}README.md", "directory/".repeat(400)),
        );
        assert!(output.contains("directory/a\""));
        assert!(
            output.len() < RESOLVED_LINKS_LIMIT + 1024 * 1024,
            "{}",
            output.len()
        );
    }
}
