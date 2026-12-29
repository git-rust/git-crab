//! Narrow fixes to pinned CE components. Both the original and the adapted
//! JS remain immutable, each at its own content-addressed URL.
use super::Asset;
use anyhow::{Context as _, Result, ensure};
use sha2::{Digest as _, Sha256};

struct Adaptation {
    source: &'static str,
    output: &'static str,
    source_digest: &'static str,
    output_digest: &'static str,
    edits: &'static [(&'static str, &'static str)],
}

const ADAPTATIONS: &[Adaptation] = &[
    // blob_controls.vue uses showWebIdeButton as the permission gate for
    // both editors. Allow the single-file editor when Git permits changes.
    Adaptation {
        source: "43959.6092a4f4.chunk.js",
        output: "43959.4620afab.chunk.js",
        source_digest: "6951dd8de80e1270ad8b4fd9bd716ed5780750c8eda2586ca5b5c5a0084a192a",
        output_digest: "4620afabe07af8a37699588b0b4f2ed017abcac5b83ccd79d63c083c7ec66562",
        edits: &[(
            "fileModifyPermission:{condition:()=>!this.showWebIdeButton,",
            "fileModifyPermission:{condition:()=>!this.showWebIdeButton&&!this.blobInfo.canModifyBlob,",
        )],
    },
    // pipeline_wizard/components/wrapper.vue merges steps into a raw
    // YAML Document. Vue misses nested edits when the same object is emitted.
    // Keep YAML's read-only nodes out of Vue proxies and give the stock
    // Monaco watcher a fresh Document on each update.
    Adaptation {
        source: "pages.projects.pages.new.f838fbb8.chunk.js",
        output: "pages.projects.pages.new.10361b04.chunk.js",
        source_digest: "1abcc08afa77fd630b38736443866584c30c45fc28c6d39be9fcc5b8f632a839",
        output_digest: "10361b04b683a246088ec732e87b28ceb220fb42bc0b2ce7cbab2964d28557da",
        edits: &[
            ("compiled:new k.yo({})", "compiled:(0,e.IG)(new k.yo({}))"),
            (
                "onUpdate(a){this.compiled=a,this.showPlaceholder=!1}",
                "onUpdate(a){this.compiled=(0,e.IG)(a.clone()),this.showPlaceholder=!1}",
            ),
        ],
    },
    // The wiki sidebar renders the table of contents mount only once its page
    // list has arrived. An article that renders first finds no mount. Keep it
    // outside the loading condition, keyed so Vue reuses the filled element.
    Adaptation {
        source: "3126.110ece26.chunk.js",
        output: "3126.b7b869e7.chunk.js",
        source_digest: "696e1b1c9aaa51c926b0ea182c145d9039512fde58a176e01739e8acda46fdde",
        output_digest: "b7b869e7a485fdf9854e7f2cb0fc787c074a5a57dffe4ba3ba9062cf6dc91ff2",
        edits: &[
            (
                r#",a._v(" "),a.editing?a._e():b("div",{staticClass:"js-wiki-toc"})]],2)"#,
                r#"],a._v(" "),a.editing?a._e():b("div",{key:"toc",staticClass:"js-wiki-toc"})],2)"#,
            ),
            // Close an overlay immediately before the browser follows a TOC link.
            // CE otherwise counts its full height as a sticky header and moves
            // the target below the viewport. Keep the desktop preference intact.
            (
                r#"class:a.initialClasses,attrs:{"aria-label":a.__("Wiki")"#,
                r#"class:a.initialClasses,on:{click(e){const s=e.currentTarget;if(e.defaultPrevented||e.button||e.ctrlKey||e.metaKey||e.shiftKey||e.altKey||!e.target.closest(".js-wiki-toc a")||!s.classList.contains("sidebar-expanded")||getComputedStyle(s).position!=="fixed")return;const t=s.classList.contains("transition-enabled");s.classList.remove("transition-enabled");(0,g.tL)(!1);if(t){void s.offsetWidth;s.classList.add("transition-enabled")}}},attrs:{"aria-label":a.__("Wiki")"#,
            ),
        ],
    },
    // Basic Search's FilterDropdown sets searchResults after a debounce.
    // Declare it as reactive data, and rerun a pending search when the
    // branch list finishes loading after the user starts typing.
    Adaptation {
        source: "pages.search.show.66aa60e4.chunk.js",
        output: "pages.search.show.8e802516.chunk.js",
        source_digest: "6699866f545e5379283ee52e9384dd321ec898906cf0867214eb0c27447e60f1",
        output_digest: "8e802516496bec69e594727367fb9be62713649d5a34a21c01e871a09482cac0",
        edits: &[(
            r#"data:()=>({query:""}),computed:{isSearching()"#,
            r#"data:()=>({query:"",searchResults:[]}),watch:{listData(){this.query&&this.debouncedSearch()}},computed:{isSearching()"#,
        )],
    },
];

pub(super) fn filename(file: &str) -> &str {
    ADAPTATIONS
        .iter()
        .find(|patch| patch.source == file)
        .map_or(file, |patch| patch.output)
}

pub(super) fn install(assets: &mut Vec<Asset>) -> Result<()> {
    for patch in ADAPTATIONS {
        let path = format!("/assets/webpack/{}", patch.source);
        let original = assets
            .iter()
            .find(|asset| asset.path == path)
            .with_context(|| format!("Missing CE component: {path}"))?;
        ensure!(
            format!("{:x}", Sha256::digest(&original.body)) == patch.source_digest,
            "Unexpected CE component source: {path}"
        );
        let mut body = std::str::from_utf8(&original.body)?.to_owned();
        for &(from, to) in patch.edits {
            body = body.replacen(from, to, 1);
        }
        let digest = format!("{:x}", Sha256::digest(body.as_bytes()));
        ensure!(
            digest == patch.output_digest,
            "Unexpected CE component output: {path}"
        );
        assets.push(Asset {
            path: format!("/assets/webpack/{}", patch.output),
            mime: original.mime,
            etag: format!("\"{digest}\""),
            body: body.into(),
        });
    }
    Ok(())
}
