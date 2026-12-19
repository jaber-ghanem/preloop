//! Replays the llhttp corpus (`backend/tests/fixtures/gateway_llhttp/`),
//! recorded by driving httptools 0.8.0 itself
//! (`backend/tests/gateway_llhttp/recorder.py`): the same inputs, fed in the
//! same pieces, must give the same callbacks and the same `feed_data`
//! outcomes, and `parse_url` the same parts or the same error.

use std::fmt::Write as _;
use std::path::PathBuf;

use gateway_llhttp::{
    FeedError, HttpRequestParser, Leniency, Outcome, Protocol, Raised, View, parse_url,
};
use serde_json::{Value, json};

fn fixtures() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../../backend/tests/fixtures")
}

fn load(group: &str) -> Value {
    let path = fixtures()
        .join("gateway_llhttp")
        .join(format!("{group}.json"));
    serde_json::from_str(&std::fs::read_to_string(&path).unwrap()).unwrap()
}

/// SHA-256 (FIPS 180-4), for the digests the recorder writes for long
/// strings.
#[allow(
    clippy::many_single_char_names,
    clippy::too_many_lines,
    reason = "FIPS 180-4's names, in one piece"
)]
fn sha256(data: &[u8]) -> String {
    const K: [u32; 64] = [
        0x428a_2f98,
        0x7137_4491,
        0xb5c0_fbcf,
        0xe9b5_dba5,
        0x3956_c25b,
        0x59f1_11f1,
        0x923f_82a4,
        0xab1c_5ed5,
        0xd807_aa98,
        0x1283_5b01,
        0x2431_85be,
        0x550c_7dc3,
        0x72be_5d74,
        0x80de_b1fe,
        0x9bdc_06a7,
        0xc19b_f174,
        0xe49b_69c1,
        0xefbe_4786,
        0x0fc1_9dc6,
        0x240c_a1cc,
        0x2de9_2c6f,
        0x4a74_84aa,
        0x5cb0_a9dc,
        0x76f9_88da,
        0x983e_5152,
        0xa831_c66d,
        0xb003_27c8,
        0xbf59_7fc7,
        0xc6e0_0bf3,
        0xd5a7_9147,
        0x06ca_6351,
        0x1429_2967,
        0x27b7_0a85,
        0x2e1b_2138,
        0x4d2c_6dfc,
        0x5338_0d13,
        0x650a_7354,
        0x766a_0abb,
        0x81c2_c92e,
        0x9272_2c85,
        0xa2bf_e8a1,
        0xa81a_664b,
        0xc24b_8b70,
        0xc76c_51a3,
        0xd192_e819,
        0xd699_0624,
        0xf40e_3585,
        0x106a_a070,
        0x19a4_c116,
        0x1e37_6c08,
        0x2748_774c,
        0x34b0_bcb5,
        0x391c_0cb3,
        0x4ed8_aa4a,
        0x5b9c_ca4f,
        0x682e_6ff3,
        0x748f_82ee,
        0x78a5_636f,
        0x84c8_7814,
        0x8cc7_0208,
        0x90be_fffa,
        0xa450_6ceb,
        0xbef9_a3f7,
        0xc671_78f2,
    ];
    let mut h: [u32; 8] = [
        0x6a09_e667,
        0xbb67_ae85,
        0x3c6e_f372,
        0xa54f_f53a,
        0x510e_527f,
        0x9b05_688c,
        0x1f83_d9ab,
        0x5be0_cd19,
    ];
    let mut message = data.to_vec();
    let bits = (data.len() as u64).wrapping_mul(8);
    message.push(0x80);
    while message.len() % 64 != 56 {
        message.push(0);
    }
    message.extend_from_slice(&bits.to_be_bytes());
    for block in message.chunks(64) {
        let mut w = [0_u32; 64];
        for (i, word) in block.chunks(4).enumerate() {
            w[i] = u32::from_be_bytes([word[0], word[1], word[2], word[3]]);
        }
        for i in 16..64 {
            let s0 = w[i - 15].rotate_right(7) ^ w[i - 15].rotate_right(18) ^ (w[i - 15] >> 3);
            let s1 = w[i - 2].rotate_right(17) ^ w[i - 2].rotate_right(19) ^ (w[i - 2] >> 10);
            w[i] = w[i - 16]
                .wrapping_add(s0)
                .wrapping_add(w[i - 7])
                .wrapping_add(s1);
        }
        let [mut a, mut b, mut c, mut d, mut e, mut f, mut g, mut hh] = h;
        for i in 0..64 {
            let s1 = e.rotate_right(6) ^ e.rotate_right(11) ^ e.rotate_right(25);
            let ch = (e & f) ^ (!e & g);
            let t1 = hh
                .wrapping_add(s1)
                .wrapping_add(ch)
                .wrapping_add(K[i])
                .wrapping_add(w[i]);
            let s0 = a.rotate_right(2) ^ a.rotate_right(13) ^ a.rotate_right(22);
            let maj = (a & b) ^ (a & c) ^ (b & c);
            let t2 = s0.wrapping_add(maj);
            hh = g;
            g = f;
            f = e;
            e = d.wrapping_add(t1);
            d = c;
            c = b;
            b = a;
            a = t1.wrapping_add(t2);
        }
        for (slot, value) in h.iter_mut().zip([a, b, c, d, e, f, g, hh]) {
            *slot = slot.wrapping_add(value);
        }
    }
    h.iter().fold(String::new(), |mut out, word| {
        let _ = write!(out, "{word:08x}");
        out
    })
}

/// The recorder's `text`: latin-1, or length and digest past 256 bytes.
fn text(data: &[u8]) -> Value {
    if data.len() > 256 {
        json!({ "len": data.len(), "sha256": sha256(data) })
    } else {
        Value::String(data.iter().map(|&b| char::from(b)).collect())
    }
}

fn latin1(value: &Value) -> Vec<u8> {
    value
        .as_str()
        .unwrap()
        .chars()
        .map(|c| u8::try_from(u32::from(c)).unwrap())
        .collect()
}

/// A wire input: connection `n` of a wire case, as `_wire_inputs` builds it.
fn wire_input(id: &str) -> Vec<u8> {
    let (case, connection) = id.rsplit_once('.').unwrap();
    let connection: usize = connection.parse().unwrap();
    let path = fixtures().join("gateway_wire").join(format!("{case}.json"));
    let doc: Value = serde_json::from_str(&std::fs::read_to_string(path).unwrap()).unwrap();
    let mut seen = 0;
    let mut data = Vec::new();
    for event in doc["events"].as_array().unwrap() {
        if event.get("connect").is_some() {
            if !data.is_empty() || seen != connection {
                if seen == connection {
                    return data;
                }
                data.clear();
            }
            seen += 1;
        } else if let Some(parts) = event.get("send") {
            if seen != connection {
                continue;
            }
            for part in parts.as_array().unwrap() {
                match part {
                    Value::String(_) => data.extend(latin1(part)),
                    repeat => {
                        let piece = latin1(&repeat["repeat"]);
                        for _ in 0..repeat["times"].as_u64().unwrap() {
                            data.extend_from_slice(&piece);
                        }
                    }
                }
            }
        }
    }
    data
}

struct Recorder {
    events: Vec<Value>,
    raise_on: Option<(String, u64)>,
    counts: std::collections::HashMap<&'static str, u64>,
}

impl Recorder {
    fn maybe_raise(&mut self, callback: &'static str) -> Outcome {
        let count = self.counts.entry(callback).or_default();
        *count += 1;
        if self
            .raise_on
            .as_ref()
            .is_some_and(|(name, n)| name == callback && *n == *count)
        {
            self.events.push(json!(["raised", callback]));
            return Err(Raised);
        }
        Ok(())
    }
}

impl Protocol for Recorder {
    fn on_message_begin(&mut self, _: &View<'_>) -> Outcome {
        self.events.push(json!(["message_begin"]));
        self.maybe_raise("message_begin")
    }

    fn on_url(&mut self, _: &View<'_>, url: &[u8]) -> Outcome {
        self.events.push(json!(["url", text(url)]));
        self.maybe_raise("url")
    }

    fn on_header(&mut self, _: &View<'_>, name: Vec<u8>, value: Vec<u8>) -> Outcome {
        self.events
            .push(json!(["header", text(&name), text(&value)]));
        self.maybe_raise("header")
    }

    fn on_headers_complete(&mut self, parser: &View<'_>) -> Outcome {
        self.events.push(json!([
            "headers_complete",
            parser.get_http_version(),
            parser.get_method(),
            parser.should_upgrade(),
            parser.should_keep_alive()
        ]));
        self.maybe_raise("headers_complete")
    }

    fn on_body(&mut self, _: &View<'_>, body: &[u8]) -> Outcome {
        self.events.push(json!(["body", text(body)]));
        self.maybe_raise("body")
    }

    fn on_message_complete(&mut self, parser: &View<'_>) -> Outcome {
        self.events
            .push(json!(["message_complete", parser.should_keep_alive()]));
        self.maybe_raise("message_complete")
    }
}

/// Feed `data` as the run says; return the events and the outcomes.
fn replay(data: &[u8], run: &Value) -> (Vec<Value>, Vec<Value>) {
    let pieces: Vec<&[u8]> = match &run["cuts"] {
        Value::Null => data.chunks(1).collect(),
        cuts => {
            let mut pieces = Vec::new();
            let mut start = 0;
            for cut in cuts.as_array().unwrap() {
                // Python slices clamp at the end of the input.
                let cut = usize::try_from(cut.as_u64().unwrap())
                    .unwrap()
                    .min(data.len());
                pieces.push(&data[start.min(cut)..cut]);
                start = cut;
            }
            pieces.push(&data[start..]);
            pieces
        }
    };
    let mut parser = HttpRequestParser::new();
    if run.get("lenient") != Some(&json!(false)) {
        parser.set_dangerous_leniency(Leniency::DataAfterClose, true);
    }
    let raise_on = run
        .get("raise_on")
        .map(|r| (r[0].as_str().unwrap().to_owned(), r[1].as_u64().unwrap()));
    let mut recorder = Recorder {
        events: Vec::new(),
        raise_on,
        counts: std::collections::HashMap::new(),
    };
    let mut feeds = Vec::new();
    for piece in pieces {
        let outcome = parser.feed_data(piece, &mut recorder);
        let n = recorder.events.len();
        feeds.push(match outcome {
            Ok(()) => json!([n, "ok"]),
            Err(FeedError::Upgrade(offset)) => json!([n, "upgrade", offset]),
            Err(FeedError::Error(kind, message)) => json!([n, "error", kind.name(), message]),
        });
    }
    (recorder.events, feeds)
}

fn check_group(group: &str) {
    let doc = load(group);
    let cases = doc["cases"].as_array().unwrap();
    let mut failures = Vec::new();
    let mut runs = 0;
    for case in cases {
        let id = case["id"].as_str().unwrap();
        let data = if group == "wire" {
            let data = wire_input(id);
            assert_eq!(text(&data), case["input"], "{id}: input rebuilt wrong");
            data
        } else {
            latin1(&case["input"])
        };
        let stored = case["runs"].as_array().unwrap();
        for (index, run) in stored.iter().enumerate() {
            runs += 1;
            let expected_events = run.get("events").unwrap_or_else(|| {
                &stored[usize::try_from(run["same_as"].as_u64().unwrap()).unwrap()]["events"]
            });
            let (events, feeds) = replay(&data, run);
            if Value::Array(events.clone()) != *expected_events
                || Value::Array(feeds.clone()) != run["feeds"]
            {
                failures.push(format!(
                    "{group} {id} run {index} ({})\n  expected {expected_events}\n           {}\n  got      {}\n           {}",
                    json!({"cuts": run["cuts"], "lenient": run.get("lenient"), "raise_on": run.get("raise_on")}),
                    run["feeds"],
                    Value::Array(events),
                    Value::Array(feeds),
                ));
            }
        }
    }
    let shown: Vec<_> = failures.iter().take(5).collect();
    assert!(
        failures.is_empty(),
        "{} of {runs} runs differ in {group}; first:\n{}",
        failures.len(),
        shown
            .iter()
            .map(|s| s.as_str())
            .collect::<Vec<_>>()
            .join("\n")
    );
}

#[test]
fn handmade_inputs_parse_as_httptools_parses_them() {
    check_group("handmade");
}

#[test]
fn wire_inputs_parse_as_httptools_parses_them() {
    check_group("wire");
}

#[test]
fn every_byte_at_every_position_parses_as_httptools_parses_it() {
    check_group("bytes");
}

#[test]
fn mutants_parse_as_httptools_parses_them() {
    check_group("mutants");
}

#[test]
fn urls_parse_as_httptools_parses_them() {
    let doc = load("urls");
    let mut failures = Vec::new();
    for case in doc["cases"].as_array().unwrap() {
        let id = case["id"].as_str().unwrap();
        let input = if id == "max_length" {
            [b"/".as_slice(), &vec![b'a'; 65534]].concat()
        } else if id == "over_length" {
            [b"/".as_slice(), &vec![b'a'; 65535]].concat()
        } else {
            latin1(&case["input"])
        };
        assert_eq!(text(&input), case["input"], "{id}: input rebuilt wrong");
        let got = match parse_url(&input) {
            Ok(url) => {
                let part = |p: &Option<Vec<u8>>| p.as_deref().map_or(Value::Null, text);
                json!({"url": {
                    "schema": part(&url.schema),
                    "host": part(&url.host),
                    "port": url.port,
                    "path": part(&url.path),
                    "query": part(&url.query),
                    "fragment": part(&url.fragment),
                    "userinfo": part(&url.userinfo),
                }})
            }
            Err(error) => json!({ "error": error.0 }),
        };
        let mut expected = case.clone();
        let expected = expected.as_object_mut().unwrap();
        expected.remove("id");
        expected.remove("input");
        if got != Value::Object(expected.clone()) {
            failures.push(format!("{id}: expected {expected:?}, got {got}"));
        }
    }
    assert!(failures.is_empty(), "{}", failures.join("\n"));
}

#[test]
fn the_digest_is_sha256() {
    assert_eq!(
        sha256(b"abc"),
        "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
    );
    assert_eq!(
        sha256(&[b'a'; 1000]),
        "41edece42d63e8d9bf515a9ba6932e1c20cbc9f5a5d134645adb5db1b9737ea3"
    );
}
