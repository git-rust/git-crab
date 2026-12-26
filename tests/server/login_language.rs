use super::{Postgres, checked, header_value, request, request_with_headers, serve, wait_for};
use std::{fs, os::unix::fs::PermissionsExt};

const ORIGIN: &str = "http://localhost";
const ENTRIES: [&str; 2] = ["pages.sessions.new.", "pages.registrations.new."];

fn scripts(page: &str) -> Vec<&str> {
    page.split(r#"<script defer src=""#)
        .skip(1)
        .map(|script| script.split_once('"').unwrap().0)
        .collect()
}

#[test]
#[ignore = "requires local PostgreSQL executables and curl"]
fn every_signed_out_form_loads_the_language_switcher() {
    let root = tempfile::Builder::new()
        .prefix("forge-login-language-")
        .tempdir()
        .unwrap();
    let postgres = Postgres::start(root.path());
    let mut command = postgres.forge();
    // Passkeys need HTTPS or localhost.
    command.env("FORGE_PUBLIC_URL", ORIGIN);
    let (_app, base) = serve(command, root.path());

    let (_, sign_in) = request(&base, "/users/sign_in", &[]);
    let switcher = scripts(&sign_in)
        .into_iter()
        .find(|path| {
            request(&base, path, &[])
                .1
                .contains(r#"querySelector(".js-language-switcher")"#)
        })
        .expect("a sign-in script mounts the language switcher");

    let token = "a".repeat(64);
    let reset_link = format!("/users/password/edit?reset_password_token={token}");
    let forms = [
        ("/users/sign_in", "sessions:new", 200),
        ("/users/sign_up", "registrations:new", 200),
        ("/users/password/new", "passwords:new", 200),
        ("/users/password/new?notice=sent", "passwords:new", 200),
        (&reset_link, "passwords:edit", 200),
        ("/users/password/edit", "passwords:new", 422),
        ("/users/unlock/new", "devise:unlocks:new", 200),
        (
            "/users/unlock/new?notice=expired",
            "devise:unlocks:new",
            422,
        ),
        (
            "/users/passkeys/sign_in?remember_me=0",
            "sessions:passkeys",
            200,
        ),
    ];
    let headers_file = root.path().join("headers");
    for (path, id, expected) in forms {
        for language in ["en", "ru"] {
            let cookie = format!("preferred_language={language}");
            let (status, headers, page) =
                request_with_headers(&base, path, &["--cookie", &cookie], &headers_file);
            let context = format!("{path} {id} {language}");
            assert_eq!(status, expected, "{context}");
            assert!(page.contains(&format!(r#"data-page="{id}""#)), "{context}");
            let locale = format!(r#"data-gitlab-ui-locale="{language}""#);
            assert!(page.contains(&locale), "{context}");
            assert_eq!(page.matches(r#"class="js-language-switcher""#).count(), 1);
            for locale in ["en", "ru"] {
                assert!(
                    page.contains(&format!(r#"{{"value":"{locale}","#)),
                    "{context}"
                );
            }

            let scripts = scripts(&page);
            assert!(scripts.contains(&switcher), "{context} misses {switcher}");
            let mounts = |script: &&&str| ENTRIES.iter().any(|entry| script.contains(entry));
            assert_eq!(scripts.iter().filter(mounts).count(), 1, "{context}");

            assert_eq!(header_value(&headers, "cache-control"), Some("no-store"));
            assert_eq!(page.contains(&token), path == reset_link, "{context}");
            if path == reset_link {
                assert_eq!(
                    header_value(&headers, "referrer-policy"),
                    Some("strict-origin")
                );
                assert!(!headers.contains(&token));
            }
        }
    }
}

// The language switcher reloads the page, so a page that answers a POST would repeat it.
#[test]
#[ignore = "requires local PostgreSQL executables and curl"]
fn signed_out_submissions_end_in_a_page_that_reloads_safely() {
    let root = tempfile::Builder::new()
        .prefix("forge-login-reload-")
        .tempdir()
        .unwrap();
    let postgres = Postgres::start(root.path());
    let password_file = root.path().join("password");
    fs::write(&password_file, uuid::Uuid::new_v4().simple().to_string()).unwrap();
    checked(postgres.forge().args(["create-user", "alice"]));
    checked(
        postgres
            .forge()
            .args(["set-primary-email", "alice", "alice@example.test"]),
    );
    checked(
        postgres
            .forge()
            .args(["set-password", "alice"])
            .stdin(fs::File::open(&password_file).unwrap()),
    );
    let mailer = root.path().join("sendmail");
    let mailbox = root.path().join("mailbox");
    fs::write(
        &mailer,
        "#!/bin/sh\numask 077\ncat > \"$FORGE_TEST_MAIL.tmp\" && mv \"$FORGE_TEST_MAIL.tmp\" \"$FORGE_TEST_MAIL\"\n",
    )
    .unwrap();
    fs::set_permissions(&mailer, fs::Permissions::from_mode(0o700)).unwrap();
    let mut command = postgres.forge();
    command
        .env("FORGE_PUBLIC_URL", ORIGIN)
        .env("FORGE_SENDMAIL", &mailer)
        .env("FORGE_TEST_MAIL", &mailbox);
    let (_app, base) = serve(command, root.path());

    let headers_file = root.path().join("headers");
    let jar = root.path().join("jar").to_str().unwrap().to_owned();
    let origin = format!("Origin: {ORIGIN}");
    let submit = |path: &str, fields: &[&str]| {
        let mut options = vec!["--cookie", &jar, "--cookie-jar", &jar, "--header", &origin];
        options.extend(fields.iter().flat_map(|field| ["--data-urlencode", field]));
        let (status, headers, body) = request_with_headers(&base, path, &options, &headers_file);
        assert_eq!(status, 303, "unexpected status of a submission");
        assert!(body.is_empty(), "a submission rendered a page");
        header_value(&headers, "location").unwrap().to_owned()
    };
    let load = |path: &str, language: &str| {
        let language = format!("preferred_language={language}");
        request(
            &base,
            path,
            &[
                "--cookie",
                &jar,
                "--cookie-jar",
                &jar,
                "--cookie",
                &language,
            ],
        )
    };
    let reloads = |path: &str, expected: u16, english: &str, russian: &str| {
        for (language, message) in [("en", english), ("ru", russian), ("en", english)] {
            let (status, page) = load(path, language);
            assert_eq!(status, expected, "unexpected {language} status");
            assert!(page.contains(message), "missing {language} message");
        }
    };

    const REQUEST: &str = "/users/password/new?notice=sent";
    const EDIT: &str = "/users/password/edit";
    for email in ["missing@example.test", "alice@example.test"] {
        let field = format!("user[email]={email}");
        assert_eq!(submit("/users/password", &[&field]), REQUEST);
    }
    let token = wait_for(15, "password reset instructions", || {
        let mail = fs::read_to_string(&mailbox).ok()?;
        let link = mail.split_once("reset_password_token=")?.1;
        Some(link.lines().next()?.to_owned())
    });
    fs::remove_file(&mailbox).unwrap();
    reloads(
        REQUEST,
        200,
        "you will receive a password recovery link",
        "вы получите ссылку для восстановления пароля",
    );

    let saved = format!("user[reset_password_token]={token}");
    let mismatch = [
        "_method=put",
        &saved,
        "user[password]=a long first password",
        "user[password_confirmation]=a long second password",
    ];
    assert_eq!(submit("/users/password", &mismatch), EDIT);
    reloads(
        EDIT,
        422,
        "Enter matching passwords",
        "Введите одинаковые пароли",
    );
    assert!(load(EDIT, "en").1.contains(&token));

    let accepted = [
        "_method=put",
        &saved,
        "user[password]=a long first password",
        "user[password_confirmation]=a long first password",
    ];
    assert_eq!(submit("/users/password", &accepted), "/users/sign_in");
    assert!(!load(EDIT, "en").1.contains(&token));
    assert_eq!(submit("/users/password", &accepted), EDIT);
    reloads(
        EDIT,
        422,
        "Reset password token is invalid",
        "Ссылка недействительна",
    );
    assert!(!mailbox.exists(), "a page load sent another message");

    let expired = submit("/users/unlock", &["user[email]=alice@example.test"]);
    assert_eq!(expired, "/users/unlock/new?notice=expired");

    let passkey = submit("/users/passkeys/sign_in", &["remember_me=1"]);
    assert_eq!(passkey, "/users/passkeys/sign_in?remember_me=1");
    let (_, prompt) = load(&passkey, "en");
    assert!(prompt.contains("webauthn-options"));
    assert!(prompt.contains(r#"data-remember-me="1""#));
    for (language, retry) in [("ru", "Попробовать снова"), ("en", "Try again")] {
        let (status, page) = load(&passkey, language);
        assert_eq!(status, 200);
        assert!(!page.contains("webauthn-options"), "{language} restarts");
        assert!(page.contains(r#"name="remember_me" value="1""#));
        assert!(page.contains(retry), "missing {language} retry");
    }
}
