fn main() {
    // SQLx tracks files already embedded by migrate!(). Watch the directory
    // as well so adding a migration invalidates a cached schema crate.
    println!("cargo::rerun-if-changed=migrations");
}
