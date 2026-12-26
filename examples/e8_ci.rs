//! Stage the paired CI workload's files by the exact GitLab CE project, job and artifact paths.
use anyhow::{Context, Result, ensure};
use flate2::read::GzDecoder;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    collections::{BTreeMap, BTreeSet},
    env, fs,
    io::{Cursor, Read},
    path::Path,
};

fn digest(data: &[u8]) -> String {
    format!("{:x}", Sha256::digest(data))
}

fn field<'a>(input: &mut &'a [u8]) -> Result<&'a [u8]> {
    let mut length = [0; 4];
    input.read_exact(&mut length)?;
    let (value, rest) = input
        .split_at_checked(u32::from_be_bytes(length) as usize)
        .context("truncated CE index")?;
    *input = rest;
    Ok(value)
}

// CE Workhorse 0.0.2 stores length-prefixed strings and a JSON entry per ZIP member.
// The E7 producer creates exactly one member. Forge serves it from the ZIP directly.
fn payload(zip: &[u8], metadata: &[u8]) -> Result<Vec<u8>> {
    let mut index = Vec::new();
    GzDecoder::new(metadata)
        .take(4097)
        .read_to_end(&mut index)?;
    ensure!(index.len() <= 4096, "oversized CE index");
    let mut fields = index.as_slice();
    ensure!(field(&mut fields)? == b"GitLab Build Artifacts Metadata 0.0.2\n");
    ensure!(field(&mut fields)? == b"{}" && field(&mut fields)? == b"assembled.bin");
    let entry: Value = serde_json::from_slice(field(&mut fields)?)?;
    ensure!(fields.is_empty(), "unexpected metadata entry");
    let mut archive = zip::ZipArchive::new(Cursor::new(zip))?;
    ensure!(archive.len() == 1, "unexpected ZIP entry");
    let file = archive.by_index(0)?;
    ensure!(
        file.name()? == "assembled.bin"
            && file.size() <= 66_000
            && entry["size"] == file.size()
            && entry["zipped"] == file.compressed_size()
            && entry["crc"] == file.crc32(),
        "ZIP index differs from archive"
    );
    let mut bytes = Vec::new();
    let size = file.size();
    file.take(size + 1).read_to_end(&mut bytes)?;
    ensure!(bytes.len() as u64 == size);
    Ok(bytes)
}

fn checksums(path: &Path) -> Result<BTreeMap<u64, String>> {
    let mut map = BTreeMap::new();
    for row in fs::read_to_string(path)?.lines() {
        let (sha, name) = row.split_once("  ").context("invalid trace checksum")?;
        let id = name
            .strip_suffix(".log")
            .context("invalid job path")?
            .parse()?;
        ensure!(map.insert(id, sha.to_owned()).is_none(), "duplicate job");
    }
    Ok(map)
}

fn number(v: &Value) -> Result<u64> {
    v.as_u64()
        .filter(|n| *n > 0)
        .context("invalid CE identifier")
}

fn run(checkpoint: &Path, manifest: &Path, out: &Path) -> Result<()> {
    let m: Value = serde_json::from_slice(&fs::read(manifest)?)?;
    let project = number(&m["projects"]["ci"])?;
    let hash = digest(project.to_string().as_bytes());
    let root = format!(
        "gitlab-rails/shared/artifacts/{}/{}/{}",
        &hash[..2],
        &hash[2..4],
        hash
    );
    let mut wanted = BTreeMap::new();
    let mut pipelines = Vec::new();
    let mut live = BTreeSet::new();
    for line in fs::read_to_string(out.join("pipelines"))?.lines() {
        let p: Value = serde_json::from_str(line)?;
        ensure!(p["project_id"] == project && p["status"] == "success");
        let jobs = p["jobs"].as_array().context("missing jobs")?;
        ensure!(jobs.len() == 2);
        for job in jobs {
            let id = number(&job["id"])?;
            let mut types = BTreeSet::new();
            for a in job["artifacts"]
                .as_array()
                .context("missing artifact list")?
            {
                ensure!(a["location"].is_null() && a["path"].is_null() && a["store"] == 1);
                let kind = number(&a["type"])?;
                let name = match kind {
                    1 => "artifacts.zip",
                    2 => "metadata.gz",
                    3 => "job.log",
                    _ => anyhow::bail!("unexpected artifact kind"),
                };
                ensure!(types.insert(kind) && a["filename"] == name);
                let date = a["created_at"]
                    .as_str()
                    .and_then(|d| d.get(..10))
                    .context("missing artifact date")?
                    .replace('-', "_");
                let aid = number(&a["id"])?;
                let path = format!("{root}/{date}/{id}/{aid}/{name}");
                ensure!(
                    wanted
                        .insert(path, (format!("{aid}.bin"), a.clone()))
                        .is_none()
                );
            }
            if !types.remove(&3) {
                let month = job["created_at"]
                    .as_str()
                    .and_then(|d| d.get(..7))
                    .context("missing job date")?
                    .replace('-', "_");
                ensure!(live.insert(id));
                wanted.insert(
                    format!("gitlab-ci/builds/{month}/{project}/{id}.log"),
                    (format!("{id}.log"), Value::Null),
                );
            }
            ensure!(
                (job["name"] == "producer" && types == BTreeSet::from([1, 2]))
                    || (job["name"] == "consumer" && types.is_empty())
            );
        }
        pipelines.push(p);
    }
    ensure!(
        !pipelines.is_empty()
            && pipelines[0]["id"] == m["pipelines"]["first"]
            && pipelines.last().unwrap()["id"] == m["pipelines"]["last"]
    );
    let files = out.join("files");
    fs::create_dir(&files)?;
    let mut seen = BTreeSet::new();
    for entry in tar::Archive::new(fs::File::open(checkpoint.join("ce.tar"))?).entries()? {
        let entry = entry?;
        let path = entry.path()?.to_string_lossy().into_owned();
        if let Some((name, a)) = wanted.get(&path) {
            ensure!(
                seen.insert(name)
                    && entry.header().entry_type().is_file()
                    && entry.size() <= 16 * 1024 * 1024
            );
            let mut data = Vec::new();
            entry.take(16 * 1024 * 1024 + 1).read_to_end(&mut data)?;
            ensure!(
                !data.is_empty()
                    && (a.is_null() || (a["size"] == data.len() && a["sha256"] == digest(&data))),
                "mismatched bytes for {name}"
            );
            fs::write(files.join(name), data)?;
        }
    }
    for (name, a) in wanted.values() {
        ensure!(
            a.is_null() || seen.contains(name),
            "missing CE artifact {name}"
        );
    }
    let source = checkpoint.join("ce/traces.sha256");
    let mut trace_hashes = if source.try_exists()? {
        Some(checksums(&source)?)
    } else {
        None
    };
    let mut supplemented = BTreeSet::new();
    if let Some(dir) = env::var_os("E8_TRACE_SUPPLEMENT") {
        ensure!(
            trace_hashes.is_none(),
            "a supplement cannot override a current checkpoint"
        );
        let dir = Path::new(&dir);
        for (id, sha) in checksums(&dir.join("SHA256SUMS"))? {
            let name = format!("{id}.log");
            ensure!(live.contains(&id) && !files.join(&name).try_exists()?);
            let data = fs::read(dir.join(&name))?;
            ensure!(
                !data.is_empty() && data.len() <= 8 * 1024 * 1024 && digest(&data) == sha,
                "supplement checksum"
            );
            fs::write(files.join(name), data)?;
            supplemented.insert(id);
        }
    }
    let mut rows = Vec::new();
    let mut enriched = String::new();
    for p in &pipelines {
        let mut import = p.clone();
        let jobs = p["jobs"].as_array().unwrap();
        let producer = jobs
            .iter()
            .find(|job| job["name"] == "producer")
            .context("producer")?;
        let artifact = |kind: u64| -> Result<u64> {
            let a = producer["artifacts"]
                .as_array()
                .unwrap()
                .iter()
                .find(|a| a["type"] == kind)
                .context("artifact")?;
            number(&a["id"])
        };
        let archive = fs::read(files.join(format!("{}.bin", artifact(1)?)))?;
        let metadata = fs::read(files.join(format!("{}.bin", artifact(2)?)))?;
        let assembled = payload(&archive, &metadata)?;
        // tools/e7/ci.sh generates a fixed SHAKE256 payload, then ci.yml appends
        // this pipeline's identity. Check every archive against the recipe.
        let suffix = format!(
            "{}-{}\n",
            number(&p["id"])?,
            p["sha"].as_str().context("missing SHA")?
        );
        ensure!(
            assembled.len() == 65_536 + suffix.len()
                && assembled.ends_with(suffix.as_bytes())
                && digest(&assembled[..65_536])
                    == "7a1173b7b4f6e1649ff81589545bff64ec0d21a1d3f23cba25ef6858bc42b009",
            "wrong CI payload"
        );
        let expected = digest(&assembled);
        if p["id"] == m["pipelines"]["last"] {
            ensure!(m["pipelines"]["last_artifact_sha256"] == expected);
        }
        for (index, job) in jobs.iter().enumerate() {
            let id = number(&job["id"])?;
            let pending = live.contains(&id);
            let log = if pending {
                format!("{id}.log")
            } else {
                let a = job["artifacts"]
                    .as_array()
                    .unwrap()
                    .iter()
                    .find(|a| a["type"] == 3)
                    .context("trace")?;
                format!("{}.bin", number(&a["id"])?)
            };
            let data = fs::read(files.join(&log))
                .with_context(|| format!("missing trace for job {id}"))?;
            let sha = digest(&data);
            if let Some(digests) = &mut trace_hashes {
                ensure!(
                    digests.remove(&id).as_ref() == Some(&sha),
                    "trace changed since CE read"
                );
            } else {
                ensure!(
                    !pending || supplemented.contains(&id),
                    "unverified unarchived trace"
                );
            }
            if pending {
                import["jobs"][index]["unarchived_trace"] = json!({
                    "project_id":project, "partition_id":number(&p["partition_id"])?,
                    "pipeline_id":number(&p["id"])?, "job_id":id, "sha256":sha, "size":data.len()
                });
            }
            let mut row = json!({"pipeline":p["id"],"iid":p["iid"],"sha":p["sha"],"id":id,"name":job["name"],"trace":sha,"pending":pending});
            if job["name"] == "consumer" {
                ensure!(
                    String::from_utf8_lossy(&data).contains(&format!("{expected}  assembled.bin")),
                    "wrong consumer trace"
                );
            } else {
                row["archive"] = json!(digest(&archive));
                row["metadata"] = json!({"id":artifact(2)?,"digest":digest(&metadata)});
            }
            rows.push(row);
        }
        enriched.push_str(&serde_json::to_string(&import)?);
        enriched.push('\n');
    }
    ensure!(trace_hashes.is_none_or(|m| m.is_empty()));
    fs::write(out.join("import.ndjson"), enriched)?;
    println!(
        "{}",
        json!({"project":project,"pipelines":pipelines.len(),"jobs":rows,"unarchived":live.len(),"supplemented":supplemented.len()})
    );
    Ok(())
}

fn main() -> Result<()> {
    let args: Vec<_> = env::args_os().skip(1).collect();
    ensure!(args.len() == 3, "expected CHECKPOINT MANIFEST WORKDIR");
    run(args[0].as_ref(), args[1].as_ref(), args[2].as_ref())
}

#[cfg(test)]
mod tests {
    use super::*;
    use flate2::{Compression, write::GzEncoder};
    use std::io::Write;

    fn index(crc: u32) -> Result<Vec<u8>> {
        let mut gz = GzEncoder::new(Vec::new(), Compression::default());
        let json = json!({"size":3,"zipped":3,"crc":crc}).to_string();
        for field in [
            "GitLab Build Artifacts Metadata 0.0.2\n",
            "{}",
            "assembled.bin",
            &json,
        ] {
            gz.write_all(&(field.len() as u32).to_be_bytes())?;
            gz.write_all(field.as_bytes())?;
        }
        Ok(gz.finish()?)
    }

    #[test]
    fn reject_index_from_another_archive() -> Result<()> {
        let mut zip = zip::ZipWriter::new(Cursor::new(Vec::new()));
        zip.start_file(
            "assembled.bin",
            zip::write::SimpleFileOptions::default()
                .compression_method(zip::CompressionMethod::Stored),
        )?;
        zip.write_all(b"abc")?;
        let bytes = zip.finish()?.into_inner();
        assert_eq!(payload(&bytes, &index(crc32fast::hash(b"abc"))?)?, b"abc");
        assert!(payload(&bytes, &index(crc32fast::hash(b"xyz"))?).is_err());
        Ok(())
    }

    #[test]
    fn index_length_is_checked() {
        let mut valid = b"\0\0\0\x03zip".as_slice();
        assert_eq!(field(&mut valid).unwrap(), b"zip");
        assert!(field(&mut b"\0\0\0\x04zip".as_slice()).is_err());
        assert!(field(&mut b"\xff\xff\xff\xff".as_slice()).is_err());
    }
}
