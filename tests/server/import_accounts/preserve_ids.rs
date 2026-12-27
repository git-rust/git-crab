use crate::{Postgres, TestProcess, checked, wait_for};
use serde_json::{Value, json};
use std::{
    fs,
    path::Path,
    process::{Command, Output, Stdio},
};

fn sql(db: &Postgres, query: &str) -> String {
    let output = checked(Command::new("psql").args([
        "-XAtqw",
        "-v",
        "ON_ERROR_STOP=1",
        "-d",
        db.dsn.as_str(),
        "-c",
        query,
    ]));
    String::from_utf8(output).unwrap().trim().to_owned()
}

fn state(db: &Postgres) -> String {
    sql(db,"SELECT json_build_array(
       (SELECT json_agg(json_build_array(username,api_id,blocked,external,display_name) ORDER BY username) FROM accounts),
       (SELECT json_agg(json_build_array(id,full_path,personal_owner) ORDER BY id) FROM namespaces),
       (SELECT json_agg(json_build_array(source_instance,source_user,username,restricted) ORDER BY source_instance,source_user) FROM gitlab_account_imports),
       (SELECT count(*) FROM members),(SELECT count(*) FROM group_members))")
}

fn create(db: &Postgres, name: &str) -> i64 {
    assert!(
        db.forge()
            .args(["create-user", name])
            .stdout(Stdio::null())
            .status()
            .unwrap()
            .success()
    );
    sql(db, "SELECT max(api_id) FROM accounts").parse().unwrap()
}

fn restart(db: &mut Postgres, root: &Path) {
    checked(&mut db.stop_command());
    assert!(db.process.0.wait().unwrap().success());
    db.process = TestProcess::start(
        Command::new("postgres")
            .arg("-D")
            .arg(&db.data)
            .arg("-k")
            .arg(root.join("socket"))
            .args(["-p", "5432", "-c", "listen_addresses="]),
        &root.join("pg-restart.log"),
    );
    wait_for(15, "the restarted PostgreSQL instance", || {
        assert!(db.process.0.try_wait().unwrap().is_none());
        Command::new("pg_isready")
            .args(["-d", db.dsn.as_str(), "-t", "1"])
            .output()
            .unwrap()
            .status
            .success()
            .then_some(())
    });
}

fn account(id: i64, name: &str) -> Value {
    json!({"id":id,"username":name,"name":"Imported name","state":"active","user_type":0,"external":false})
}

#[test]
#[ignore = "requires local PostgreSQL executables and Git"]
fn preserves_sparse_account_ids_and_rejects_conflicts_atomically() {
    let root = tempfile::tempdir().unwrap();
    let mut db = Postgres::start(root.path());
    let local = create(&db, "local-owner");
    let original = "SELECT a.api_id,a.display_name,a.external,a.blocked,n.id FROM accounts a
        JOIN namespaces n ON n.personal_owner=a.username WHERE a.username='local-owner'";
    let owner = sql(&db, original);
    sql(
        &db,
        "UPDATE accounts SET color_scheme_id=7 WHERE username='local-owner'",
    );
    let source = root.path().join("accounts.ndjson");
    let aliases = root.path().join("existing.tsv");
    let import = |db: &Postgres,
                  instance: &str,
                  rows: &[Value],
                  alias: Option<(i64, &str)>,
                  strict: bool|
     -> Output {
        let data = rows
            .iter()
            .map(|row| format!("{row}\n"))
            .collect::<String>();
        fs::write(&source, data).unwrap();
        let mut cmd = db.forge();
        cmd.args(["import-accounts", "--source-instance", instance, "--source"])
            .arg(&source);
        if strict {
            cmd.arg("--preserve-source-user-ids");
        }
        if let Some((id, name)) = alias {
            fs::write(&aliases, format!("{id}\t{name}\n")).unwrap();
            cmd.arg("--existing").arg(&aliases);
        }
        cmd.output().unwrap()
    };
    let mut external = account(92003, "reader");
    external["external"] = json!(true);
    let mut blocked = account(4_294_967_301, "historical");
    blocked["state"] = json!("blocked");
    let rows = [
        blocked,
        account(local, "remote-alias"),
        external,
        account(41001, "owner"),
    ];
    let expected =
        format!("{local}\tlocal-owner\n41001\towner\n92003\treader\n4294967301\thistorical\n");
    let replay = |db: &Postgres| {
        let result = import(db, "ce-lab", &rows, Some((local, "local-owner")), true);
        assert!(result.status.success());
        assert_eq!(result.stdout, expected.as_bytes());
    };
    // The same valid import can proceed only after the serving lease is released.
    {
        let (_app, _) = crate::serve(db.forge(), root.path());
        let before = state(&db);
        let busy = import(&db, "ce-lab", &rows, Some((local, "local-owner")), true);
        assert!(!busy.status.success());
        assert!(busy.stdout.is_empty());
        assert_eq!(state(&db), before);
    }
    replay(&db);
    assert_eq!(sql(&db,"SELECT a.username,a.api_id,a.blocked,a.external,i.restricted
       FROM accounts a JOIN gitlab_account_imports i ON a.username=i.username AND a.api_id=i.source_user
       JOIN namespaces n ON n.personal_owner=a.username WHERE i.source_instance='ce-lab'
       ORDER BY a.api_id"),format!("local-owner|{local}|f|f|f\nowner|41001|f|f|f\nreader|92003|f|t|f\nhistorical|4294967301|t|f|t"));
    assert_eq!(sql(&db, original), owner);
    assert_eq!(
        sql(
            &db,
            "SELECT (SELECT count(*) FROM members)+(SELECT count(*) FROM group_members)"
        ),
        "0"
    );
    let saved = state(&db);
    replay(&db);
    assert_eq!(state(&db), saved);
    restart(&mut db, root.path());
    replay(&db);
    assert_eq!(state(&db), saved);
    // An alias preserves its local choice. Fresh imports have no known scheme.
    assert_eq!(
        sql(
            &db,
            "SELECT username,color_scheme_id FROM accounts JOIN gitlab_account_imports USING (username)
             WHERE source_instance='ce-lab' AND color_scheme_id IS NOT NULL"
        ),
        "local-owner|7"
    );

    let reject = |instance: &str, rows: &[Value], alias: Option<(i64, &str)>| {
        let before = state(&db);
        let sequence = "SELECT last_value,is_called FROM accounts_api_id_seq";
        let prior = sql(&db, sequence);
        let result = import(&db, instance, rows, alias, true);
        assert!(!result.status.success());
        assert!(result.stdout.is_empty());
        assert_eq!(state(&db), before);
        assert_eq!(sql(&db, sequence), prior);
    };
    // A different source has no receipt. Its second ID conflicts after a free sparse ID.
    reject(
        "ce-other",
        &[account(50001, "partial"), account(92003, "collision")],
        None,
    );
    reject(
        "ce-alias",
        &[account(99001, "mismatch")],
        Some((99001, "local-owner")),
    );
    reject(
        "ce-max",
        &[account(99002, "partial"), account(i64::MAX, "overflow")],
        None,
    );

    // Check an existing mismatched receipt created by an ordinary import.
    let old = [account(99003, "prior")];
    let ordinary = import(&db, "ce-prior", &old, Some((99003, "local-owner")), false);
    assert!(ordinary.status.success());
    assert_eq!(ordinary.stdout, b"99003\tlocal-owner\n");
    reject("ce-prior", &old, None);

    // A restricted author with an invalid name needs an explicit mapping.
    let mut restricted = account(99005, "invalid.name");
    restricted["state"] = json!("blocked");
    let batch = [account(99004, "ordinary"), restricted];
    reject("ce-author", &batch, None);
    let alias = Some((99005, "old-author"));
    let retry = import(&db, "ce-author", &batch, alias, true);
    assert!(retry.status.success());
    assert_eq!(retry.stdout, b"99004\tordinary\n99005\told-author\n");
    assert_eq!(
        sql(
            &db,
            "SELECT api_id,blocked FROM accounts WHERE username='old-author'"
        ),
        "99005|t"
    );

    let fresh = import(&db, "ce-default", &[account(99006, "fresh")], None, false);
    assert!(fresh.status.success());
    assert_eq!(fresh.stdout, b"99006\tfresh\n");
    let next: i64 = sql(&db, "SELECT api_id FROM accounts WHERE username='fresh'")
        .parse()
        .unwrap();
    assert!(next > 4_294_967_301);
    let low = import(&db, "ce-gap", &[account(40001, "gap")], None, true);
    assert!(low.status.success());
    assert_eq!(low.stdout, b"40001\tgap\n");
    assert_eq!(
        sql(&db, "SELECT api_id FROM accounts WHERE username='gap'"),
        "40001"
    );
    assert!(create(&db, "after-gap") > next);
    assert_eq!(sql(&db, original), owner);

    // An already exhausted sequence fails after the last import row was processed.
    sql(
        &db,
        "SELECT setval('accounts_api_id_seq',9223372036854775807,true)",
    );
    reject("ce-exhausted", &[account(99007, "last-row")], None);
}
