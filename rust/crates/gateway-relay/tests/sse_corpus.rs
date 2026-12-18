//! The SSE parser against the golden wire corpus.
//!
//! Fixtures hold the client-facing frames the Python gateway sent, parsed
//! (`event`, decoded `data`, `data_is_json`). Each stream is re-encoded,
//! cut at every byte offset and fed to the Rust parser, which must return
//! the same frames. This proves the parser reads what the gateway writes;
//! provider-to-client translation is T3.x.

use std::fs;
use std::path::PathBuf;

use gateway_relay::sse::{SseFrame, SseParser};
use serde_json::Value;

fn corpus_dir() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../../backend/tests/fixtures/gateway_golden")
}

fn wire(frame: &Value) -> SseFrame {
    let data = if frame["data_is_json"].as_bool().unwrap_or(true) {
        serde_json::to_string(&frame["data"]).unwrap()
    } else {
        frame["data"].as_str().unwrap().to_owned()
    };
    SseFrame {
        event: frame["event"].as_str().map(str::to_owned),
        data,
    }
}

fn parse(chunks: &[&[u8]]) -> Vec<SseFrame> {
    let mut parser = SseParser::default();
    let mut out = Vec::new();
    for chunk in chunks {
        out.extend(parser.push(chunk).unwrap());
    }
    out.extend(parser.finish().unwrap());
    out
}

#[test]
fn recorded_streams_round_trip_at_every_split() {
    let (mut streams, mut frames) = (0, 0);
    for entry in fs::read_dir(corpus_dir()).unwrap() {
        let path = entry.unwrap().path();
        if path.extension().is_none_or(|e| e != "json") {
            continue;
        }
        let doc: Value = serde_json::from_str(&fs::read_to_string(&path).unwrap()).unwrap();
        let Some(recorded) = doc["gateway_response"]["sse_frames"].as_array() else {
            continue;
        };
        let expected: Vec<SseFrame> = recorded.iter().map(wire).collect();
        let body: Vec<u8> = expected
            .iter()
            .flat_map(|f| f.encode().into_bytes())
            .collect();
        let id = doc["id"].as_str().unwrap();

        assert_eq!(parse(&[&body]), expected, "{id}: whole body");
        for cut in 0..=body.len() {
            assert_eq!(
                parse(&[&body[..cut], &body[cut..]]),
                expected,
                "{id}: cut at {cut}"
            );
        }
        let single: Vec<&[u8]> = body.chunks(1).collect();
        assert_eq!(parse(&single), expected, "{id}: one byte at a time");
        streams += 1;
        frames += expected.len();
    }
    assert!(
        streams >= 40 && frames >= 200,
        "corpus not found? {streams} streams, {frames} frames"
    );
}
