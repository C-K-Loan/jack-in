//! HTTP side of the shell (blocking `ureq`, system trust store): reachability, pairing, inbox list and the SSE stream. Used only from the watcher thread and `--pair`.

use crate::logic::{Item, SseEvent, SseParser};
use std::io::{BufRead, BufReader};
use std::time::Duration;

fn agent(read: Duration) -> ureq::Agent {
    ureq::AgentBuilder::new()
        .timeout_connect(Duration::from_secs(8))
        .timeout_read(read)
        .timeout_write(Duration::from_secs(8))
        .build()
}

fn api(base: &url::Url, path: &str) -> String {
    format!("{}{}", base.as_str().trim_end_matches('/'), path)
}

/// True when the dash answers at all (even 401 without a token): the tailnet path and the dash are up.
pub fn reachable(base: &url::Url) -> bool {
    match agent(Duration::from_secs(8)).get(&api(base, "/api/v1/me")).call() {
        Ok(_) | Err(ureq::Error::Status(..)) => true,
        Err(_) => false,
    }
}

/// Exchange a one-time pairing code (made in the dash's Devices page) for a device token.
pub fn pair(base: &url::Url, code: &str, device_name: &str) -> Result<String, String> {
    let body = serde_json::json!({"code": code.trim().to_ascii_uppercase(), "platform": "desktop", "device_name": device_name});
    match agent(Duration::from_secs(15)).post(&api(base, "/api/v1/pair")).send_json(body) {
        Ok(r) => {
            let v: serde_json::Value = r.into_json().map_err(|e| e.to_string())?;
            v["token"].as_str().map(str::to_string).ok_or_else(|| "pair answer has no token".to_string())
        }
        Err(ureq::Error::Status(c, r)) => Err(format!("dash refused the code (HTTP {c}): {}", r.into_string().unwrap_or_default())),
        Err(e) => Err(format!("cannot reach the dash: {e}")),
    }
}

pub fn fetch_inbox(base: &url::Url, token: &str) -> Result<Vec<Item>, String> {
    let r = agent(Duration::from_secs(15))
        .get(&api(base, "/api/v1/inbox"))
        .set("Authorization", &format!("Bearer {token}"))
        .call()
        .map_err(|e| e.to_string())?;
    let v: serde_json::Value = r.into_json().map_err(|e| e.to_string())?;
    serde_json::from_value(v["items"].clone()).map_err(|e| e.to_string())
}

/// Hold `/api/v1/stream` open and call `on_event` for each event. `last_id` is sent as Last-Event-ID (so a reconnect replays what was missed) and kept up to date.
/// `on_event` returns false to drop the stream (e.g. after a `reset`). Always returns an Err: the stream only ends by the caller stopping it, the dash closing it, a read timeout (the dash heartbeats every 15 s, we wait 45 s) or a network error.
pub fn stream(base: &url::Url, token: &str, last_id: &mut Option<String>, mut on_event: impl FnMut(SseEvent) -> bool) -> Result<(), String> {
    let mut req = agent(Duration::from_secs(45))
        .get(&api(base, "/api/v1/stream"))
        .set("Authorization", &format!("Bearer {token}"))
        .set("Accept", "text/event-stream");
    if let Some(id) = last_id.as_deref() {
        req = req.set("Last-Event-ID", id);
    }
    let resp = req.call().map_err(|e| e.to_string())?;
    let mut rd = BufReader::new(resp.into_reader());
    let mut p = SseParser::default();
    let mut line = String::new();
    loop {
        line.clear();
        if rd.read_line(&mut line).map_err(|e| e.to_string())? == 0 {
            return Err("stream closed by the dash".into());
        }
        if let Some(ev) = p.line(&line) {
            if let Some(id) = &ev.id {
                *last_id = Some(id.clone());
            }
            if !on_event(ev) {
                return Err("stopped by the caller".into());
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::{Read, Write};
    use std::net::TcpListener;

    /// One-shot mock dash: answers the first request with `reply`, returns the request head it saw.
    fn mock(reply: &'static str) -> (url::Url, std::thread::JoinHandle<String>) {
        let l = TcpListener::bind("127.0.0.1:0").unwrap();
        let base = url::Url::parse(&format!("http://{}", l.local_addr().unwrap())).unwrap();
        let h = std::thread::spawn(move || {
            let (mut s, _) = l.accept().unwrap();
            let (mut buf, mut tmp) = (Vec::new(), [0u8; 4096]);
            loop {
                let n = s.read(&mut tmp).unwrap();
                buf.extend_from_slice(&tmp[..n]);
                let text = String::from_utf8_lossy(&buf).to_string();
                let Some(end) = text.find("\r\n\r\n") else { continue };
                let want = text
                    .to_ascii_lowercase()
                    .split("content-length: ")
                    .nth(1)
                    .and_then(|r| r.split("\r\n").next()?.parse::<usize>().ok())
                    .unwrap_or(0);
                if buf.len() >= end + 4 + want {
                    break;
                }
            }
            let n = buf.len();
            s.write_all(reply.as_bytes()).unwrap();
            String::from_utf8_lossy(&buf[..n]).to_string()
        });
        (base, h)
    }

    #[test]
    fn reachable_even_on_401_but_not_when_closed() {
        let (b, h) = mock("HTTP/1.0 401 Unauthorized\r\nContent-Length: 0\r\n\r\n");
        assert!(reachable(&b));
        h.join().unwrap();
        let dead = TcpListener::bind("127.0.0.1:0").unwrap();
        let b = url::Url::parse(&format!("http://{}", dead.local_addr().unwrap())).unwrap();
        drop(dead);
        assert!(!reachable(&b));
    }

    #[test]
    fn pair_ok_and_refused() {
        let (b, h) = mock("HTTP/1.0 200 OK\r\nContent-Type: application/json\r\nContent-Length: 15\r\n\r\n{\"token\":\"tkn\"}");
        assert_eq!(pair(&b, " abcd2345 ", "box").unwrap(), "tkn");
        let req = h.join().unwrap();
        assert!(req.starts_with("POST /api/v1/pair"), "{req}");
        assert!(req.contains("ABCD2345") && req.contains("\"desktop\"") && req.contains("\"box\""), "{req}");
        let (b, _h) = mock("HTTP/1.0 410 Gone\r\nContent-Length: 4\r\n\r\ngone");
        assert!(pair(&b, "X", "box").unwrap_err().contains("HTTP 410"));
        let (b, _h) = mock("HTTP/1.0 200 OK\r\nContent-Length: 2\r\n\r\n{}");
        assert!(pair(&b, "X", "box").unwrap_err().contains("no token"));
        let (b, _h) = mock("HTTP/1.0 200 OK\r\nContent-Length: 3\r\n\r\nnot");
        assert!(pair(&b, "X", "box").is_err());
        let dead = TcpListener::bind("127.0.0.1:0").unwrap();
        let b = url::Url::parse(&format!("http://{}", dead.local_addr().unwrap())).unwrap();
        drop(dead);
        assert!(pair(&b, "X", "box").unwrap_err().contains("cannot reach"));
    }

    #[test]
    fn inbox_list_with_bearer() {
        let body = "{\"items\":[{\"id\":\"q:1\",\"kind\":\"q\",\"name\":\"a\",\"text\":\"t\",\"extra\":1}]}";
        let reply: &'static str = Box::leak(format!("HTTP/1.0 200 OK\r\nContent-Length: {}\r\n\r\n{}", body.len(), body).into_boxed_str());
        let (b, h) = mock(reply);
        let items = fetch_inbox(&b, "TOK").unwrap();
        assert_eq!(items.len(), 1);
        assert_eq!(items[0].id, "q:1");
        assert!(h.join().unwrap().to_ascii_lowercase().contains("authorization: bearer tok"));
        let (b, _h) = mock("HTTP/1.0 401 Unauthorized\r\nContent-Length: 0\r\n\r\n");
        assert!(fetch_inbox(&b, "TOK").is_err());
        let (b, _h) = mock("HTTP/1.0 200 OK\r\nContent-Length: 12\r\n\r\n{\"items\":42}");
        assert!(fetch_inbox(&b, "TOK").is_err());
        let (b, _h) = mock("HTTP/1.0 200 OK\r\nContent-Length: 3\r\n\r\nnot");
        assert!(fetch_inbox(&b, "TOK").is_err());
    }

    #[test]
    fn stream_events_resume_id_and_close() {
        let reply =
            "HTTP/1.0 200 OK\r\nContent-Type: text/event-stream\r\n\r\nid: c2\nevent: hello\ndata: {}\n\n: hb\n\nid: c3\nevent: inbox.upsert\ndata: {\"id\":\"q:9\"}\n\n";
        let (b, h) = mock(reply);
        let mut last = Some("c1".to_string());
        let mut got = vec![];
        let r = stream(&b, "TOK", &mut last, |e| {
            got.push(e);
            true
        });
        assert_eq!(r.unwrap_err(), "stream closed by the dash");
        assert_eq!(got.iter().map(|e| e.event.as_str()).collect::<Vec<_>>(), ["hello", "inbox.upsert"]);
        assert_eq!(last.as_deref(), Some("c3"));
        let req = h.join().unwrap().to_ascii_lowercase();
        assert!(req.contains("last-event-id: c1") && req.contains("authorization: bearer tok"), "{req}");
        let (b, _h) = mock(reply);
        assert_eq!(stream(&b, "TOK", &mut None, |_| false).unwrap_err(), "stopped by the caller");
        let (b, _h) = mock("HTTP/1.0 401 Unauthorized\r\nContent-Length: 0\r\n\r\n");
        assert!(stream(&b, "TOK", &mut None, |_| true).is_err());
    }
}
