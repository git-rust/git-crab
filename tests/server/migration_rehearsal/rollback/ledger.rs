//! An independent client journal for this fixed synthetic workload only.
use serde::{Deserialize, Serialize};
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::io::Write;
use tempfile::NamedTempFile;

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
pub(super) enum Kind {
    Grant,
    DeleteBranch,
    Package,
    Lfs,
    Topic,
    Review,
    Issue,
    Delivery,
}
pub(super) const ORDER: [Kind; 8] = [
    Kind::Grant,
    Kind::DeleteBranch,
    Kind::Package,
    Kind::Lfs,
    Kind::Topic,
    Kind::Review,
    Kind::Issue,
    Kind::Delivery,
];

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
pub(super) struct Scope {
    pub id: i64,
    pub path: String,
    pub actor: String,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Record {
    pub ordinal: usize,
    pub scope: Scope,
    pub kind: Kind,
    pub before: Value,
    pub after: Value,
    pub response_lost: bool,
}

impl Record {
    pub fn missing(&self, observed: &Value) -> Result<bool, &'static str> {
        if self.after == *observed {
            Ok(false)
        } else if self.before == *observed && self.kind != Kind::Delivery {
            Ok(true)
        } else {
            Err("divergent object or unverified delivery")
        }
    }
}

pub(super) struct Ledger {
    file: NamedTempFile,
    digest: Sha256,
    count: usize,
}

impl Ledger {
    pub fn new() -> Self {
        Self {
            file: NamedTempFile::new().unwrap(),
            digest: Sha256::new(),
            count: 0,
        }
    }
    pub fn record(
        &mut self,
        scope: &Scope,
        kind: Kind,
        before: Value,
        after: Value,
        response_lost: bool,
    ) {
        let record = Record {
            ordinal: self.count,
            scope: scope.clone(),
            kind,
            before,
            after,
            response_lost,
        };
        let mut bytes = serde_json::to_vec(&record).unwrap();
        bytes.push(b'\n');
        self.file.write_all(&bytes).unwrap();
        self.file.as_file().sync_data().unwrap();
        self.digest.update(bytes);
        self.count += 1;
    }
    pub fn digest(&self) -> String {
        format!("{:x}", self.digest.clone().finalize())
    }
    pub fn read(&self, scopes: &[Scope]) -> Result<Vec<Record>, &'static str> {
        let bytes = std::fs::read(self.file.path()).map_err(|_| "missing receipt journal")?;
        if format!("{:x}", Sha256::digest(&bytes)) != self.digest() {
            return Err("stale receipt journal");
        }
        let records = serde_json::Deserializer::from_slice(&bytes)
            .into_iter::<Record>()
            .collect::<Result<Vec<_>, _>>()
            .map_err(|_| "unsupported operation")?;
        validate(&records, scopes)?;
        Ok(records)
    }
}

fn validate(records: &[Record], scopes: &[Scope]) -> Result<(), &'static str> {
    if scopes.len() != 2
        || scopes[0].id == scopes[1].id
        || scopes[0].path == scopes[1].path
        || records.len() != scopes.len() * ORDER.len()
    {
        return Err("ambiguous ownership or incomplete replay");
    }
    for (index, record) in records.iter().enumerate() {
        if index != record.ordinal
            || scopes[index / ORDER.len()] != record.scope
            || ORDER[index % ORDER.len()] != record.kind
            || record.before == record.after
            || (record.response_lost && record.kind != Kind::Issue)
        {
            return Err("wrong actor, project, operation or sequence");
        }
    }
    Ok(())
}

#[test]
fn stale_receipts_conflicting_edits_and_ambiguous_ownership_stop_replay() {
    let scopes = [1, 2].map(|id| Scope {
        id,
        path: format!("owner/project{id}"),
        actor: "owner".to_owned(),
    });
    let mut ledger = Ledger::new();
    for scope in &scopes {
        for kind in ORDER {
            ledger.record(scope, kind, Value::Null, Value::from(scope.id), false);
        }
    }
    let mut rows = ledger.read(&scopes).unwrap();
    assert_eq!(rows[0].missing(&Value::Null), Ok(true));
    assert_eq!(rows[0].missing(&Value::from(1)), Ok(false));
    assert!(rows[0].missing(&Value::from(2)).is_err());
    assert!(rows[7].missing(&Value::Null).is_err());
    assert!(validate(&rows, &[scopes[0].clone(), scopes[0].clone()]).is_err());
    rows.swap(0, ORDER.len());
    assert!(validate(&rows, &scopes).is_err());
    rows.swap(0, ORDER.len());
    rows[0].scope.actor = "different".into();
    assert!(validate(&rows, &scopes).is_err());
    std::fs::write(ledger.file.path(), b"{}\n").unwrap();
    assert_eq!(ledger.read(&scopes).unwrap_err(), "stale receipt journal");
}
