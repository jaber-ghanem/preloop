//! Binding, serving and stopping, the way uvicorn 0.52 does.
//!
//! The recorded behaviour is in `backend/tests/fixtures/gateway_process/`
//! (see `docs/architecture/gateway-migration/process-corpus.md`):
//!
//! - [`bind`] resolves the host as asyncio's `create_server` does and
//!   listens on every address it names, IPv6 sockets IPv6-only: `0.0.0.0`
//!   is IPv4 only, `::` is IPv6 only, `''` and `localhost` are both.
//! - [`serve`] answers as uvicorn's httptools protocol does (see
//!   [`crate::uvicorn`]) until the first SIGTERM or SIGINT, then stops
//!   accepting, lets requests in flight finish and logs uvicorn's shutdown
//!   lines. A second SIGINT ends the wait at once; in-flight requests that
//!   have not started a response then get uvicorn's plain 500. A second
//!   SIGTERM changes nothing.
//! - The caller ends the process from [`Stopped::signals`]: uvicorn
//!   re-raises the signals it caught, the last first, and a SIGINT then
//!   becomes a `KeyboardInterrupt` that `uvicorn.run` swallows (exit 0).

use std::io;
use std::net::{IpAddr, Ipv4Addr, Ipv6Addr, SocketAddr};
use std::pin::Pin;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::task::{Context, Poll};
use std::time::Duration;

use std::convert::Infallible;

use gateway_core::pylog::{ERROR, INFO, Logger};
use hyper::server::conn::http1;
use hyper_util::rt::TokioIo;
use socket2::{Domain, Protocol, Socket, Type};
use tokio::io::{AsyncRead, AsyncWrite, ReadBuf};
use tokio::net::{TcpListener, TcpStream};
use tokio::sync::{mpsc, watch};
use tokio::task::JoinSet;

use crate::access::Service;
use crate::layer::Gateway;
use crate::proxy::TrustedHosts;
use crate::uvicorn::{Conn, Wire};

/// uvicorn's default `backlog`.
const BACKLOG: i32 = 2048;

/// The most headers a request may have. llhttp sets no limit (10000 pass in
/// Python); hyper sizes a buffer by this for every request, so it is
/// bounded well above what any client sends.
const MAX_HEADERS: usize = 1000;

/// The largest request head hyper buffers. llhttp sets no limit; a head
/// beyond this gets uvicorn's invalid-request reply.
const MAX_HEAD: usize = 16 * 1024 * 1024;

/// How long uvicorn sleeps after asking connections to close, before it
/// counts the ones still open.
const SETTLE: Duration = Duration::from_millis(100);

/// A signal the server reacts to.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Signal {
    /// SIGTERM, the orchestrator's stop.
    Term,
    /// SIGINT or ctrl-c.
    Interrupt,
}

/// How the wait for open requests ended.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Drain {
    /// Every request in flight finished.
    Completed,
    /// A second SIGINT ended the wait.
    Forced,
    /// The drain cap passed first.
    CapReached,
}

/// What [`serve`] returns once the server has stopped.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Stopped {
    /// Every stop signal received, in order.
    pub signals: Vec<Signal>,
    /// How the drain ended.
    pub drain: Drain,
}

/// The stop signals as uvicorn's `handle_exit` sees them: the first one
/// starts the shutdown, a SIGINT after that forces it.
pub struct Signals {
    should_exit: watch::Receiver<bool>,
    force_exit: watch::Receiver<bool>,
    captured: Arc<Mutex<Vec<Signal>>>,
}

impl Signals {
    /// Signals delivered through a channel, for tests and embedding.
    #[must_use]
    pub fn from_channel(mut rx: mpsc::UnboundedReceiver<Signal>) -> Self {
        let (should_tx, should_exit) = watch::channel(false);
        let (force_tx, force_exit) = watch::channel(false);
        let captured = Arc::new(Mutex::new(Vec::new()));
        let record = Arc::clone(&captured);
        tokio::spawn(async move {
            while let Some(signal) = rx.recv().await {
                if let Ok(mut seen) = record.lock() {
                    seen.push(signal);
                }
                if *should_tx.borrow() && signal == Signal::Interrupt {
                    force_tx.send_replace(true);
                } else {
                    should_tx.send_replace(true);
                }
            }
            // Keep the senders alive: a closed channel is not a signal.
            std::future::pending::<()>().await;
        });
        Self {
            should_exit,
            force_exit,
            captured,
        }
    }

    /// The process's SIGTERM and SIGINT.
    ///
    /// # Errors
    /// When a signal handler cannot be installed.
    pub fn os() -> io::Result<Self> {
        use tokio::signal::unix::{SignalKind, signal};
        let mut term = signal(SignalKind::terminate())?;
        let mut interrupt = signal(SignalKind::interrupt())?;
        let (tx, rx) = mpsc::unbounded_channel();
        tokio::spawn(async move {
            loop {
                let next = tokio::select! {
                    Some(()) = term.recv() => Signal::Term,
                    Some(()) = interrupt.recv() => Signal::Interrupt,
                    else => break,
                };
                if tx.send(next).is_err() {
                    break;
                }
            }
        });
        Ok(Self::from_channel(rx))
    }

    fn captured(&self) -> Vec<Signal> {
        self.captured
            .lock()
            .map_or_else(|_| Vec::new(), |seen| seen.clone())
    }
}

async fn raised(flag: &mut watch::Receiver<bool>) {
    if flag.wait_for(|set| *set).await.is_err() {
        std::future::pending::<()>().await;
    }
}

/// The sockets a host and port resolve to, listening.
pub struct Bound {
    listeners: Vec<TcpListener>,
}

impl Bound {
    /// The port the first socket listens on: the configured port, or the
    /// one the system picked for port 0.
    #[must_use]
    pub fn port(&self) -> u16 {
        self.listeners
            .first()
            .and_then(|l| l.local_addr().ok())
            .map_or(0, |a| a.port())
    }

    /// Every address listened on.
    #[must_use]
    pub fn addresses(&self) -> Vec<SocketAddr> {
        self.listeners
            .iter()
            .filter_map(|l| l.local_addr().ok())
            .collect()
    }
}

/// Python's `repr` of a socket address tuple, as asyncio prints it.
fn address_repr(addr: SocketAddr) -> String {
    match addr {
        SocketAddr::V4(v4) => format!("('{}', {})", v4.ip(), v4.port()),
        SocketAddr::V6(v6) => format!(
            "('{}', {}, {}, {})",
            v6.ip(),
            v6.port(),
            v6.flowinfo(),
            v6.scope_id()
        ),
    }
}

/// `strerror` of an OS error, without Rust's ` (os error N)` suffix.
fn strerror(code: i32) -> String {
    let text = io::Error::from_raw_os_error(code).to_string();
    match text.rfind(" (os error ") {
        Some(cut) => text[..cut].to_owned(),
        None => text,
    }
}

/// `str(OSError)` for an error the socket calls returned.
fn os_error(error: &io::Error) -> String {
    match error.raw_os_error() {
        Some(code) => format!("[Errno {code}] {}", strerror(code)),
        None => error.to_string(),
    }
}

/// `getaddrinfo`'s error codes, by the message the C library gives them.
/// Python prints `[Errno code] message`; Rust's resolver keeps only the
/// message.
const GAI_ERRORS: &[(&str, i32)] = if cfg!(target_os = "macos") {
    &[
        ("nodename nor servname provided, or not known", 8),
        ("temporary failure in name resolution", 2),
        ("non-recoverable failure in name resolution", 4),
    ]
} else {
    &[
        ("Name or service not known", -2),
        ("Temporary failure in name resolution", -3),
        ("Non-recoverable failure in name resolution", -4),
        ("No address associated with hostname", -5),
        ("Address family for hostname not supported", -9),
    ]
};

fn gai_error(error: &io::Error) -> String {
    let text = error.to_string();
    let message = text
        .strip_prefix("failed to lookup address information: ")
        .unwrap_or(&text);
    match GAI_ERRORS.iter().find(|(known, _)| *known == message) {
        Some((_, code)) => format!("[Errno {code}] {message}"),
        None => message.to_owned(),
    }
}

async fn resolve(host: &str, port: u16) -> Result<Vec<SocketAddr>, String> {
    let found: Vec<SocketAddr> = if host.is_empty() {
        // `create_server(host='')` resolves with AI_PASSIVE: every
        // interface, both families.
        vec![
            SocketAddr::new(IpAddr::V4(Ipv4Addr::UNSPECIFIED), port),
            SocketAddr::new(IpAddr::V6(Ipv6Addr::UNSPECIFIED), port),
        ]
    } else if let Ok(ip) = host.parse::<IpAddr>() {
        vec![SocketAddr::new(ip, port)]
    } else {
        tokio::net::lookup_host((host, port))
            .await
            .map_err(|e| gai_error(&e))?
            .collect()
    };
    let mut unique = Vec::new();
    for addr in found {
        if !unique.contains(&addr) {
            unique.push(addr);
        }
    }
    Ok(unique)
}

fn listen(addr: SocketAddr) -> Result<TcpListener, String> {
    let socket = Socket::new(Domain::for_address(addr), Type::STREAM, Some(Protocol::TCP))
        .map_err(|e| os_error(&e))?;
    socket.set_reuse_address(true).map_err(|e| os_error(&e))?;
    if addr.is_ipv6() {
        socket.set_only_v6(true).map_err(|e| os_error(&e))?;
    }
    socket.set_nonblocking(true).map_err(|e| os_error(&e))?;
    socket
        .bind(&addr.into())
        .map_err(|e| match e.raw_os_error() {
            Some(code) => format!(
                "[Errno {code}] error while attempting to bind on address {}: {}",
                address_repr(addr),
                strerror(code).to_lowercase()
            ),
            None => e.to_string(),
        })?;
    socket.listen(BACKLOG).map_err(|e| os_error(&e))?;
    TcpListener::from_std(socket.into()).map_err(|e| os_error(&e))
}

/// Listen on every address `host` resolves to, as `create_server` does.
///
/// # Errors
/// `str()` of the `OSError` Python raises, which uvicorn logs before it
/// exits with status 3.
pub async fn bind(host: &str, port: u16) -> Result<Bound, String> {
    let mut listeners = Vec::new();
    for addr in resolve(host, port).await? {
        listeners.push(listen(addr)?);
    }
    Ok(Bound { listeners })
}

/// A connection that counts itself open until dropped.
pub struct Tracked {
    stream: TcpStream,
    open: Arc<AtomicUsize>,
}

impl Drop for Tracked {
    fn drop(&mut self) {
        self.open.fetch_sub(1, Ordering::SeqCst);
    }
}

impl AsyncRead for Tracked {
    fn poll_read(
        self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        buf: &mut ReadBuf<'_>,
    ) -> Poll<io::Result<()>> {
        Pin::new(&mut self.get_mut().stream).poll_read(cx, buf)
    }
}

impl AsyncWrite for Tracked {
    fn poll_write(
        self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        buf: &[u8],
    ) -> Poll<io::Result<usize>> {
        Pin::new(&mut self.get_mut().stream).poll_write(cx, buf)
    }

    fn poll_flush(self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        Pin::new(&mut self.get_mut().stream).poll_flush(cx)
    }

    fn poll_shutdown(self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        Pin::new(&mut self.get_mut().stream).poll_shutdown(cx)
    }

    fn poll_write_vectored(
        self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        bufs: &[io::IoSlice<'_>],
    ) -> Poll<io::Result<usize>> {
        Pin::new(&mut self.get_mut().stream).poll_write_vectored(cx, bufs)
    }

    fn is_write_vectored(&self) -> bool {
        self.stream.is_write_vectored()
    }
}

/// The next connection on any of the sockets.
async fn accept(listeners: &[TcpListener]) -> (TcpStream, SocketAddr) {
    loop {
        let accepted = std::future::poll_fn(|cx| {
            for listener in listeners {
                if let Poll::Ready(result) = listener.poll_accept(cx) {
                    return Poll::Ready(result);
                }
            }
            Poll::Pending
        })
        .await;
        match accepted {
            Ok(accepted) => return accepted,
            Err(error) => {
                // Drop a failed handshake, and back off when the process is
                // out of descriptors.
                if !matches!(
                    error.kind(),
                    io::ErrorKind::ConnectionRefused
                        | io::ErrorKind::ConnectionAborted
                        | io::ErrorKind::ConnectionReset
                ) {
                    tokio::time::sleep(Duration::from_secs(1)).await;
                }
            }
        }
    }
}

/// Serve connections until `stop` is raised, then let each finish its
/// request in flight (idle ones close at once) and return.
async fn accept_loop(
    listeners: Vec<TcpListener>,
    service: Service,
    open: Arc<AtomicUsize>,
    logger: Logger,
    mut stop: watch::Receiver<bool>,
) -> io::Result<()> {
    let mut connections = JoinSet::new();
    loop {
        let (stream, peer) = tokio::select! {
            accepted = accept(&listeners) => accepted,
            () = raised(&mut stop) => break,
        };
        let local = stream.local_addr().unwrap_or(peer);
        open.fetch_add(1, Ordering::SeqCst);
        let io = Tracked {
            stream,
            open: Arc::clone(&open),
        };
        let conn = Conn::new(logger);
        let service = service.clone();
        let mut stop = stop.clone();
        connections.spawn(async move {
            let for_requests = Arc::clone(&conn);
            let handler = hyper::service::service_fn(move |request| {
                let service = service.clone();
                let conn = Arc::clone(&for_requests);
                async move { Ok::<_, Infallible>(service.handle(&conn, peer, local, request).await) }
            });
            let http = http1::Builder::new()
                .max_headers(MAX_HEADERS)
                .max_buf_size(MAX_HEAD)
                .serve_connection(TokioIo::new(Wire::new(io, conn)), handler)
                .with_upgrades();
            let mut http = std::pin::pin!(http);
            tokio::select! {
                _ = http.as_mut() => {}
                () = raised(&mut stop) => {
                    http.as_mut().graceful_shutdown();
                    let _ = http.await;
                }
            }
        });
    }
    drop(listeners);
    while connections.join_next().await.is_some() {}
    Ok(())
}

/// Serve `gateway` on `bound` until a stop signal, then drain.
///
/// Requests are logged as uvicorn's access lines. After the first signal
/// the sockets close and `Shutting down` is logged; requests in flight may
/// finish, for at most `drain_cap` when one is given. Unless a second
/// SIGINT forced the exit, the application shutdown lines follow; then
/// `Finished server process [pid]`.
///
/// # Errors
/// The I/O error if serving fails before a signal.
pub async fn serve(
    bound: Bound,
    gateway: Gateway,
    trusted: TrustedHosts,
    signals: Signals,
    logger: Logger,
    drain_cap: Option<Duration>,
) -> io::Result<Stopped> {
    let open = Arc::new(AtomicUsize::new(0));
    let (cancel_tx, cancel_rx) = watch::channel(false);
    let service = Service::new(gateway, trusted, logger, cancel_rx);
    let mut should_exit = signals.should_exit.clone();
    let mut force_exit = signals.force_exit.clone();
    let server = accept_loop(
        bound.listeners,
        service,
        Arc::clone(&open),
        logger,
        signals.should_exit.clone(),
    );
    let mut server = std::pin::pin!(server);

    // The serve future must not be polled once it has finished, and when
    // nothing is open it finishes as soon as it sees the signal.
    let mut finished = false;
    tokio::select! {
        result = &mut server => {
            result?;
            finished = true;
        }
        () = raised(&mut should_exit) => {}
    }
    logger.uvicorn(INFO, "Shutting down", None);
    if finished {
        tokio::time::sleep(SETTLE).await;
    } else if let Ok(result) = tokio::time::timeout(SETTLE, &mut server).await {
        result?;
        finished = true;
    }
    let forced = *force_exit.borrow();
    if !finished && !forced && open.load(Ordering::SeqCst) > 0 {
        logger.uvicorn(
            INFO,
            "Waiting for connections to close. (CTRL+C to force quit)",
            None,
        );
    }
    let mut drain = if forced {
        Drain::Forced
    } else {
        Drain::Completed
    };
    if !finished && !forced {
        let cap = async {
            match drain_cap {
                Some(cap) => tokio::time::sleep(cap.saturating_sub(SETTLE)).await,
                None => std::future::pending().await,
            }
        };
        tokio::select! {
            result = &mut server => {
                result?;
                finished = true;
            }
            () = raised(&mut force_exit) => drain = Drain::Forced,
            () = cap => {
                drain = Drain::CapReached;
                logger.uvicorn(
                    ERROR,
                    &format!(
                        "Cancel {} running task(s), timeout graceful shutdown exceeded",
                        open.load(Ordering::SeqCst)
                    ),
                    None,
                );
            }
        }
    }
    if drain != Drain::Forced {
        logger.uvicorn(INFO, "Waiting for application shutdown.", None);
        logger.uvicorn(INFO, "Application shutdown complete.", None);
    }
    let pid = std::process::id();
    logger.uvicorn(
        INFO,
        &format!("Finished server process [{pid}]"),
        Some(&format!(
            "Finished server process [\u{1b}[36m{pid}\u{1b}[0m]"
        )),
    );
    if !finished {
        // Python cancels what is left as its event loop closes: a request
        // that has not answered gets a 500.
        cancel_tx.send_replace(true);
        let _ = tokio::time::timeout(SETTLE, &mut server).await;
    }
    Ok(Stopped {
        signals: signals.captured(),
        drain,
    })
}
