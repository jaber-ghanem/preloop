//! The binary's startup contract: validate before binding, serve `HOST:PORT`,
//! and end killed by SIGTERM after a SIGTERM (`gf.deploy.sigterm_drain`).
//! The full process contract is replayed by `process_corpus.rs`.

use std::io::{Read, Write};
use std::net::{TcpListener, TcpStream};
use std::os::unix::process::ExitStatusExt;
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

const BIN: &str = env!("CARGO_BIN_EXE_preloop-gateway");

fn free_port() -> u16 {
    TcpListener::bind("127.0.0.1:0")
        .unwrap()
        .local_addr()
        .unwrap()
        .port()
}

fn gateway(port: &str) -> Command {
    let mut cmd = Command::new(BIN);
    cmd.env_clear()
        .env("PRELOOP_SERVICE_ROLE", "gateway")
        .env("PRELOOP_DISABLE_TELEMETRY", "true")
        .env("HOST", "127.0.0.1")
        .env("PORT", port)
        .stderr(Stdio::piped())
        .stdout(Stdio::null());
    cmd
}

/// Run a command that should exit on its own; kill it if it starts serving.
fn output_within(mut cmd: Command, seconds: u64) -> std::process::Output {
    let mut child = cmd.spawn().unwrap();
    let deadline = Instant::now() + Duration::from_secs(seconds);
    while child.try_wait().unwrap().is_none() {
        if Instant::now() > deadline {
            child.kill().unwrap();
            child.wait().unwrap();
            panic!("the gateway kept running instead of refusing to start");
        }
        std::thread::sleep(Duration::from_millis(50));
    }
    child.wait_with_output().unwrap()
}

fn get(port: u16, path: &str, extra: &str) -> String {
    let deadline = Instant::now() + Duration::from_secs(10);
    loop {
        if let Ok(mut stream) = TcpStream::connect(("127.0.0.1", port)) {
            write!(
                stream,
                "GET {path} HTTP/1.1\r\nhost: x\r\n{extra}connection: close\r\n\r\n"
            )
            .unwrap();
            let mut out = String::new();
            stream.read_to_string(&mut out).unwrap();
            return out;
        }
        assert!(Instant::now() < deadline, "the gateway never listened");
        std::thread::sleep(Duration::from_millis(50));
    }
}

#[test]
fn an_invalid_setting_stops_startup_before_binding() {
    let port = free_port();
    let mut cmd = gateway(&port.to_string());
    cmd.env("HSTS_MAX_AGE", "soon")
        .env("DATABASE_POOL_SIZE", "many");
    let out = output_within(cmd, 10);
    assert_eq!(out.status.code(), Some(1));
    let err = String::from_utf8_lossy(&out.stderr);
    assert!(err.contains("ValueError: HSTS_*"), "{err}");
    assert!(TcpStream::connect(("127.0.0.1", port)).is_err());
}

#[test]
fn a_bad_port_is_refused() {
    let out = output_within(gateway("eighty"), 10);
    assert_eq!(out.status.code(), Some(1));
    assert_eq!(
        String::from_utf8_lossy(&out.stderr),
        "ValueError: invalid literal for int() with base 10: 'eighty'\n"
    );
}

#[test]
fn a_role_other_than_gateway_fails_application_startup() {
    let port = free_port();
    let mut cmd = gateway(&port.to_string());
    cmd.env_remove("PRELOOP_SERVICE_ROLE");
    let out = output_within(cmd, 10);
    assert_eq!(out.status.code(), Some(3));
    let err = String::from_utf8_lossy(&out.stderr);
    assert!(
        err.contains("Application startup failed. Exiting."),
        "{err}"
    );
    assert!(TcpStream::connect(("127.0.0.1", port)).is_err());
}

#[test]
fn production_without_a_secret_key_is_refused_naming_the_reader() {
    let mut cmd = gateway(&free_port().to_string());
    cmd.env("ENVIRONMENT", "production");
    let out = output_within(cmd, 10);
    assert_eq!(out.status.code(), Some(1));
    let err = String::from_utf8_lossy(&out.stderr);
    assert!(err.contains("settings:security.secret_key"), "{err}");
}

#[test]
fn serves_with_hsts_and_dies_by_sigterm() {
    let port = free_port();
    let mut child = gateway(&port.to_string()).spawn().unwrap();
    let plain = get(port, "/api/v1/ping", "");
    assert!(plain.starts_with("HTTP/1.1 200"), "{plain}");
    assert!(!plain.to_lowercase().contains("strict-transport-security"));
    let tls = get(port, "/api/v1/ping", "x-forwarded-proto: https\r\n");
    assert!(
        tls.to_lowercase()
            .contains("strict-transport-security: max-age=31536000"),
        "{tls}"
    );
    let status = Command::new("kill")
        .args(["-TERM", &child.id().to_string()])
        .status()
        .unwrap();
    assert!(status.success());
    let exit = child.wait().unwrap();
    assert_eq!(exit.signal(), Some(15), "{exit:?}");
}
