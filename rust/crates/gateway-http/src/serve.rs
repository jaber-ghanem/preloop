//! Running the router, and the SIGTERM drain.
//!
//! uvicorn stops accepting on SIGTERM, lets requests already in flight
//! finish (a model stream can run for the Helm grace period, 3630 seconds),
//! and then exits with the signal re-raised. [`serve_until`] does the same,
//! with an optional hard cap so a stream that never ends cannot outlive the
//! pod's grace period.

use std::future::Future;
use std::io;
use std::time::Duration;

use axum::Router;
use tokio::net::TcpListener;
use tokio::sync::oneshot;

/// The signal that started the shutdown.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Signal {
    /// SIGTERM, the orchestrator's stop.
    Term,
    /// SIGINT or ctrl-c.
    Interrupt,
}

impl Signal {
    /// The shell exit status of a process killed by this signal.
    #[must_use]
    pub const fn exit_status(self) -> u8 {
        match self {
            Self::Term => 143,
            Self::Interrupt => 130,
        }
    }
}

/// How the drain ended.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Drain {
    /// Every request in flight finished.
    Completed,
    /// The cap passed first; remaining connections were dropped.
    CapReached,
}

/// What `serve_until` returns once the server has stopped.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Stopped {
    /// The signal that ended the server.
    pub signal: Signal,
    /// Whether the drain finished or hit its cap.
    pub drain: Drain,
}

/// Wait for SIGTERM or ctrl-c.
pub async fn wait_for_signal() -> Signal {
    let mut term = tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate());
    let term = async {
        match term.as_mut() {
            Ok(term) => {
                term.recv().await;
            }
            Err(_) => std::future::pending::<()>().await,
        }
    };
    tokio::select! {
        () = term => Signal::Term,
        _ = tokio::signal::ctrl_c() => Signal::Interrupt,
    }
}

/// Serve `app` on `listener` until `shutdown` resolves, then stop accepting
/// and drain open requests, for at most `drain_cap` when one is given.
///
/// # Errors
/// The I/O error if serving fails before a shutdown.
pub async fn serve_until(
    listener: TcpListener,
    app: Router,
    shutdown: impl Future<Output = Signal> + Send + 'static,
    drain_cap: Option<Duration>,
) -> io::Result<Stopped> {
    let (fired_tx, fired_rx) = oneshot::channel();
    let server = axum::serve(listener, app).with_graceful_shutdown(async move {
        let signal = shutdown.await;
        let _ = fired_tx.send(signal);
    });
    let mut server = std::pin::pin!(server.into_future());
    let mut fired_rx = fired_rx;
    // Phase one: serve until the signal fires (or serving fails).
    let signal = tokio::select! {
        result = &mut server => {
            result?;
            // The server only ends on its own after the shutdown future ran.
            return Ok(Stopped {
                signal: fired_rx.await.unwrap_or(Signal::Term),
                drain: Drain::Completed,
            });
        }
        signal = &mut fired_rx => signal.unwrap_or(Signal::Term),
    };
    // Phase two: the listener is closed; wait for open requests, up to the cap.
    let drain = match drain_cap {
        None => {
            server.await?;
            Drain::Completed
        }
        Some(cap) => match tokio::time::timeout(cap, server).await {
            Ok(result) => {
                result?;
                Drain::Completed
            }
            Err(_) => Drain::CapReached,
        },
    };
    Ok(Stopped { signal, drain })
}
