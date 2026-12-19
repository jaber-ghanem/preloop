//! Retry budget and backoff.
//!
//! The gateway owns retries: nested SDK retries are disabled, a stream that
//! has already written output is never replayed, and a provider `Retry-After`
//! only ever lengthens the wait, up to a ceiling.

use std::time::Duration;

/// The retry settings (`MODEL_GATEWAY_UPSTREAM_RETRY_*`).
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct RetryPolicy {
    max_attempts: u32,
    base_seconds: f64,
    retry_after_cap_seconds: f64,
}

impl RetryPolicy {
    /// From the configured values, with the clamps the Python helpers apply:
    /// at least one attempt, and a non-negative base and cap.
    #[must_use]
    pub fn new(max_attempts: i64, base_seconds: f64, retry_after_cap_seconds: f64) -> Self {
        Self {
            max_attempts: u32::try_from(max_attempts.max(1)).unwrap_or(u32::MAX),
            base_seconds: base_seconds.max(0.0),
            retry_after_cap_seconds: retry_after_cap_seconds.max(0.0),
        }
    }

    /// Attempts allowed for one upstream call (never below one).
    #[must_use]
    pub const fn max_attempts(&self) -> u32 {
        self.max_attempts
    }

    /// Seconds to wait before the next attempt: exponential backoff plus
    /// `jitter` (a draw from `0..=base`), raised to the Retry-After hint
    /// capped at the configured ceiling.
    ///
    /// `attempt` is the zero-based index of the failure that just happened.
    #[must_use]
    pub fn delay_seconds(
        &self,
        attempt: u32,
        retry_after_seconds: Option<i64>,
        jitter: f64,
    ) -> f64 {
        let backoff =
            self.base_seconds * 2_f64.powi(i32::try_from(attempt).unwrap_or(i32::MAX)) + jitter;
        let Some(hint) = retry_after_seconds else {
            return backoff;
        };
        #[allow(clippy::cast_precision_loss)]
        let hinted = (hint.max(0) as f64).min(self.retry_after_cap_seconds);
        backoff.max(hinted)
    }

    /// [`Self::delay_seconds`] as a [`Duration`].
    #[must_use]
    pub fn delay(&self, attempt: u32, retry_after_seconds: Option<i64>, jitter: f64) -> Duration {
        // From attempt 1024 `2.0 ** attempt` overflows: Python raises
        // `OverflowError`; here a positive base gives infinity (a sleep of
        // `Duration::MAX`, as good as forever, which does not panic) and a base
        // of 0 gives NaN, which `max(0.0)` turns into no wait. Reaching it
        // takes `max_attempts` above 1024, so the difference is not one a
        // client or the database can see.
        Duration::try_from_secs_f64(
            self.delay_seconds(attempt, retry_after_seconds, jitter)
                .max(0.0),
        )
        .unwrap_or(Duration::MAX)
    }

    /// Whether another attempt is allowed after `attempts_made` attempts.
    ///
    /// Once any output has reached the client the call is never replayed:
    /// the client would see the stream twice.
    #[must_use]
    pub const fn allows_another(&self, attempts_made: u32, output_started: bool) -> bool {
        !output_started && attempts_made < self.max_attempts
    }
}

#[cfg(test)]
mod tests {
    use super::RetryPolicy;

    #[test]
    fn at_least_one_attempt_and_non_negative_timings() {
        let policy = RetryPolicy::new(-3, -1.0, -2.0);
        assert_eq!(policy.max_attempts(), 1);
        assert!((policy.delay_seconds(2, Some(100), 0.0)).abs() < f64::EPSILON);
    }

    #[test]
    fn a_hint_only_lengthens_the_wait_and_is_capped() {
        let policy = RetryPolicy::new(3, 0.2, 8.0);
        assert!((policy.delay_seconds(0, Some(3), 0.0) - 3.0).abs() < 1e-9);
        assert!((policy.delay_seconds(0, Some(100), 0.0) - 8.0).abs() < 1e-9);
        assert!((policy.delay_seconds(3, Some(1), 0.0) - 1.6).abs() < 1e-9);
    }

    #[test]
    fn nothing_is_replayed_after_output() {
        let policy = RetryPolicy::new(3, 0.2, 8.0);
        assert!(policy.allows_another(1, false));
        assert!(!policy.allows_another(3, false));
        assert!(!policy.allows_another(1, true));
    }
}
