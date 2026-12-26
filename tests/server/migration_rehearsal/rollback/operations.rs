use super::super::{Digest, Sha256, TcpStream, Value, Write, api, fs, json, request};
use super::{Client, Kind};
use std::io::Read;

impl Client<'_> {
    fn lfs(&self, op: &str) -> Value {
        let data = &self.fixture.asset;
        let oid = format!("{:x}", Sha256::digest(data));
        let auth = format!("@{}", self.project.account.basic.path().display());
        let path = format!("/{}.git/info/lfs/objects/batch", self.project.full_name);
        let batch = json!({"operation":op,"objects":[{"oid":oid,"size":data.len()}]});
        let (status, response) = request(
            &self.project.base,
            &path,
            &[
                "-H",
                &auth,
                "-H",
                "Content-Type: application/vnd.git-lfs+json",
                "-H",
                "Accept: application/vnd.git-lfs+json",
                "--data",
                &batch.to_string(),
            ],
        );
        assert_eq!(status, 200);
        let body: Value = serde_json::from_str(&response).unwrap();
        let row = &body["objects"][0];
        if op == "download" && row["error"]["code"] == 404 {
            return Value::Null;
        }
        assert_eq!(row["oid"], oid);
        let link = url::Url::parse(row["actions"][op]["href"].as_str().unwrap()).unwrap();
        let origin = link.origin().ascii_serialization();
        assert!(
            origin == self.backend || origin == self.project.base,
            "external LFS action"
        );
        // Use the fixture credentials and the same loopback endpoint for
        // both sides. Never follow a receiver-supplied host or redirect.
        let mut args = vec!["-H", &auth, "-H", "Accept: application/vnd.git-lfs+json"];
        if op == "upload" {
            args.extend([
                "-X",
                "PUT",
                "-H",
                "Content-Type: application/octet-stream",
                "--data-binary",
                data.as_str(),
            ]);
        }
        let (status, bytes) = request(
            &self.project.base,
            &link[url::Position::BeforePath..],
            &args,
        );
        assert!(matches!(status, 200 | 201));
        if op == "download" {
            assert_eq!(bytes.as_bytes(), data.as_bytes());
        }
        json!({"oid":oid,"size":data.len()})
    }

    fn lost_issue_response(&self, title: &str) {
        let mut client =
            TcpStream::connect(self.project.base.strip_prefix("http://").unwrap()).unwrap();
        client
            .set_read_timeout(Some(std::time::Duration::from_secs(10)))
            .unwrap();
        let token = fs::read_to_string(self.project.account.header.path()).unwrap();
        let body = json!({"title":title}).to_string();
        write!(client,"POST {}/issues HTTP/1.1\r\nHost: {}\r\n{}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
           self.project.path,self.project.base.strip_prefix("http://").unwrap(),token.trim(),body.len(),body).unwrap();
        // Wait for the first byte, then disconnect before reading the HTTP
        // status or object ID. Independent GET and sink evidence are mandatory.
        let mut prefix = [0];
        client.read_exact(&mut prefix).unwrap();
        assert_eq!(prefix, [b'H']);
    }

    pub(super) fn write(&self, kind: Kind, lose_response: bool) {
        let project = &self.project;
        let title = &self.fixture.name;
        match kind {
            Kind::Grant => {
                api(
                    &project.base,
                    &format!("{}/members/{}", project.path, self.peer["id"]),
                    &project.account.header,
                    "PUT",
                    Some(json!({"access_level":30})),
                    200,
                );
            }
            Kind::DeleteBranch => {
                let guard = format!(
                    "--force-with-lease=refs/heads/obsolete:{}",
                    self.fixture.base_sha
                );
                project.account.git(
                    &self.fixture.seed,
                    &["push", &guard, &project.git_url(), ":refs/heads/obsolete"],
                );
            }
            Kind::Package => {
                project.package(Some(title), 201);
            }
            Kind::Lfs => {
                self.lfs("upload");
            }
            Kind::Topic => {
                project.account.git(
                    &self.fixture.seed,
                    &[
                        "push",
                        "--force-with-lease=refs/heads/topic:",
                        &project.git_url(),
                        "refs/heads/topic",
                    ],
                );
            }
            Kind::Review => {
                assert_eq!(
                    project.post(
                        "/merge_requests",
                        json!({"source_branch":"topic","target_branch":"main","title":title}),
                        201
                    )["iid"],
                    1
                );
            }
            Kind::Issue if lose_response => self.lost_issue_response(title),
            Kind::Issue => {
                assert_eq!(
                    project.post("/issues", json!({"title":title}), 201)["iid"],
                    1
                );
            }
            Kind::Delivery => panic!("never redispatch a received event"),
        }
    }

    pub(super) fn read(&self, kind: Kind) -> Value {
        let project = &self.project;
        match kind {
            Kind::Grant => {
                let row = project.get(&format!("/members/{}", self.peer["id"]));
                assert_eq!(row["username"], self.peer["username"]);
                json!({"username":row["username"],"level":row["access_level"]})
            }
            Kind::DeleteBranch | Kind::Topic => {
                let name = if kind == Kind::DeleteBranch {
                    "obsolete"
                } else {
                    "topic"
                };
                let reference = format!("refs/heads/{name}");
                project
                    .refs(&self.fixture.seed)
                    .lines()
                    .filter_map(|line| line.split_once('\t'))
                    .find(|(_, key)| *key == reference)
                    .map_or(Value::Null, |(sha, _)| json!(sha))
            }
            Kind::Package => {
                let packages = project.get("/packages");
                let packages = packages.as_array().unwrap();
                if packages.is_empty() {
                    return Value::Null;
                }
                assert_eq!(packages.len(), 1);
                let bytes = project.package(None, 200);
                json!({"path":super::super::PACKAGE,"sha256":format!("{:x}",Sha256::digest(bytes))})
            }
            Kind::Lfs => self.lfs("download"),
            Kind::Review | Kind::Issue => {
                let path = if kind == Kind::Review {
                    "/merge_requests"
                } else {
                    "/issues"
                };
                let rows = project.get(path);
                let rows = rows.as_array().unwrap();
                if rows.is_empty() {
                    return Value::Null;
                }
                assert_eq!(rows.len(), 1);
                let item = project.get(&format!("{path}/1"));
                assert_eq!(item["iid"], 1);
                assert_eq!(item["author"]["username"], self.fixture.scope.actor);
                let mut value = json!({"iid":item["iid"],"author":item["author"]["username"],"title":item["title"],"state":item["state"]});
                if kind == Kind::Review {
                    value["source"] = item["source_branch"].clone();
                    value["target"] = item["target_branch"].clone();
                    value["sha"] = item["sha"].clone();
                }
                value
            }
            Kind::Delivery => {
                if !self.fixture.sink.exists() {
                    return Value::Null;
                }
                serde_json::from_slice(&fs::read(&self.fixture.sink).unwrap()).unwrap()
            }
        }
    }
}
