//! Entry point for the Preloop Rust gateway: a drop-in for
//! `python -m preloop.server` running `PRELOOP_SERVICE_ROLE=gateway`.
//!
//! Startup follows the Python process step by step (recorded in
//! `backend/tests/fixtures/gateway_process/`):
//!
//! 1. the arguments, as `argparse` reads them (errors exit 2);
//! 2. `LOG_LEVEL` and `ROOT_LOG_LEVEL` (`configure_logging`), then `HOST`
//!    and `PORT`; then `.env` and every setting (uvicorn importing the app).
//!    A failure here prints the exception lines Python's traceback ends
//!    with and exits 1, before anything is logged or bound;
//! 3. uvicorn's lifecycle records; a role other than `gateway` fails
//!    application startup (exit 3);
//! 4. binding (a failure is logged, exit 3), serving, and the shutdown
//!    sequence of [`gateway_http::serve`]. The process then ends as uvicorn
//!    ends it: killed by a SIGTERM it caught, or exit 0 after a SIGINT.
//!
//! `--version` (alone) prints build provenance; Python has no such flag.

mod args;

use std::process::ExitCode;
use std::string::FromUtf8Error;
use std::sync::Arc;
use std::time::Duration;

use gateway_core::config::{
    ConfigError, Env, Port, ServerConfig, StartupError, Validated, service_role, validate,
};
use gateway_core::pylog::{self, CRITICAL, ERROR, INFO, Logger, WARNING};
use gateway_http::backend::Backend;
use gateway_http::layer::Gateway;
use gateway_http::middleware::GatewayMiddleware;
use gateway_http::native::NativeConfig;
use gateway_http::proxy::TrustedHosts;
use gateway_http::serve::{Signal, Signals, bind, serve};

use args::{Exit, HELP, USAGE};

/// Hard cap on the drain, in seconds, when `GATEWAY_DRAIN_CAP_SECONDS` is set.
/// Unset means no cap, like uvicorn.
const DRAIN_CAP_ENV: &str = "GATEWAY_DRAIN_CAP_SECONDS";

/// uvicorn's `STARTUP_FAILURE`.
const STARTUP_FAILURE: u8 = 3;

/// What the settings stage produced.
struct Settings {
    validated: Validated,
    middleware: GatewayMiddleware,
    drain_cap: Option<Duration>,
    backend: Option<Arc<Backend>>,
    native: Option<NativeConfig>,
}

/// The lines Python prints for an exception that escapes startup, frames
/// left out.
fn fail(lines: &[String]) -> ExitCode {
    for line in lines {
        eprintln!("{line}");
    }
    ExitCode::FAILURE
}

/// `str(UnicodeDecodeError)` for a `.env` that is not UTF-8.
fn decode_error(error: &FromUtf8Error) -> String {
    let bytes = error.as_bytes();
    let utf8 = error.utf8_error();
    let start = utf8.valid_up_to();
    let (length, reason) = match utf8.error_len() {
        Some(length) => {
            let lead = bytes[start];
            let reason = if (0xC2..=0xF4).contains(&lead) {
                "invalid continuation byte"
            } else {
                "invalid start byte"
            };
            (length, reason)
        }
        None => (bytes.len() - start, "unexpected end of data"),
    };
    let what = if length == 1 {
        format!("byte 0x{:02x} in position {start}", bytes[start])
    } else {
        format!("bytes in position {start}-{}", start + length - 1)
    };
    format!("UnicodeDecodeError: 'utf-8' codec can't decode {what}: {reason}")
}

/// The exception line for a `.env` Python cannot read.
fn dotenv_error(error: &std::io::Error) -> String {
    if let Some(decode) = error
        .get_ref()
        .and_then(|inner| inner.downcast_ref::<FromUtf8Error>())
    {
        return decode_error(decode);
    }
    match error.raw_os_error() {
        Some(code) => {
            let text = std::io::Error::from_raw_os_error(code).to_string();
            let text = text
                .rfind(" (os error ")
                .map_or(text.as_str(), |cut| &text[..cut]);
            let class = match error.kind() {
                std::io::ErrorKind::PermissionDenied => "PermissionError",
                std::io::ErrorKind::IsADirectory => "IsADirectoryError",
                _ => "OSError",
            };
            format!("{class}: [Errno {code}] {text}: '.env'")
        }
        None => format!("OSError: {error}"),
    }
}

/// The exception lines for settings Python refuses. Python stops at the
/// first; every one is listed here, so a deployment fixes them in one go.
fn settings_errors(errors: &[StartupError]) -> Vec<String> {
    let validation: Vec<&StartupError> = errors
        .iter()
        .filter(|e| e.error == ConfigError::Validation)
        .collect();
    let mut lines = Vec::new();
    if !validation.is_empty() {
        let n = validation.len();
        lines.push(format!(
            "pydantic_core._pydantic_core.ValidationError: {n} validation error{} for Settings",
            if n == 1 { "" } else { "s" }
        ));
        lines.extend(validation.iter().map(|e| e.reader.to_owned()));
    }
    for error in errors.iter().filter(|e| e.error != ConfigError::Validation) {
        let class = match error.error {
            ConfigError::Settings => "pydantic_settings.exceptions.SettingsError",
            _ => "ValueError",
        };
        lines.push(format!("{class}: {}", error.reader));
    }
    lines
}

fn settings(env: &Env) -> Result<Settings, Vec<String>> {
    let mut problems = Vec::new();
    let validated = validate(env).unwrap_or_else(|errors| {
        problems = settings_errors(&errors);
        Validated::default()
    });
    let middleware = GatewayMiddleware::from_env(env)
        .map_err(|e| problems.push(format!("{}: HSTS_*", e.python_class())))
        .ok();
    let drain_cap = env.get(DRAIN_CAP_ENV).and_then(|raw| {
        raw.trim().parse().map(Duration::from_secs).map_or_else(
            |_| {
                problems.push(format!("ValueError: {DRAIN_CAP_ENV}"));
                None
            },
            Some,
        )
    });
    let backend = Backend::from_env(env)
        .map_err(|e| problems.push(format!("ValueError: {}", e.0)))
        .ok()
        .flatten();
    let native = NativeConfig::from_env(env)
        .map_err(|e| problems.push(format!("ValueError: {}", e.0)))
        .ok()
        .flatten();
    match middleware {
        Some(middleware) if problems.is_empty() => Ok(Settings {
            validated,
            middleware,
            drain_cap,
            backend,
            native,
        }),
        _ => Err(problems),
    }
}

/// The Python logger a reader's warning comes from, and whether this
/// process logs it at startup. The pool helpers log through loguru when a
/// pool is created; the gateway creates none yet, so those stay silent.
fn warning_logger(reader: &str) -> Option<&str> {
    if reader.starts_with("settings:") {
        return Some("preloop.config");
    }
    let module = reader
        .strip_prefix("call:")
        .and_then(|rest| rest.split(':').next())?;
    (module != "preloop.models.db.session").then_some(module)
}

fn log_warnings(logger: Logger, validated: &Validated) {
    for warning in &validated.warnings {
        let Some(name) = warning_logger(warning.reader) else {
            continue;
        };
        // `security.secret_key`'s placeholder banner is `logger.critical`.
        let level = if warning.message.starts_with("=====") {
            CRITICAL
        } else {
            WARNING
        };
        // Python's own text: the readers mask secrets themselves.
        logger.log(name, level, &warning.message, &[]);
    }
}

/// `host:port` as uvicorn's started message prints it.
fn running_url(host: &str, port: u16) -> String {
    if host.contains(':') {
        format!("http://[{host}]:{port}")
    } else {
        format!("http://{host}:{port}")
    }
}

/// End the process as `uvicorn.run` ends: the caught signals are raised
/// again, the last first; SIGTERM's default action kills the process and a
/// SIGINT's `KeyboardInterrupt` is swallowed.
fn exit_after(signals: &[Signal]) -> ExitCode {
    if let Some(Signal::Term) = signals.last() {
        let _ = signal_hook::low_level::emulate_default_handler(signal_hook::consts::SIGTERM);
        return ExitCode::from(143);
    }
    ExitCode::SUCCESS
}

async fn run(
    env: &Env,
    server: ServerConfig,
    settings: Settings,
    logger: Logger,
    debug: bool,
) -> ExitCode {
    let signals = match Signals::os() {
        Ok(signals) => signals,
        Err(e) => return fail(&[format!("OSError: {e}")]),
    };
    let pid = std::process::id();
    logger.uvicorn(
        INFO,
        &format!("Started server process [{pid}]"),
        Some(&format!(
            "Started server process [\u{1b}[36m{pid}\u{1b}[0m]"
        )),
    );
    logger.uvicorn(INFO, "Waiting for application startup.", None);
    let role = service_role(env);
    if role != "gateway" {
        logger.uvicorn(
            ERROR,
            &format!(
                "PRELOOP_SERVICE_ROLE={}: this server runs only the gateway role; set PRELOOP_SERVICE_ROLE=gateway",
                pylog::repr(&role)
            ),
            None,
        );
        logger.uvicorn(ERROR, "Application startup failed. Exiting.", None);
        return ExitCode::from(STARTUP_FAILURE);
    }
    logger.uvicorn(INFO, "Application startup complete.", None);
    let Port::Number(port) = server.port else {
        return fail(&["OverflowError: bind(): port must be 0-65535.".to_owned()]);
    };
    let bound = match bind(&server.host, port).await {
        Ok(bound) => bound,
        Err(message) => {
            logger.uvicorn(ERROR, &message, None);
            logger.uvicorn(INFO, "Waiting for application shutdown.", None);
            logger.uvicorn(INFO, "Application shutdown complete.", None);
            return ExitCode::from(STARTUP_FAILURE);
        }
    };
    let url = running_url(&server.host, if port == 0 { bound.port() } else { port });
    logger.uvicorn(
        INFO,
        &format!("Uvicorn running on {url} (Press CTRL+C to quit)"),
        Some(&format!(
            "Uvicorn running on \u{1b}[1m{url}\u{1b}[0m (Press CTRL+C to quit)"
        )),
    );
    let routes = gateway_http::app();
    // Native routes need a backend to fall back on.
    let native = settings
        .backend
        .as_ref()
        .and(settings.native.as_ref())
        .map(NativeConfig::open);
    let gateway = Gateway::new(routes.router, routes.routes, settings.middleware)
        .with_backend(settings.backend)
        .with_native(native);
    // uvicorn reads `os.environ`, not `.env`.
    let trusted = TrustedHosts::parse(
        &env.get("FORWARDED_ALLOW_IPS")
            .unwrap_or_else(|| "127.0.0.1".to_owned()),
    );
    match serve(bound, gateway, trusted, signals, logger, settings.drain_cap).await {
        // `--debug` runs uvicorn's reloader, which exits 0 on a signal.
        Ok(_) if debug => ExitCode::SUCCESS,
        Ok(stopped) => exit_after(&stopped.signals),
        Err(e) => fail(&[format!("OSError: {e}")]),
    }
}

fn main() -> ExitCode {
    let words: Vec<String> = std::env::args_os()
        .skip(1)
        .map(|a| a.to_string_lossy().into_owned())
        .collect();
    if let [only] = words.as_slice()
        && (only == "--version" || only == "-V")
    {
        println!("{}", gateway_core::build_info());
        return ExitCode::SUCCESS;
    }
    let parsed = match args::parse(&words) {
        Ok(parsed) => parsed,
        Err(Exit::Help) => {
            print!("{HELP}");
            return ExitCode::SUCCESS;
        }
        Err(Exit::Error(message)) => {
            eprintln!("{USAGE}\nserver.py: error: {message}");
            return ExitCode::from(2);
        }
    };
    let env = Env::process_vars();
    let logger = match pylog::levels(&env) {
        Ok(levels) => Logger::new(levels),
        Err(lines) => return fail(&lines),
    };
    let server = match ServerConfig::resolve(&env, parsed.host.as_deref(), parsed.port) {
        Ok(server) => server,
        Err(line) => return fail(&[line]),
    };
    // `--init-test-data` seeds the database in the API role's lifespan; the
    // gateway role ignores it.
    let _ = parsed.init_test_data;
    let env = match env.with_dotenv_file() {
        Ok(env) => env,
        Err(e) => return fail(&[dotenv_error(&e)]),
    };
    let settings = match settings(&env) {
        Ok(settings) => settings,
        Err(lines) => return fail(&lines),
    };
    log_warnings(logger, &settings.validated);
    let runtime = match tokio::runtime::Builder::new_multi_thread()
        .enable_all()
        .build()
    {
        Ok(runtime) => runtime,
        Err(e) => return fail(&[format!("OSError: {e}")]),
    };
    runtime.block_on(run(&env, server, settings, logger, parsed.debug))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_non_utf8_env_file_reads_like_python() {
        let cases: &[(&[u8], &str)] = &[
            (
                b"\xff",
                "can't decode byte 0xff in position 0: invalid start byte",
            ),
            (
                b"A=\xc3(",
                "can't decode byte 0xc3 in position 2: invalid continuation byte",
            ),
            (
                b"\xf0\x9f(",
                "can't decode bytes in position 0-1: invalid continuation byte",
            ),
            (
                b"ok\xe2\x82",
                "can't decode bytes in position 2-3: unexpected end of data",
            ),
            (
                b"\xe2",
                "can't decode byte 0xe2 in position 0: unexpected end of data",
            ),
        ];
        for (bytes, expected) in cases {
            let error = String::from_utf8(bytes.to_vec()).unwrap_err();
            assert_eq!(
                decode_error(&error),
                format!("UnicodeDecodeError: 'utf-8' codec {expected}"),
                "{bytes:?}"
            );
        }
    }

    #[test]
    fn warnings_keep_their_python_logger() {
        assert_eq!(
            warning_logger("settings:database.url"),
            Some("preloop.config")
        );
        assert_eq!(
            warning_logger("call:preloop.models.sentry:_profiles_sample_rate"),
            Some("preloop.models.sentry")
        );
        assert_eq!(
            warning_logger("call:preloop.models.db.session:_request_pool_kwargs|SYNC"),
            None
        );
        assert_eq!(warning_logger("probe:side_engines"), None);
    }

    #[test]
    fn ipv6_hosts_are_bracketed_in_the_started_line() {
        assert_eq!(running_url("::", 8000), "http://[::]:8000");
        assert_eq!(running_url("", 1), "http://:1");
        assert_eq!(running_url("localhost", 2), "http://localhost:2");
    }
}
