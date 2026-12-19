//! Relay an upstream byte stream to a client.
//!
//! Bytes are forwarded **verbatim**: the relay parses frames only to show
//! them to an [`Observer`] (usage side-parsers, terminal detection), so a
//! parser quirk can never change what the client receives.
//!
//! Contract, from `GatewayStreamingResponse` and migration plan §6.1:
//!
//! - **Backpressure.** The client side is a bounded channel; the relay does
//!   not read the next upstream chunk until the previous one is accepted, so
//!   memory per stream is bounded by the channel depth times the chunk size.
//! - **Bookkeeping after the last body frame.** At end of stream the relay
//!   closes the client channel (the final body frame) and only then calls
//!   [`Observer::on_complete`].
//! - **Disconnect.** When the client side is gone the relay stops reading,
//!   drops the upstream, and calls [`Observer::on_disconnect`] once. It
//!   notices while waiting for the upstream too, not only when it next sends.
//! - **Upstream failure** after output is returned, with the client channel,
//!   so the caller can inject its protocol's error event, then do its
//!   bookkeeping. Nothing is replayed.

use std::future::Future;
use std::time::Duration;

use bytes::Bytes;
use tokio::sync::mpsc;
use tokio::time::Instant;

use crate::sse::{self, SseFrame, SseParser};

/// A source of upstream chunks.
pub trait ByteSource {
    /// The upstream's error type.
    type Error;

    /// The next chunk, or `None` at a clean end of stream.
    fn next_chunk(&mut self) -> impl Future<Output = Option<Result<Bytes, Self::Error>>> + Send;
}

impl<E: Send> ByteSource for mpsc::Receiver<Result<Bytes, E>> {
    type Error = E;

    async fn next_chunk(&mut self) -> Option<Result<Bytes, E>> {
        self.recv().await
    }
}

/// Timings and counts for one relayed stream.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct Metrics {
    /// Start to the first upstream chunk being accepted by the client side.
    pub ttfb: Option<Duration>,
    /// Start to the last chunk being accepted by the client side.
    pub ttlb: Option<Duration>,
    /// Terminal frame sent to bookkeeping starting: the interval the client
    /// is already done and the gateway is not (`eos_gap_ms` in the lab).
    /// `None` if no terminal frame was seen.
    pub eos_gap: Option<Duration>,
    /// Bytes forwarded.
    pub bytes: u64,
    /// Frames the observer saw.
    pub frames: u64,
    /// The frame parser gave up (oversized record, bad UTF-8). Forwarding
    /// continued; the observer saw no further frames.
    pub observation_failed: bool,
}

/// What the gateway does with the stream as it passes.
pub trait Observer {
    /// A complete frame went by.
    fn on_frame(&mut self, frame: &SseFrame);
    /// The upstream ended cleanly and the client channel is closed.
    fn on_complete(&mut self, metrics: &Metrics);
    /// The client went away before the stream ended.
    fn on_disconnect(&mut self, metrics: &Metrics);
}

/// How a relay ended.
#[derive(Debug)]
pub enum Outcome<E> {
    /// Clean end; [`Observer::on_complete`] has run.
    Completed(Metrics),
    /// The client went away; [`Observer::on_disconnect`] has run.
    ClientDisconnected(Metrics),
    /// The upstream failed mid-stream. The client channel is handed back so
    /// the caller can write its error event before closing it.
    UpstreamError {
        /// The upstream's error.
        error: E,
        /// The client channel, still open.
        downstream: mpsc::Sender<Bytes>,
        /// What was measured so far.
        metrics: Metrics,
    },
}

/// Parser bound for the observed copy of the stream.
#[derive(Debug, Clone, Copy)]
pub struct RelayConfig {
    /// Largest SSE record the observer will parse.
    pub max_frame_bytes: usize,
}

impl Default for RelayConfig {
    fn default() -> Self {
        Self {
            max_frame_bytes: sse::DEFAULT_MAX_FRAME_BYTES,
        }
    }
}

fn is_terminal(frame: &SseFrame) -> bool {
    frame.is_done() || frame.event.as_deref() == Some(sse::MESSAGE_STOP)
}

/// Relay `upstream` to `downstream` until it ends, fails or the client goes.
pub async fn relay<S, O>(
    mut upstream: S,
    downstream: mpsc::Sender<Bytes>,
    observer: &mut O,
    config: RelayConfig,
) -> Outcome<S::Error>
where
    S: ByteSource,
    O: Observer,
{
    let started = Instant::now();
    let mut parser = SseParser::new(config.max_frame_bytes);
    let mut metrics = Metrics::default();
    let mut terminal_at: Option<Instant> = None;

    loop {
        // A client that leaves while the upstream is quiet is noticed now,
        // not at the next chunk: otherwise a stalled upstream would keep its
        // connection (and the provider's work) alive for nobody.
        let next = tokio::select! {
            () = downstream.closed() => {
                drop(upstream);
                observer.on_disconnect(&metrics);
                return Outcome::ClientDisconnected(metrics);
            }
            next = upstream.next_chunk() => next,
        };
        let chunk = match next {
            None => break,
            Some(Err(error)) => {
                return Outcome::UpstreamError {
                    error,
                    downstream,
                    metrics,
                };
            }
            Some(Ok(chunk)) => chunk,
        };
        if chunk.is_empty() {
            continue;
        }

        // Observe a copy of the view, never the bytes in flight.
        if !metrics.observation_failed {
            match parser.push(&chunk) {
                Ok(frames) => {
                    for frame in &frames {
                        metrics.frames += 1;
                        observer.on_frame(frame);
                    }
                    terminal_at =
                        terminal_at.or_else(|| frames.iter().any(is_terminal).then(Instant::now));
                }
                Err(_) => metrics.observation_failed = true,
            }
        }

        let len = chunk.len() as u64;
        if downstream.send(chunk).await.is_err() {
            drop(upstream);
            observer.on_disconnect(&metrics);
            return Outcome::ClientDisconnected(metrics);
        }
        let now = started.elapsed();
        metrics.ttfb.get_or_insert(now);
        metrics.ttlb = Some(now);
        metrics.bytes += len;
        // A terminal frame counts as sent only once its chunk was accepted.
        if terminal_at.is_some() && metrics.eos_gap.is_none() {
            terminal_at = Some(Instant::now());
            metrics.eos_gap = Some(Duration::ZERO);
        }
    }

    if !metrics.observation_failed
        && let Ok(Some(frame)) = parser.finish()
    {
        metrics.frames += 1;
        observer.on_frame(&frame);
    }

    // The final body frame: close the client's channel, then do bookkeeping.
    drop(downstream);
    if let Some(at) = terminal_at {
        metrics.eos_gap = Some(at.elapsed());
    }
    observer.on_complete(&metrics);
    Outcome::Completed(metrics)
}

#[cfg(test)]
mod tests {
    use std::convert::Infallible;
    use std::future::Future;
    use std::time::Duration;

    use bytes::Bytes;
    use tokio::sync::mpsc;

    use super::{ByteSource, Metrics, Observer, Outcome, RelayConfig, relay};
    use crate::sse::SseFrame;

    #[derive(Default)]
    struct Recorder {
        frames: Vec<SseFrame>,
        completes: u32,
        disconnects: u32,
        /// `Some(true)` if the client channel was already closed at completion.
        closed_at_complete: Option<bool>,
        weak: Option<mpsc::WeakSender<Bytes>>,
        complete_metrics: Option<Metrics>,
    }

    impl Observer for Recorder {
        fn on_frame(&mut self, frame: &SseFrame) {
            self.frames.push(frame.clone());
        }
        fn on_complete(&mut self, metrics: &Metrics) {
            self.completes += 1;
            self.closed_at_complete = self.weak.as_ref().map(|w| w.upgrade().is_none());
            self.complete_metrics = Some(metrics.clone());
        }
        fn on_disconnect(&mut self, _metrics: &Metrics) {
            self.disconnects += 1;
        }
    }

    type Chunks = mpsc::Receiver<Result<Bytes, Infallible>>;

    fn source(chunks: &[&'static str]) -> Chunks {
        let (tx, rx) = mpsc::channel(chunks.len().max(1));
        for c in chunks {
            tx.try_send(Ok(Bytes::from_static(c.as_bytes()))).unwrap();
        }
        rx
    }

    #[tokio::test]
    async fn bytes_are_forwarded_verbatim_and_frames_observed() {
        let (tx, mut rx) = mpsc::channel(8);
        let mut obs = Recorder::default();
        // A frame split across chunks, plus a keepalive the client must still get.
        let up = source(&["data: {\"a\"", ":1}\n\n: ping\n\n", "data: [DONE]\n\n"]);
        let out = relay(up, tx, &mut obs, RelayConfig::default()).await;
        assert!(matches!(out, Outcome::Completed(_)));
        let mut wire = Vec::new();
        while let Some(b) = rx.recv().await {
            wire.extend_from_slice(&b);
        }
        assert_eq!(wire, b"data: {\"a\":1}\n\n: ping\n\ndata: [DONE]\n\n");
        assert_eq!(obs.frames.len(), 2);
        assert!(obs.frames[1].is_done());
    }

    #[tokio::test]
    async fn bookkeeping_runs_after_the_client_channel_closes() {
        let (tx, _rx) = mpsc::channel(8);
        let mut obs = Recorder {
            weak: Some(tx.downgrade()),
            ..Recorder::default()
        };
        relay(
            source(&["data: x\n\n"]),
            tx,
            &mut obs,
            RelayConfig::default(),
        )
        .await;
        assert_eq!(obs.completes, 1);
        assert_eq!(obs.closed_at_complete, Some(true));
    }

    #[tokio::test]
    async fn client_disconnect_stops_reading_and_reports_once() {
        let (tx, rx) = mpsc::channel(1);
        drop(rx);
        let mut obs = Recorder::default();
        let out = relay(
            source(&["data: a\n\n", "data: b\n\n"]),
            tx,
            &mut obs,
            RelayConfig::default(),
        )
        .await;
        assert!(matches!(out, Outcome::ClientDisconnected(_)));
        assert_eq!((obs.disconnects, obs.completes), (1, 0));
    }

    #[tokio::test]
    async fn upstream_failure_hands_the_channel_back_open() {
        let (utx, urx) = mpsc::channel::<Result<Bytes, &'static str>>(4);
        utx.send(Ok(Bytes::from_static(b"data: a\n\n")))
            .await
            .unwrap();
        utx.send(Err("reset")).await.unwrap();
        let (tx, mut rx) = mpsc::channel(4);
        let mut obs = Recorder::default();
        let Outcome::UpstreamError {
            error, downstream, ..
        } = relay(urx, tx, &mut obs, RelayConfig::default()).await
        else {
            panic!("expected an upstream error");
        };
        assert_eq!(error, "reset");
        assert_eq!((obs.completes, obs.disconnects), (0, 0));
        downstream
            .send(Bytes::from_static(b"event: error\n\n"))
            .await
            .unwrap();
        drop(downstream);
        assert_eq!(rx.recv().await.unwrap(), Bytes::from_static(b"data: a\n\n"));
        assert_eq!(
            rx.recv().await.unwrap(),
            Bytes::from_static(b"event: error\n\n")
        );
        assert!(rx.recv().await.is_none());
    }

    #[tokio::test]
    async fn oversized_record_stops_observing_but_not_forwarding() {
        let (tx, mut rx) = mpsc::channel(8);
        let mut obs = Recorder::default();
        let up = source(&["data: 0123456789abcdef\n\n", "data: ok\n\n"]);
        let out = relay(up, tx, &mut obs, RelayConfig { max_frame_bytes: 8 }).await;
        let Outcome::Completed(m) = out else {
            panic!("completes")
        };
        assert!(m.observation_failed);
        assert_eq!(obs.frames.len(), 0);
        assert_eq!(rx.recv().await.unwrap().len(), 24);
        assert_eq!(rx.recv().await.unwrap().len(), 10);
    }

    #[tokio::test(start_paused = true)]
    async fn timings_follow_the_clock() {
        let (utx, urx) = mpsc::channel::<Result<Bytes, Infallible>>(4);
        tokio::spawn(async move {
            tokio::time::sleep(Duration::from_millis(100)).await;
            utx.send(Ok(Bytes::from_static(b"data: a\n\n")))
                .await
                .unwrap();
            tokio::time::sleep(Duration::from_millis(50)).await;
            utx.send(Ok(Bytes::from_static(b"data: [DONE]\n\n")))
                .await
                .unwrap();
        });
        let (tx, mut rx) = mpsc::channel(8);
        tokio::spawn(async move { while rx.recv().await.is_some() {} });
        let mut obs = Recorder::default();
        let Outcome::Completed(m) = relay(urx, tx, &mut obs, RelayConfig::default()).await else {
            panic!("completes")
        };
        assert_eq!(m.ttfb, Some(Duration::from_millis(100)));
        assert_eq!(m.ttlb, Some(Duration::from_millis(150)));
        assert_eq!(m.eos_gap, Some(Duration::ZERO));
        assert_eq!(m.frames, 2);
    }

    /// Source that makes chunks on demand and records how far ahead of the
    /// consumer it got.
    struct Generator {
        remaining: usize,
        chunk: Bytes,
        produced: std::sync::Arc<std::sync::atomic::AtomicUsize>,
    }

    impl ByteSource for Generator {
        type Error = Infallible;
        fn next_chunk(&mut self) -> impl Future<Output = Option<Result<Bytes, Infallible>>> + Send {
            let next = if self.remaining == 0 {
                None
            } else {
                self.remaining -= 1;
                self.produced
                    .fetch_add(1, std::sync::atomic::Ordering::SeqCst);
                Some(Ok(self.chunk.clone()))
            };
            std::future::ready(next)
        }
    }

    #[tokio::test]
    async fn memory_is_bounded_by_channel_depth() {
        use std::sync::Arc;
        use std::sync::atomic::{AtomicUsize, Ordering};

        const DEPTH: usize = 4;
        const CHUNKS: usize = 1024;
        let frame = format!("data: {}\n\n", "x".repeat(1000));
        let chunk = Bytes::from(frame.repeat(64)); // ~64 KiB, 64 frames
        let produced = Arc::new(AtomicUsize::new(0));
        let source = Generator {
            remaining: CHUNKS,
            chunk,
            produced: produced.clone(),
        };

        let (tx, mut rx) = mpsc::channel(DEPTH);
        let consumed = Arc::new(AtomicUsize::new(0));
        let (p, c) = (produced.clone(), consumed.clone());
        let sink_task = tokio::spawn(async move {
            let mut max_ahead = 0;
            while rx.recv().await.is_some() {
                let done = c.fetch_add(1, Ordering::SeqCst) + 1;
                max_ahead = max_ahead.max(p.load(Ordering::SeqCst) - done);
                tokio::task::yield_now().await; // a slow client
            }
            max_ahead
        });
        let mut obs = Recorder::default();
        relay(source, tx, &mut obs, RelayConfig::default()).await;
        let max_ahead = sink_task.await.unwrap();
        // channel depth + the chunk being sent + the one just produced
        assert!(
            max_ahead <= DEPTH + 2,
            "relay ran {max_ahead} chunks ahead of the client"
        );
        assert_eq!(obs.frames.len(), CHUNKS * 64);
    }
}
