use sha2::{Digest, Sha256};
use sqlx::PgConnection;
use uuid::Uuid;

pub(in crate::v4) const LIMIT: usize = 100 * 1024 * 1024;
const CHUNK: usize = 256 * 1024;

pub(super) struct Writer {
    pub(super) id: i64,
    size: usize,
    hash: Sha256,
    index: i32,
    pending: Vec<u8>,
    header: Vec<u8>,
}
impl Writer {
    pub(super) async fn new(
        conn: &mut PgConnection,
        project: Uuid,
        secret: &str,
        name: &str,
        actor: Option<&str>,
    ) -> sqlx::Result<Self> {
        let id = sqlx::query_scalar("INSERT INTO project_uploads(project_id,secret,filename,uploaded_by) VALUES($1,$2,$3,$4) RETURNING id")
            .bind(project).bind(secret).bind(name).bind(actor).fetch_one(conn).await?;
        Ok(Self::empty(id))
    }
    pub(super) async fn group(
        conn: &mut PgConnection,
        group: i64,
        secret: &str,
        name: &str,
        actor: &str,
    ) -> sqlx::Result<Self> {
        let id = sqlx::query_scalar("INSERT INTO project_uploads(group_id,secret,filename,uploaded_by) VALUES($1,$2,$3,$4) RETURNING id")
            .bind(group).bind(secret).bind(name).bind(actor).fetch_one(conn).await?;
        Ok(Self::empty(id))
    }
    fn empty(id: i64) -> Self {
        Self {
            id,
            hash: Sha256::new(),
            size: 0,
            index: 0,
            pending: Vec::with_capacity(CHUNK),
            header: Vec::with_capacity(16),
        }
    }
    pub(super) fn fits(&self, more: usize) -> bool {
        more <= LIMIT - self.size
    }
    pub(super) async fn write(
        &mut self,
        conn: &mut PgConnection,
        mut data: &[u8],
    ) -> sqlx::Result<()> {
        self.size += data.len();
        self.hash.update(data);
        self.header
            .extend_from_slice(&data[..data.len().min(16 - self.header.len())]);
        while !data.is_empty() {
            let take = (CHUNK - self.pending.len()).min(data.len());
            self.pending.extend_from_slice(&data[..take]);
            data = &data[take..];
            if self.pending.len() == CHUNK {
                self.flush(conn).await?;
            }
        }
        Ok(())
    }
    async fn flush(&mut self, conn: &mut PgConnection) -> sqlx::Result<()> {
        if !self.pending.is_empty() {
            sqlx::query(
                "INSERT INTO project_upload_chunks(upload_id,chunk_no,contents) VALUES($1,$2,$3)",
            )
            .bind(self.id)
            .bind(self.index)
            .bind(&self.pending)
            .execute(conn)
            .await?;
            self.index += 1;
            self.pending.clear();
        }
        Ok(())
    }
    pub(super) async fn finish(mut self, conn: &mut PgConnection) -> sqlx::Result<()> {
        self.flush(conn).await?;
        sqlx::query("UPDATE project_uploads SET size=$2,file_header=$3,sha256=$4 WHERE id=$1")
            .bind(self.id)
            .bind(self.size as i64)
            .bind(self.header)
            .bind(self.hash.finalize().as_slice())
            .execute(conn)
            .await?;
        Ok(())
    }
}
