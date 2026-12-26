//! Keep global Git options, subcommands, switches and literal data separate.
//! Accept only the argument forms used by Repo.
use crate::access::{WebError, WebResult};
use axum::http::StatusCode;

const COMMANDS: &str = "
archive bundle cat-file check-attr check-ref-format commit-tree diff diff-tree
for-each-ref format-patch hash-object log ls-files ls-tree merge-base merge-tree mktag
pack-objects read-tree receive-pack rev-list rev-parse show show-ref symbolic-ref
update-index update-ref write-tree";

// Fixed switches are emitted from this list. Options that carry request data
// must use the single-argument --key=value form, never a free-form flag.
const SWITCHES: &str = "
- -1 -L -M -a -d -e -l0 -p -q -r -rlz -rtz -rz -s -t -w -z --add --all --binary
--branches --cached --contains --count --disk-usage --exists --extended-regexp
--find-renames --first-parent --fixed-strings --follow --full-index --full-tree --hash
--ignore-all-space --ignore-revs-file --incremental --index-info --is-ancestor
--left-right --name-only --name-status --no-abbrev --no-color --no-commit-id --no-deref
--no-ext-diff --no-gpg-sign --no-merges --no-messages --no-notes --no-patch --no-reflogs
--no-renames --no-show-signature --no-tags --no-textconv --no-walk --no-write-fetch-head
--not --numstat --objects --octopus --parents --patch --quiet --raw --regexp-ignore-case
--reverse --revs --root --short --stage --stateless-rpc --stdin --stdout --strict --tags
--topo-order --verify --write-tree";
const VALUE_OPTIONS: &str = "
--abbrev --author --count --diff-merges --disambiguate --dst-prefix --find-renames
--format --grep --max-count --merge-base --merged --no-walk --points-at --prefix --signature --since
--skip --sort --src-prefix --submodule --until";

fn invalid() -> WebError {
    WebError(StatusCode::BAD_REQUEST, "Invalid repository command")
}

pub(super) fn repository_args<'a>(args: &[&'a str]) -> WebResult<Vec<&'a str>> {
    if args.iter().any(|arg| arg.contains('\0')) {
        return Err(invalid());
    }
    let mut argv = Vec::with_capacity(args.len());
    let rest = match args {
        ["cat-file", "--batch=%(objecttype) %(objectsize)"] => {
            return Ok(vec!["cat-file", "--batch=%(objecttype) %(objectsize)"]);
        }
        ["-c", "protocol.file.allow=always", "fetch", rest @ ..] => {
            argv.extend(["-c", "protocol.file.allow=always", "fetch"]);
            rest
        }
        [
            "-c",
            "core.quotePath=false",
            "--literal-pathspecs",
            "blame",
            rest @ ..,
        ] => {
            argv.extend(["-c", "core.quotePath=false", "--literal-pathspecs", "blame"]);
            rest
        }
        ["-c", name, "-c", email, "commit-tree", rest @ ..]
            if name.starts_with("user.name=") && email.starts_with("user.email=") =>
        {
            argv.extend(["-c", *name, "-c", *email, "commit-tree"]);
            rest
        }
        [
            "config",
            "--no-includes",
            "--blob",
            blob,
            "--null",
            "--get-regexp",
            pattern,
        ] => {
            return Ok(vec![
                "config",
                "--no-includes",
                "--blob",
                blob,
                "--null",
                "--get-regexp",
                pattern,
            ]);
        }
        _ => {
            let args = if let ["--literal-pathspecs", rest @ ..] = args {
                argv.push("--literal-pathspecs");
                rest
            } else {
                args
            };
            let (verb, rest) = args.split_first().ok_or_else(invalid)?;
            argv.push(
                COMMANDS
                    .split_ascii_whitespace()
                    .find(|candidate| candidate == verb)
                    .ok_or_else(invalid)?,
            );
            rest
        }
    };
    let verb = *argv.last().ok_or_else(invalid)?;
    let mut remaining = rest;
    while let Some((&arg, tail)) = remaining.split_first() {
        match (verb, arg, tail) {
            (_, "--" | "--end-of-options", _) => {
                argv.push(arg);
                argv.extend_from_slice(tail);
                break;
            }
            ("commit-tree", "-m", [message]) => {
                argv.extend(["-m", *message]);
                break;
            }
            ("update-index", "--cacheinfo", [mode, oid, path]) => {
                argv.extend(["--cacheinfo", *mode, *oid, *path]);
                break;
            }
            _ if !arg.starts_with('-') => argv.push(arg),
            _ if arg.split_once('=').is_some_and(|(key, _)| {
                VALUE_OPTIONS
                    .split_ascii_whitespace()
                    .any(|known| known == key)
            }) =>
            {
                argv.push(arg)
            }
            _ => argv.push(
                SWITCHES
                    .split_ascii_whitespace()
                    .find(|&known| known == arg)
                    .ok_or_else(invalid)?,
            ),
        }
        remaining = tail;
    }
    Ok(argv)
}

#[cfg(test)]
mod tests {
    use super::repository_args;

    #[test]
    fn distinguishes_options_from_commit_messages_and_filenames() {
        for args in [
            &["log", "--unrecognized"][..],
            &["log", "--unrecognized=value"],
            &["--unexpected", "log"],
            &["log", "-c", "user.name=example"],
        ] {
            assert!(repository_args(args).is_err());
        }
        for args in [
            &["log", "--author=-name", "HEAD", "--", "-path"][..],
            &["commit-tree", "tree", "-m", "--message"],
            &[
                "update-index",
                "--add",
                "--cacheinfo",
                "100644",
                "blob",
                "-file",
            ],
            &["rev-parse", "--verify", "--end-of-options", "HEAD"],
            &["cat-file", "--batch=%(objecttype) %(objectsize)"],
        ] {
            assert_eq!(repository_args(args).unwrap(), args);
        }
    }

    #[test]
    fn restricts_git_dispatch_and_keeps_path_operands_literal() {
        for args in [
            &[][..],
            &["unknown"],
            &["--literal-pathspecs", "unknown"],
            &["-c", "user.name=example", "log"],
            &["show", "bad\0path"],
        ] {
            assert!(repository_args(args).is_err());
        }
        let args = ["--literal-pathspecs", "ls-tree", "HEAD", "--", "-file"];
        assert_eq!(repository_args(&args).unwrap(), args);
    }
}
