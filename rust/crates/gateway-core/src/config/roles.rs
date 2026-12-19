//! What a service role is allowed to do (`preloop.services.service_roles`).
//!
//! A deployment splits one image into roles with `PRELOOP_SERVICE_ROLE`. The
//! Rust gateway is the dedicated gateway role, but it still needs to answer
//! the same questions about a role string it is handed (for example from a
//! shared config file), so the predicates are ported as they are recorded.

/// The role predicates for one role string, as `service_roles` computes them.
#[allow(clippy::struct_excessive_bools)] // four independent recorded predicates
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct RoleFacts {
    /// `serves_api_traffic`: console and API requests.
    pub serves_api_traffic: bool,
    /// `serves_gateway_traffic`: model gateway requests.
    pub serves_gateway_traffic: bool,
    /// `is_dedicated_gateway`: gateway traffic and nothing else.
    pub is_dedicated_gateway: bool,
    /// `background_passes_allowed`: periodic account-wide passes.
    pub background_passes_allowed: bool,
}

impl RoleFacts {
    /// The predicates for an already-normalised role (`current_service_role`).
    /// A role that is none of `api`, `gateway` and `all` matches no predicate
    /// except being absent from every set.
    #[must_use]
    pub fn of(role: &str) -> Self {
        let serves_api_traffic = matches!(role, "all" | "api");
        let is_dedicated_gateway = role == "gateway";
        Self {
            serves_api_traffic,
            serves_gateway_traffic: matches!(role, "all" | "gateway"),
            is_dedicated_gateway,
            background_passes_allowed: serves_api_traffic && !is_dedicated_gateway,
        }
    }
}

/// `current_service_role`: `PRELOOP_SERVICE_ROLE` stripped and lower-cased,
/// `all` when unset or empty.
#[must_use]
pub fn service_role(env: &super::Env) -> String {
    let role = super::services::stripped_lower(
        &env.get("PRELOOP_SERVICE_ROLE")
            .unwrap_or_else(|| "all".to_owned()),
    );
    if role.is_empty() {
        "all".to_owned()
    } else {
        role
    }
}
