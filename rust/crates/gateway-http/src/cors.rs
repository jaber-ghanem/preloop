//! The gateway's CORS answers (T2.3).
//!
//! Python mounts Starlette's `CORSMiddleware` with fixed settings (see
//! `create_app`): credentials allowed, every method and header, one exposed
//! header, a 600 second preflight cache, and an origin list that is the two
//! local console origins unless `DEV_MODE` or `ALLOW_ALL_ORIGINS` is set. This
//! module is that middleware's decision logic for exactly those settings,
//! without HTTP types so the recorded corpus can replay it; a tower layer
//! wraps it when routes are wired.

/// The two console origins allowed when no switch is set.
pub const DEFAULT_ORIGINS: [&str; 2] = ["http://localhost:5173", "http://127.0.0.1:5173"];
/// The one response header browser adapters may read.
pub const EXPOSED_HEADER: &str = "X-Preloop-Runtime-Session-Id";
/// The methods Starlette's `allow_methods=["*"]` expands to.
pub const ALL_METHODS: [&str; 8] = [
    "DELETE", "GET", "HEAD", "OPTIONS", "PATCH", "POST", "PUT", "QUERY",
];
const PREFLIGHT_VARY: &str = "Origin, Access-Control-Request-Method, Access-Control-Request-Headers, Access-Control-Request-Private-Network";
const MAX_AGE: &str = "600";

/// Which origins may call the gateway from a browser.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Origins {
    /// Every origin (`*`); credentialed answers still echo the origin.
    All,
    /// Exactly these origins, compared as strings.
    Listed(Vec<String>),
}

/// What the middleware does with one request.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum CorsDecision {
    /// Answer a preflight here; the request never reaches a route.
    Preflight {
        /// `200`, or `400` when the origin, method, headers or private-network
        /// request is refused.
        status: u16,
        /// Response headers, lower-case names not guaranteed: as Starlette writes them.
        headers: Vec<(String, String)>,
        /// `OK` or `Disallowed CORS <failures>`.
        body: String,
    },
    /// Let the route answer, then set these headers on its response and
    /// append `Origin` to `Vary`.
    Simple {
        /// Headers to set (replacing any of the same name).
        set: Vec<(String, String)>,
    },
}

/// The gateway's CORS policy.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CorsPolicy {
    origins: Origins,
}

impl CorsPolicy {
    /// A policy for an explicit origin set.
    #[must_use]
    pub const fn new(origins: Origins) -> Self {
        Self { origins }
    }

    /// The policy `create_app` builds: all origins when `dev_mode` or
    /// `allow_all_origins` is set, the console origins otherwise.
    #[must_use]
    pub fn from_flags(dev_mode: bool, allow_all_origins: bool) -> Self {
        if dev_mode || allow_all_origins {
            Self::new(Origins::All)
        } else {
            Self::new(Origins::Listed(
                DEFAULT_ORIGINS.iter().map(|o| (*o).to_owned()).collect(),
            ))
        }
    }

    /// The origin set this policy allows.
    #[must_use]
    pub const fn origins(&self) -> &Origins {
        &self.origins
    }

    fn is_allowed(&self, origin: &str) -> bool {
        match &self.origins {
            Origins::All => true,
            Origins::Listed(list) => list.iter().any(|o| o == origin),
        }
    }

    /// Decide one request. `header` looks a request header up by lower-case name.
    #[must_use]
    pub fn decide(&self, method: &str, header: &dyn Fn(&str) -> Option<String>) -> CorsDecision {
        let origin = header("origin");
        let Some(origin) = origin else {
            return self.simple(None);
        };
        if method == "OPTIONS"
            && let Some(requested_method) = header("access-control-request-method")
        {
            return self.preflight(&origin, &requested_method, header);
        }
        self.simple(Some(&origin))
    }

    fn preflight(
        &self,
        origin: &str,
        requested_method: &str,
        header: &dyn Fn(&str) -> Option<String>,
    ) -> CorsDecision {
        let mut headers: Vec<(String, String)> = vec![
            ("Vary".into(), PREFLIGHT_VARY.into()),
            (
                "Access-Control-Allow-Methods".into(),
                ALL_METHODS.join(", "),
            ),
            ("Access-Control-Max-Age".into(), MAX_AGE.into()),
            ("Access-Control-Allow-Credentials".into(), "true".into()),
        ];
        let mut failures: Vec<&str> = Vec::new();
        if self.is_allowed(origin) {
            headers.push(("Access-Control-Allow-Origin".into(), origin.to_owned()));
        } else {
            failures.push("origin");
        }
        if !ALL_METHODS.contains(&requested_method) {
            failures.push("method");
        }
        // Every header is allowed, so a requested list is mirrored back.
        if let Some(requested) = header("access-control-request-headers") {
            headers.push(("Access-Control-Allow-Headers".into(), requested));
        }
        // Private-network access is never allowed.
        if header("access-control-request-private-network").is_some() {
            failures.push("private-network");
        }
        let (status, body) = if failures.is_empty() {
            (200, "OK".to_owned())
        } else {
            (400, format!("Disallowed CORS {}", failures.join(", ")))
        };
        headers.push(("content-type".into(), "text/plain; charset=utf-8".into()));
        CorsDecision::Preflight {
            status,
            headers,
            body,
        }
    }

    fn simple(&self, origin: Option<&str>) -> CorsDecision {
        let mut set = Vec::new();
        if let Some(origin) = origin {
            if self.origins == Origins::All {
                set.push(("Access-Control-Allow-Origin".into(), "*".into()));
            }
            set.push(("Access-Control-Allow-Credentials".into(), "true".into()));
            set.push((
                "Access-Control-Expose-Headers".into(),
                EXPOSED_HEADER.into(),
            ));
            // Credentials are allowed, so the origin is echoed, never `*`.
            if self.is_allowed(origin) {
                set.retain(|(k, _)| k != "Access-Control-Allow-Origin");
                set.push(("Access-Control-Allow-Origin".into(), origin.to_owned()));
            }
        }
        CorsDecision::Simple { set }
    }
}
