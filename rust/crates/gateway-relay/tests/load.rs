//! T2.4 / T6.3 load scenarios for the relay: long streams, slow and stopped
//! clients, disconnects, upstream stalls, oversize records and many streams.
//!
//! Memory is accounted, not sampled: a gauge adds the bytes a source hands
//! the relay and subtracts the bytes the client has taken, so its peak is the
//! most the relay and its channel ever held for the stream. (A counting
//! allocator would need `unsafe`, which the workspace forbids.) The parser's
//! own bound is covered by the oversize scenarios and the unit tests.

#![allow(
    clippy::cast_possible_wrap,
    clippy::cast_possible_truncation,
    reason = "byte counts here are far below i64::MAX"
)]

use std::convert::Infallible;
use std::future::Future;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, AtomicI64, AtomicU64, Ordering};
use std::time::Duration;

use bytes::Bytes;
use gateway_relay::relay::{ByteSource, Metrics, Observer, Outcome, RelayConfig, relay};
use gateway_relay::sse::SseFrame;
use tokio::sync::mpsc;
use tokio::task::JoinSet;

const FRAME: &str = "data: 0123456789\n\n"; // 18 bytes
const DEPTH: usize = 4;

/// Bytes held between a source and its client, with the peak it reached.
#[derive(Default)]
struct Gauge {
    held: AtomicI64,
    peak: AtomicI64,
    polls: AtomicU64,
}

impl Gauge {
    fn add(&self, n: usize) {
        let now = self.held.fetch_add(n as i64, Ordering::SeqCst) + n as i64;
        self.peak.fetch_max(now, Ordering::SeqCst);
    }
    fn sub(&self, n: usize) {
        self.held.fetch_sub(n as i64, Ordering::SeqCst);
    }
    fn peak(&self) -> i64 {
        self.peak.load(Ordering::SeqCst)
    }
}

/// Makes `chunks` chunks on demand and notes when the relay drops it.
struct Generator {
    remaining: usize,
    chunk: Bytes,
    gauge: Arc<Gauge>,
    dropped: Arc<AtomicBool>,
    produced: Arc<AtomicU64>,
}

impl Generator {
    fn new(chunks: usize, chunk: Bytes, gauge: &Arc<Gauge>) -> Self {
        Self {
            remaining: chunks,
            chunk,
            gauge: gauge.clone(),
            dropped: Arc::default(),
            produced: Arc::default(),
        }
    }
}

impl Drop for Generator {
    fn drop(&mut self) {
        self.dropped.store(true, Ordering::SeqCst);
    }
}

impl ByteSource for Generator {
    type Error = Infallible;
    fn next_chunk(&mut self) -> impl Future<Output = Option<Result<Bytes, Infallible>>> + Send {
        self.gauge.polls.fetch_add(1, Ordering::SeqCst);
        let next = if self.remaining == 0 {
            None
        } else {
            self.remaining -= 1;
            self.gauge.add(self.chunk.len());
            self.produced.fetch_add(1, Ordering::SeqCst);
            Some(Ok(self.chunk.clone()))
        };
        std::future::ready(next)
    }
}

#[derive(Default, Debug)]
struct Counts {
    frames: u64,
    completes: u32,
    disconnects: u32,
}

impl Observer for Counts {
    fn on_frame(&mut self, _frame: &SseFrame) {
        self.frames += 1;
    }
    fn on_complete(&mut self, _metrics: &Metrics) {
        self.completes += 1;
    }
    fn on_disconnect(&mut self, _metrics: &Metrics) {
        self.disconnects += 1;
    }
}

#[derive(Clone, Copy)]
enum Client {
    Fast,
    /// Sleeps this long after every chunk.
    Slow(Duration),
    /// Takes this many chunks, then goes away.
    LeaveAfter(usize),
}

/// Returns the bytes the client received.
async fn run_client(mut rx: mpsc::Receiver<Bytes>, gauge: Arc<Gauge>, mode: Client) -> u64 {
    let mut taken = 0u64;
    let mut chunks = 0usize;
    while let Some(chunk) = rx.recv().await {
        gauge.sub(chunk.len());
        taken += chunk.len() as u64;
        chunks += 1;
        match mode {
            Client::Fast => tokio::task::yield_now().await,
            Client::Slow(d) => tokio::time::sleep(d).await,
            Client::LeaveAfter(n) if chunks >= n => break,
            Client::LeaveAfter(_) => {}
        }
    }
    // Whatever was still queued when the client left is no longer held.
    rx.close();
    while let Ok(chunk) = rx.try_recv() {
        gauge.sub(chunk.len());
    }
    taken
}

struct Run {
    counts: Counts,
    metrics: Metrics,
    completed: bool,
    received: u64,
    produced: u64,
    dropped: bool,
}

async fn run_stream(
    chunks: usize,
    frames_per_chunk: usize,
    mode: Client,
    gauge: &Arc<Gauge>,
) -> Run {
    let source = Generator::new(chunks, Bytes::from(FRAME.repeat(frames_per_chunk)), gauge);
    let (dropped, produced) = (source.dropped.clone(), source.produced.clone());
    let (tx, rx) = mpsc::channel(DEPTH);
    let client = tokio::spawn(run_client(rx, gauge.clone(), mode));
    let mut counts = Counts::default();
    let outcome = relay(source, tx, &mut counts, RelayConfig::default()).await;
    let (metrics, completed) = match outcome {
        Outcome::Completed(m) => (m, true),
        Outcome::ClientDisconnected(m) => (m, false),
        Outcome::UpstreamError { .. } => unreachable!("the generator never fails"),
    };
    Run {
        counts,
        metrics,
        completed,
        received: client.await.unwrap(),
        produced: produced.load(Ordering::SeqCst),
        dropped: dropped.load(Ordering::SeqCst),
    }
}

/// Channel depth, the chunk in the relay's hands, and the one just made.
fn bound(chunk_len: usize) -> i64 {
    ((DEPTH + 2) * chunk_len) as i64
}

#[tokio::test]
async fn a_million_frames_never_hold_more_than_the_channel_depth() {
    const PER_CHUNK: usize = 100;
    let gauge = Arc::new(Gauge::default());
    let run = run_stream(10_000, PER_CHUNK, Client::Fast, &gauge).await;
    assert!(run.completed);
    assert_eq!(run.counts.frames, 1_000_000);
    assert_eq!(run.received, 1_000_000 * FRAME.len() as u64);
    assert_eq!(run.metrics.bytes, run.received);
    assert!(
        gauge.peak() <= bound(PER_CHUNK * FRAME.len()),
        "peak {} bytes held",
        gauge.peak()
    );
    assert_eq!(gauge.held.load(Ordering::SeqCst), 0);
}

#[tokio::test]
async fn peak_memory_does_not_grow_with_stream_length() {
    let mut peaks = Vec::new();
    for chunks in [100, 1_000, 10_000] {
        let gauge = Arc::new(Gauge::default());
        run_stream(chunks, 10, Client::Fast, &gauge).await;
        peaks.push(gauge.peak());
    }
    assert!(
        peaks[2] <= peaks[0].max(bound(10 * FRAME.len())),
        "peaks by length: {peaks:?}"
    );
}

#[tokio::test(start_paused = true)]
async fn a_slow_client_paces_the_upstream() {
    const PER_CHUNK: usize = 50;
    let gauge = Arc::new(Gauge::default());
    let started = tokio::time::Instant::now();
    let run = run_stream(
        200,
        PER_CHUNK,
        Client::Slow(Duration::from_millis(10)),
        &gauge,
    )
    .await;
    assert!(run.completed);
    // The upstream is instant, so the stream takes as long as the client does.
    assert!(started.elapsed() >= Duration::from_millis(10) * 199);
    assert!(gauge.peak() <= bound(PER_CHUNK * FRAME.len()));
    assert_eq!(run.received, run.metrics.bytes);
}

#[tokio::test(start_paused = true)]
async fn a_client_that_stops_reading_stops_the_upstream_without_spinning() {
    let gauge = Arc::new(Gauge::default());
    let source = Generator::new(1_000_000, Bytes::from(FRAME.repeat(10)), &gauge);
    let (dropped, produced) = (source.dropped.clone(), source.produced.clone());
    let (tx, rx) = mpsc::channel(DEPTH);
    let task = tokio::spawn(async move {
        let mut counts = Counts::default();
        let outcome = relay(source, tx, &mut counts, RelayConfig::default()).await;
        (outcome, counts)
    });

    // An hour of virtual time with nobody reading.
    tokio::time::sleep(Duration::from_hours(1)).await;
    let polls = gauge.polls.load(Ordering::SeqCst);
    assert!(
        produced.load(Ordering::SeqCst) <= (DEPTH + 2) as u64,
        "{} chunks made for a client that reads none",
        produced.load(Ordering::SeqCst)
    );
    assert!(gauge.peak() <= bound(10 * FRAME.len()));
    assert!(!task.is_finished());
    tokio::time::sleep(Duration::from_hours(1)).await;
    assert_eq!(
        gauge.polls.load(Ordering::SeqCst),
        polls,
        "relay is polling"
    );

    drop(rx);
    let (outcome, counts) = task.await.unwrap();
    assert!(matches!(outcome, Outcome::ClientDisconnected(_)));
    assert_eq!((counts.disconnects, counts.completes), (1, 0));
    assert!(dropped.load(Ordering::SeqCst));
}

#[tokio::test]
async fn a_client_leaving_at_any_point_is_reported_once_and_frees_the_upstream() {
    let mut state = 0x9e37_79b9_7f4a_7c15_u64;
    for _ in 0..60 {
        state ^= state << 13;
        state ^= state >> 7;
        state ^= state << 17;
        let leave = 1 + (state % 200) as usize;
        let gauge = Arc::new(Gauge::default());
        let run = run_stream(1_000, 5, Client::LeaveAfter(leave), &gauge).await;
        assert!(!run.completed, "leave after {leave}");
        assert_eq!((run.counts.disconnects, run.counts.completes), (1, 0));
        assert!(run.dropped, "upstream kept after the client left ({leave})");
        assert!(
            run.produced <= (leave + DEPTH + 2) as u64,
            "{} chunks made for a client that left after {leave}",
            run.produced
        );
        // At most the chunk the relay was sending when the client left.
        assert!(gauge.held.load(Ordering::SeqCst) <= 5 * FRAME.len() as i64);
    }
}

#[tokio::test(start_paused = true)]
async fn an_upstream_stall_holds_nothing_and_then_resumes() {
    let (utx, urx) = mpsc::channel::<Result<Bytes, Infallible>>(2);
    let (tx, mut rx) = mpsc::channel(DEPTH);
    let task = tokio::spawn(async move {
        let mut counts = Counts::default();
        let outcome = relay(urx, tx, &mut counts, RelayConfig::default()).await;
        (outcome, counts)
    });
    utx.send(Ok(Bytes::from_static(b"data: a\n\n")))
        .await
        .unwrap();
    assert_eq!(rx.recv().await.unwrap().len(), 9);

    tokio::time::sleep(Duration::from_hours(6)).await;
    assert!(
        !task.is_finished(),
        "the relay has no idle limit of its own"
    );

    utx.send(Ok(Bytes::from_static(b"data: [DONE]\n\n")))
        .await
        .unwrap();
    drop(utx);
    assert_eq!(rx.recv().await.unwrap().len(), 14);
    let (outcome, counts) = task.await.unwrap();
    let Outcome::Completed(m) = outcome else {
        panic!("completes")
    };
    assert_eq!(counts.frames, 2);
    assert!(m.ttlb.unwrap() >= Duration::from_hours(6));
}

/// Python's body iterator is a sync generator pulled on a worker thread, and
/// `GatewayStreamingResponse` drains the in-flight pull before cleanup, so a
/// client that leaves during a silent upstream is acted on when that pull
/// returns. The relay matches: it reports the disconnect at its next send.
#[tokio::test(start_paused = true)]
async fn a_client_leaving_during_a_stall_is_acted_on_when_the_pull_returns() {
    let (utx, urx) = mpsc::channel::<Result<Bytes, Infallible>>(2);
    let (tx, mut rx) = mpsc::channel(DEPTH);
    let task = tokio::spawn(async move {
        let mut counts = Counts::default();
        let outcome = relay(urx, tx, &mut counts, RelayConfig::default()).await;
        (outcome, counts)
    });
    utx.send(Ok(Bytes::from_static(b"data: a\n\n")))
        .await
        .unwrap();
    rx.recv().await.unwrap();
    drop(rx);
    tokio::time::sleep(Duration::from_mins(1)).await;
    assert!(!task.is_finished(), "the pull is still outstanding");

    utx.send(Ok(Bytes::from_static(b"data: b\n\n")))
        .await
        .unwrap();
    let (outcome, counts) = task.await.unwrap();
    assert!(matches!(outcome, Outcome::ClientDisconnected(_)));
    assert_eq!((counts.disconnects, counts.completes), (1, 0));
    assert!(
        utx.send(Ok(Bytes::new())).await.is_err(),
        "upstream released"
    );
}

#[tokio::test]
async fn an_oversize_record_stops_observation_only_and_memory_stays_bounded() {
    const CHUNK: usize = 64 * 1024;
    const LIMIT: usize = 1024 * 1024;
    let gauge = Arc::new(Gauge::default());

    // A stream of one 16 MiB record with no terminator, in 64 KiB chunks.
    let record = Bytes::from(format!("data: {}", "x".repeat(CHUNK - 6)));
    let source = Generator::new(256, record, &gauge);
    let (tx, rx) = mpsc::channel(DEPTH);
    let client = tokio::spawn(run_client(rx, gauge.clone(), Client::Fast));
    let mut counts = Counts::default();
    let outcome = relay(
        source,
        tx,
        &mut counts,
        RelayConfig {
            max_frame_bytes: LIMIT,
        },
    )
    .await;
    let Outcome::Completed(m) = outcome else {
        panic!("completes")
    };
    assert!(m.observation_failed);
    assert_eq!(counts.frames, 0);
    assert_eq!(client.await.unwrap(), (256 * CHUNK) as u64);
    assert!(gauge.peak() <= bound(CHUNK));

    // A neighbour with ordinary frames is not affected.
    let gauge = Arc::new(Gauge::default());
    let run = run_stream(100, 10, Client::Fast, &gauge).await;
    assert!(!run.metrics.observation_failed);
    assert_eq!(run.counts.frames, 1_000);
}

#[tokio::test(start_paused = true)]
async fn a_thousand_mixed_streams_finish_within_the_summed_bound() {
    const STREAMS: usize = 1_000;
    const PER_CHUNK: usize = 20;
    let gauge = Arc::new(Gauge::default());
    let mut set = JoinSet::new();
    for i in 0..STREAMS {
        let gauge = gauge.clone();
        set.spawn(async move {
            let mode = match i % 4 {
                0 => Client::Fast,
                1 => Client::Slow(Duration::from_millis(5)),
                2 => Client::LeaveAfter(1 + i % 17),
                _ => Client::Slow(Duration::from_millis(50)),
            };
            let run = run_stream(100, PER_CHUNK, mode, &gauge).await;
            (matches!(mode, Client::LeaveAfter(_)), run)
        });
    }
    let (mut completed, mut left) = (0, 0_i64);
    while let Some(done) = set.join_next().await {
        let (leaves, run) = done.unwrap();
        if leaves {
            left += 1;
            assert_eq!((run.counts.disconnects, run.counts.completes), (1, 0));
            assert!(run.dropped);
        } else {
            completed += 1;
            assert!(run.completed);
            assert_eq!(run.counts.frames, 100 * PER_CHUNK as u64);
        }
    }
    assert_eq!((completed, left), (750, 250));
    assert!(
        gauge.peak() <= STREAMS as i64 * bound(PER_CHUNK * FRAME.len()),
        "peak {} bytes across {STREAMS} streams",
        gauge.peak()
    );
    // Each leaver may have dropped the one chunk it was sending.
    assert!(gauge.held.load(Ordering::SeqCst) <= left * (PER_CHUNK * FRAME.len()) as i64);
}

/// Ten million frames on the real clock. Run by hand:
/// `cargo test -p gateway-relay --release --test load -- --ignored`
#[tokio::test]
#[ignore = "a long soak; run by hand"]
async fn soak_ten_million_frames() {
    const PER_CHUNK: usize = 100;
    let gauge = Arc::new(Gauge::default());
    let run = run_stream(100_000, PER_CHUNK, Client::Fast, &gauge).await;
    assert!(run.completed);
    assert_eq!(run.counts.frames, 10_000_000);
    assert!(gauge.peak() <= bound(PER_CHUNK * FRAME.len()));
}
