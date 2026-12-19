//! SSE parsing and streaming relay for the Preloop Rust gateway (T2.4).
//!
//! [`sse`] is the frame parser and encoder, a port of the reference parser
//! the golden wire corpus is recorded with
//! (`backend/tests/gateway_golden/sse.py`). [`relay`] moves an upstream byte
//! stream to a client with backpressure and the lifecycle ordering the Python
//! `GatewayStreamingResponse` guarantees.

pub mod relay;
pub mod sse;
