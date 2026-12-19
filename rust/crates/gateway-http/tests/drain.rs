//! `gf.deploy.sigterm_drain` and `gf.stream.shutdown_drain`: after the stop
//! signal the listener refuses new connections, the process stays up while a
//! stream is open, the stream completes, and only then does the server end.

use std::time::Duration;

use axum::{
    Router,
    body::{Body, Bytes},
    response::Response,
    routing::get,
};
use gateway_http::serve::{Drain, Signal, serve_until};
use http_body_util::channel::Channel;
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream};
use tokio::sync::{Mutex, oneshot};

type Slot<T> = std::sync::Arc<Mutex<Option<T>>>;

/// A route that sends one frame, waits for `release`, then sends another.
fn stream_app(release: Slot<oneshot::Receiver<()>>) -> Router {
    Router::new().route(
        "/stream",
        get(move || {
            let release = release.clone();
            async move {
                let (mut tx, body) = Channel::<Bytes>::new(4);
                tokio::spawn(async move {
                    tx.send_data(Bytes::from_static(b"data: one\n\n"))
                        .await
                        .unwrap();
                    if let Some(rx) = release.lock().await.take() {
                        let _ = rx.await;
                    }
                    let _ = tx.send_data(Bytes::from_static(b"data: two\n\n")).await;
                });
                Response::builder()
                    .header("content-type", "text/event-stream")
                    .body(Body::new(body))
                    .unwrap()
            }
        }),
    )
}

async fn read_until(stream: &mut TcpStream, needle: &str) -> String {
    let mut seen = Vec::new();
    let mut buf = [0_u8; 1024];
    while !String::from_utf8_lossy(&seen).contains(needle) {
        let n = tokio::time::timeout(Duration::from_secs(5), stream.read(&mut buf))
            .await
            .expect("timed out waiting for the stream")
            .unwrap();
        assert!(n > 0, "stream closed before {needle:?}: {seen:?}");
        seen.extend_from_slice(&buf[..n]);
    }
    String::from_utf8_lossy(&seen).into_owned()
}

#[tokio::test]
async fn an_open_stream_finishes_after_the_signal_and_new_connections_are_refused() {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let (release_tx, release_rx) = oneshot::channel();
    let (signal_tx, signal_rx) = oneshot::channel();
    let app = stream_app(std::sync::Arc::new(Mutex::new(Some(release_rx))));
    let server = tokio::spawn(serve_until(
        listener,
        app,
        async move {
            let _ = signal_rx.await;
            Signal::Term
        },
        None,
    ));

    let mut client = TcpStream::connect(addr).await.unwrap();
    client
        .write_all(b"GET /stream HTTP/1.1\r\nhost: x\r\nconnection: close\r\n\r\n")
        .await
        .unwrap();
    read_until(&mut client, "data: one").await;

    signal_tx.send(()).unwrap();
    // The listener closes: new connections are refused.
    let mut refused = false;
    for _ in 0..40 {
        if TcpStream::connect(addr).await.is_err() {
            refused = true;
            break;
        }
        tokio::time::sleep(Duration::from_millis(25)).await;
    }
    assert!(refused, "the listener still accepts after the signal");
    // The process stays alive while the stream is open.
    tokio::time::sleep(Duration::from_millis(100)).await;
    assert!(!server.is_finished(), "the server ended with a stream open");

    release_tx.send(()).unwrap();
    let rest = read_until(&mut client, "data: two").await;
    assert!(rest.contains("data: two"));
    let stopped = tokio::time::timeout(Duration::from_secs(5), server)
        .await
        .expect("the server did not stop after the stream ended")
        .unwrap()
        .unwrap();
    assert_eq!(stopped.signal, Signal::Term);
    assert_eq!(stopped.drain, Drain::Completed);
}

#[tokio::test]
async fn a_stream_that_never_ends_is_cut_at_the_drain_cap() {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let (_hold, release_rx) = oneshot::channel::<()>();
    let (signal_tx, signal_rx) = oneshot::channel();
    let app = stream_app(std::sync::Arc::new(Mutex::new(Some(release_rx))));
    let server = tokio::spawn(serve_until(
        listener,
        app,
        async move {
            let _ = signal_rx.await;
            Signal::Interrupt
        },
        Some(Duration::from_millis(200)),
    ));
    let mut client = TcpStream::connect(addr).await.unwrap();
    client
        .write_all(b"GET /stream HTTP/1.1\r\nhost: x\r\nconnection: close\r\n\r\n")
        .await
        .unwrap();
    read_until(&mut client, "data: one").await;
    signal_tx.send(()).unwrap();
    let stopped = tokio::time::timeout(Duration::from_secs(5), server)
        .await
        .expect("the cap did not end the drain")
        .unwrap()
        .unwrap();
    assert_eq!(stopped.drain, Drain::CapReached);
    assert_eq!(stopped.signal.exit_status(), 130);
}
