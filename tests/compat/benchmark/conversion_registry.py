"""Reconcile both Distribution stores with the E7 round A OCI client receipts."""
import gzip
import hashlib
import io
import re
import tarfile
import zlib

import ledger

TREE = "registry/blobs/docker/registry/v2/"
MANIFEST = "application/vnd.oci.image.manifest.v1+json"
CONFIG = "application/vnd.oci.image.config.v1+json"
LAYER = "application/vnd.oci.image.layer.v1.tar+gzip"
LIMIT = 80 * 1024


def digest(data):
    return "sha256:" + ledger.digest(data)


def descriptor(media, data):
    return dict(mediaType=media, digest=digest(data), size=len(data))


def payload(layer, tag, size):
    with gzip.GzipFile(fileobj=io.BytesIO(layer)) as compressed:
        raw = compressed.read(LIMIT + 1)
    end = tarfile.BLOCKSIZE + size
    ledger.require(end + 1024 <= len(raw) <= LIMIT and len(raw) % tarfile.BLOCKSIZE == 0
                   and not any(raw[end:]), "unexpected OCI layer contents")
    entry = tarfile.TarInfo.frombuf(raw[:tarfile.BLOCKSIZE], "utf-8", "strict")
    ledger.require(entry.name == "payload.bin" and entry.type == tarfile.REGTYPE and entry.size == size
                   and entry.mode == 0o644 and entry.uid == entry.gid == entry.mtime == 0,
                   "wrong E7 layer member")
    body = raw[tarfile.BLOCKSIZE:end]
    ledger.require(body == hashlib.shake_256(f"forge-e7-{tag}\n".encode()).digest(size), "different E7 payload")
    return digest(body), digest(raw)


class Registry:
    def __init__(self, owner, run_id, profile):
        counts = profile["environment"]
        warm, load = counts["warmups"]["other"], counts["repetitions"]["registry"]
        self.tags = [f"{phase}.0.{i}" for phase, count in enumerate((warm, load)) for i in range(1, count + 1)]
        self.size = profile["fixture"]["oci_layer_source_bytes"]
        self.repository = f"{TREE}repositories/{owner}/{run_id}-registry/"
        self.blobs = {}
        self.links = {}
        self.seen = set()
        self.remaining = len(self.tags) * LIMIT

    def observe(self, archive, member):
        path = member.name
        ledger.require(path not in self.seen and (path == "registry" or path == "registry/blobs"
                       or path.startswith("registry/blobs/")), "duplicate or unrelated registry member")
        self.seen.add(path)
        if member.isdir():
            return
        ledger.require(member.type in (tarfile.REGTYPE, tarfile.AREGTYPE) and member.sparse is None,
                       "indirect registry member")
        if not path.startswith(TREE):
            # Distribution also keeps runtime lock files outside its versioned tree.
            ledger.require(not TREE.startswith(path + "/"), "invalid registry ancestor")
            return
        ledger.require(0 < member.size <= min(self.remaining, LIMIT), "oversized registry object")
        self.remaining -= member.size
        with archive.extractfile(member) as stream:
            data = stream.read(member.size)
        if path.startswith(self.repository):
            ledger.require(re.fullmatch(rb"sha256:[a-f0-9]{64}", data), "invalid Distribution link")
            self.links[path.removeprefix(self.repository)] = data.decode("ascii")
        else:
            sha = ledger.digest(data)
            ledger.require(path == f"{TREE}blobs/sha256/{sha[:2]}/{sha}/data", "wrong Distribution blob")
            self.blobs["sha256:" + sha] = data

    def image(self, tag):
        manifest = self.links[f"_manifests/tags/{tag}/current/link"]
        item = ledger.decode(self.blobs[manifest])
        config = self.blobs[item["config"]["digest"]]
        layer_info, = item["layers"]
        layer = self.blobs[layer_info["digest"]]
        expected = dict(schemaVersion=2, mediaType=MANIFEST, config=descriptor(CONFIG, config),
                        layers=[descriptor(LAYER, layer)])
        ledger.require(ledger.encode(item) == ledger.encode(expected), "wrong OCI descriptors")
        file, diff = payload(layer, tag, self.size)
        config_data = dict(architecture="amd64", os="linux", rootfs=dict(type="layers", diff_ids=[diff]))
        ledger.require(ledger.decode(config) == config_data, "wrong OCI configuration")
        links = {f"_manifests/tags/{tag}/index/sha256/{manifest[7:]}/link": manifest,
                 f"_manifests/revisions/sha256/{manifest[7:]}/link": manifest}
        for ref in (digest(config), digest(layer)):
            links[f"_layers/sha256/{ref[7:]}/link"] = ref
        ledger.require(all(self.links[key] == ref for key, ref in links.items()), "wrong content link")
        return manifest, file

    def summary(self, states, forge):
        ledger.require(len(self.links) == 5 * len(self.tags) and len(self.blobs) == 3 * len(self.tags),
                       "incomplete registry graph")
        try:
            for tag in self.tags:
                manifest, file = self.image(tag)
        except (KeyError, TypeError, RecursionError, tarfile.TarError, OSError, EOFError, zlib.error) as error:
            raise ValueError("invalid OCI image") from error
        expected = dict(op="registry", tag=tag, file=file, manifest=manifest, first_release_verified=True,
                        reporter_publish=dict(generic=403, oci=401), outsider_read=dict(generic=404, oci=401))
        for side in ("ce", "forge"):
            ledger.require(ledger.encode(states[side]["registry"]) == ledger.encode(expected),
                           "different E7 registry receipt")
        ledger.require(self.links == forge.links and self.blobs == forge.blobs, "different Forge registry graph")
        return dict(ce_oci_tags=len(self.tags), ce_oci_blobs=len(self.blobs), ce_oci_links=len(self.links),
                    oci_origins_verified=2)
