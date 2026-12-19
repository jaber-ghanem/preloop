//! T6.1 differential fuzz corpus for the SSE parser, and chunking invariants.

use std::fs;
use std::path::PathBuf;

use gateway_relay::sse::{SseFrame, SseParser};
use serde_json::Value;

fn load() -> Vec<Value> {
    let path = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("../../../backend/tests/fixtures/gateway_fuzz/sse_wire.json");
    let doc: Value = serde_json::from_str(&fs::read_to_string(path).unwrap()).unwrap();
    doc["cases"].as_array().unwrap().clone()
}

fn parse(chunks: &[&[u8]]) -> Result<Vec<SseFrame>, String> {
    let mut parser = SseParser::default();
    let mut out = Vec::new();
    for chunk in chunks {
        out.extend(parser.push(chunk).map_err(|e| e.to_string())?);
    }
    out.extend(parser.finish().map_err(|e| e.to_string())?);
    Ok(out)
}

fn expected(case: &Value) -> Vec<SseFrame> {
    case["expect"]
        .as_array()
        .unwrap()
        .iter()
        .map(|f| SseFrame {
            event: f["event"].as_str().map(str::to_owned),
            data: f["data"].as_str().unwrap().to_owned(),
        })
        .collect()
}

#[test]
fn wire_bodies_parse_like_the_reference_parser_at_every_split() {
    let cases = load();
    assert!(cases.len() >= 1000);
    let (mut differing, mut shown) = (0, Vec::new());
    for (index, case) in cases.iter().enumerate() {
        let wire = case["wire"].as_str().unwrap().as_bytes();
        let want = expected(case);
        let mut variants: Vec<Vec<&[u8]>> = vec![vec![wire]];
        variants.push(wire.chunks(1).collect());
        for cut in 0..=wire.len().min(64) {
            variants.push(vec![&wire[..cut], &wire[cut..]]);
        }
        for chunks in variants {
            let got = parse(&chunks);
            if got.as_ref() != Ok(&want) {
                differing += 1;
                if shown.len() < 6 {
                    shown.push(format!(
                        "[{index}] {:?} in {} chunks\n  expected {want:?}\n  got      {got:?}",
                        case["wire"],
                        chunks.len()
                    ));
                }
                break;
            }
        }
    }
    assert!(
        differing == 0,
        "{differing} of {} bodies differ:\n{}",
        cases.len(),
        shown.join("\n")
    );
}

#[test]
fn an_oversize_record_errors_without_panicking_whatever_the_chunking() {
    let mut body = b"data: ".to_vec();
    body.extend(std::iter::repeat_n(b'x', 5000));
    body.extend_from_slice(b"\n\n");
    for size in [1, 7, 64, 4096, 10_000] {
        let mut parser = SseParser::new(1024);
        let mut failed = false;
        for chunk in body.chunks(size) {
            if parser.push(chunk).is_err() {
                failed = true;
                break;
            }
        }
        assert!(failed, "no error with chunk size {size}");
    }
}
