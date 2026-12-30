"""Private Git archive fixture and bounded in-memory decoders for T02."""

import bz2
import io
import stat
import tarfile
import zipfile
import zlib
from functools import partial

import ledger
import rest_client as client

LFS = "assets/art.bin"
OBJECT = b"\x00\xffT02\n" + bytes(range(256)) * 13
OID = ledger.digest(OBJECT)
POINTER = (f"version https://git-lfs.github.com/spec/v1\noid sha256:{OID}\nsize {len(OBJECT)}\n").encode()
LINK = "docs/shortcut"
GUIDE = "docs/chapter/guide +intro.txt"
PROGRAM = "bin/tool"
IGNORED = "ignored.txt"
STAMP = "commit.txt"
TIME = 1704067200


def files(key):
    return {
        ".gitattributes": (f"{IGNORED} export-ignore\n{STAMP} export-subst\n"
                           f"{LFS} filter=lfs diff=lfs merge=lfs -text\n").encode(),
        "README.md": ("Archive " + key + "\n").encode(),
        GUIDE: ("Contents at " + key + "\n").encode(),
        "docs/chapter/empty": b"",
        "docs/chapter/nested/binary": b"\0\xff" + key.encode() + bytes(range(256)) * 3,
        "docs/index.txt": b"Chapter index\n",
        "docs-other/index.txt": b"Similar path\n",
        "docs/chapter/nested/" + "length-" + "x" * 84: b"Long filename\n",
        PROGRAM: b"Executable mode only\n",
        STAMP: b"Revision $Format:%H$\n",
        LFS: POINTER,
        LINK: GUIDE.removeprefix("docs/").encode(),
        IGNORED: b"Not exported\n",
        key + "-only.txt": b"Only on this revision.\n",
    }


def fixture(root, git_ops):
    root.mkdir(mode=0o700)
    git = partial(git_ops._local, root, git_ops._environment(root))
    git("init", "--template=", "--object-format=sha1", "-b", "main")
    commits = {}
    for key in ("base", "tip"):
        if commits:
            git("rm", "--", "base-only.txt")
        for name, data in files(key).items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            if name == LINK:
                if not commits:
                    path.symlink_to(data.decode())
            else:
                path.write_bytes(data)
        git("add", "--", *files(key))
        git("update-index", "--chmod=+x", "--", PROGRAM)
        git("commit", "-m", f"T02 archive {key} [skip ci]")
        commits[key] = git("rev-parse", "HEAD").strip().decode("ascii")
        ledger.require(git("show", "HEAD:" + LFS) == POINTER, "wrong Git LFS pointer")
    return commits


def unpack(raw, codec):
    if codec == "tar":
        return raw
    if codec == "tar.gz":
        stream = zlib.decompressobj(31)
    elif codec == "tar.bz2":
        stream = bz2.BZ2Decompressor()
    else:
        raise ValueError("unsupported archive codec")
    plain = stream.decompress(raw, client.BOUND + 1)
    ledger.require(len(plain) <= client.BOUND and stream.eof and not stream.unused_data, "wrong archive framing")
    return plain


def record(entries, path, kind, executable, data):
    ledger.require(len(entries) < 64 and path not in entries and all(
        part not in ("", ".", "..") for part in path.split("/")), "invalid archive member")
    entries[path] = kind, executable, data


def tar_entries(raw):
    entries = {}
    ledger.require(len(raw) % 512 == 0, "misaligned tar")
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as archive:
        for item in archive:
            ledger.require(item.mtime == TIME and 0 <= item.size <= client.BOUND, "invalid tar attributes")
            if item.isdir() and not item.size:
                record(entries, item.name, "dir", False, b"")
            elif item.issym() and not item.size:
                record(entries, item.name, "link", False, item.linkname.encode())
            else:
                ledger.require(item.isfile() and item.sparse is None, "unsupported tar member")
                data = archive.extractfile(item).read()
                ledger.require(len(data) == item.size, "short tar member")
                record(entries, item.name, "file", bool(item.mode & 0o111), data)
        tail = raw[archive.offset:]
        ledger.require(len(tail) >= 1024 and not any(tail), "invalid tar trailer")
        return archive.pax_headers.get("comment"), entries


def zip_entries(raw):
    entries, length = {}, 0
    ledger.require(raw.startswith(b"PK\x03\x04") and raw[-62:-58] == b"PK\x05\x06", "wrong ZIP framing")
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        for info in archive.infolist():
            length += info.file_size
            ledger.require(length <= client.BOUND and info.orig_filename == info.filename
                           and info.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                           and info.date_time == (2024, 1, 1, 0, 0, 0) and not info.flag_bits & 1,
                           "invalid ZIP attributes")
            mode, data = info.external_attr >> 16, archive.read(info)
            ledger.require(len(data) == info.file_size, "short ZIP member")
            if info.is_dir() and not data and stat.S_ISDIR(mode):
                record(entries, info.filename[:-1], "dir", False, b"")
            elif stat.S_ISLNK(mode):
                record(entries, info.filename, "link", False, data)
            else:
                ledger.require(stat.S_ISREG(mode), "unsupported ZIP member")
                record(entries, info.filename, "file", bool(mode & 0o111), data)
        return archive.comment.decode("ascii"), entries


def decode(raw, codec):
    if not raw or len(raw) > client.BOUND:
        return None
    try:
        if codec == "zip":
            return zip_entries(raw)
        return tar_entries(unpack(raw, codec))
    except (ValueError, OSError, EOFError, RuntimeError, tarfile.TarError, zipfile.BadZipFile, zlib.error):
        return None


def selected(name, directory):
    return not directory or name == directory or name.startswith(directory + "/")


def expected(key, sha, prefix, path, excluded, include_lfs):
    entries = {}
    for name, data in files(key).items():
        if name == IGNORED or not selected(name, path) or any(selected(name, item) for item in excluded):
            continue
        if name == STAMP:
            data = f"Revision {sha}\n".encode()
        if include_lfs and name == LFS:
            data = OBJECT
        parents = [prefix, *name.split("/")]
        for end in range(1, len(parents)):
            entries["/".join(parents[:end])] = "dir", False, b""
        record(entries, "/".join(parents), "link" if name == LINK else "file", name == PROGRAM, data)
    ledger.require(entries, "empty reference tree")
    return entries


def reference(root, git_ops, key, sha, prefix, path, excluded):
    args = ["archive", "--format=tar", f"--prefix={prefix}/", sha, "--"]
    if path:
        args.append(":(top,literal)" + path)
    args.extend(":(top,exclude,literal)" + name for name in excluded)
    raw = git_ops._local(root, git_ops._environment(root), *args)
    tree = expected(key, sha, prefix, path, excluded, False)
    ledger.require(decode(raw, "tar") == (sha, tree), "local git archive differs from fixture")
    return tree
