//! The server and integration fixtures embed the same ordered SQLx migrations.
//! The macro expands to absolute paths under `::sqlx::migrate`. Bind those
//! paths to the core crate here so only the PostgreSQL driver needs migrations.
extern crate sqlx_core as sqlx;

pub use sqlx::migrate::{Migrate, Migrator};

pub const fn migrator() -> Migrator {
    sqlx_macros::migrate!("./migrations")
}
