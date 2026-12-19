//! `GET /api/v1/ping`, the liveness probe (`gf.deploy.ping`).
//!
//! Python answers `{"status": "pong", "timestamp": <now>}` without reading
//! the database, unless the request carries a credential: then the
//! restricted CI check in front of every route reads it first (not ported
//! yet; it waits for T1.x). The timestamp is `datetime.now(UTC).isoformat()`.

use std::fmt::Write as _;
use std::sync::Arc;
use std::time::{SystemTime, UNIX_EPOCH};

use axum::{
    Router,
    extract::State,
    http::StatusCode,
    response::{IntoResponse, Response},
    routing::get,
};
use serde_json::json;

use crate::starlette::Route;

/// Where "now" comes from, so a test can fix it.
pub type Clock = Arc<dyn Fn() -> SystemTime + Send + Sync>;

/// The wall clock.
#[must_use]
pub fn system_clock() -> Clock {
    Arc::new(SystemTime::now)
}

/// Days since 1970-01-01 to a civil date (Howard Hinnant's algorithm).
const fn civil_from_days(days: i64) -> (i64, i64, i64) {
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z.rem_euclid(146_097);
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let year = yoe + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = doy - (153 * mp + 2) / 5 + 1;
    let month = if mp < 10 { mp + 3 } else { mp - 9 };
    (if month <= 2 { year + 1 } else { year }, month, day)
}

/// `datetime.isoformat()` of an aware UTC instant: microseconds are written
/// only when non-zero, and the offset is `+00:00`.
#[must_use]
pub fn utc_isoformat(at: SystemTime) -> String {
    let (secs, micros) = match at.duration_since(UNIX_EPOCH) {
        Ok(d) => (i64::try_from(d.as_secs()).unwrap_or(0), d.subsec_micros()),
        // Before 1970: not a clock this gateway will see; clamp.
        Err(_) => (0, 0),
    };
    let (year, month, day) = civil_from_days(secs.div_euclid(86_400));
    let rem = secs.rem_euclid(86_400);
    let mut out = format!(
        "{year:04}-{month:02}-{day:02}T{:02}:{:02}:{:02}",
        rem / 3600,
        rem % 3600 / 60,
        rem % 60
    );
    if micros != 0 {
        let _ = write!(out, ".{micros:06}");
    }
    out.push_str("+00:00");
    out
}

/// The probe as Starlette lists it.
pub const ROUTE: Route = Route {
    path: "/api/v1/ping",
    methods: &["GET"],
};

async fn ping(State(clock): State<Clock>) -> Response {
    let body = json!({"status": "pong", "timestamp": utc_isoformat(clock())});
    crate::starlette::response(
        StatusCode::OK,
        &[],
        &body.to_string(),
        Some("application/json"),
    )
    .into_response()
}

/// The probe route, reading time from `clock`.
pub fn routes(clock: Clock) -> Router {
    Router::new().route(ROUTE.path, get(ping)).with_state(clock)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::Duration;

    fn at(secs: u64, micros: u32) -> SystemTime {
        UNIX_EPOCH + Duration::new(secs, micros * 1000)
    }

    #[test]
    fn formats_like_python_isoformat() {
        assert_eq!(utc_isoformat(at(0, 0)), "1970-01-01T00:00:00+00:00");
        assert_eq!(
            utc_isoformat(at(1_766_142_896, 123_456)),
            "2025-12-19T11:14:56.123456+00:00"
        );
        // 2024-02-29 is a leap day.
        assert_eq!(
            utc_isoformat(at(1_709_208_000, 5)),
            "2024-02-29T12:00:00.000005+00:00"
        );
        assert_eq!(
            utc_isoformat(at(951_782_400, 0)),
            "2000-02-29T00:00:00+00:00"
        );
    }
}
