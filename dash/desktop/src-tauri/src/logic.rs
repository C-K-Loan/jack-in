//! Pure logic of the shell: origin lock, SSE parsing, inbox tracking, backoff. No Tauri, no network, so `cargo test` covers it without a display.

use serde::Deserialize;
use std::collections::HashSet;
use std::net::{IpAddr, Ipv4Addr};
use std::time::Duration;

/// The dash this build opens when none is given: `CCT_DESKTOP_URL` of the BUILD (build-dist.sh), else a dash on this machine.
pub const DEFAULT_URL: &str = match option_env!("CCT_DESKTOP_URL") {
    Some(u) if !u.is_empty() => u,
    _ => "http://127.0.0.1:8765",
};

/// Private DNS suffixes this build trusts besides `*.ts.net`: `CCT_DESKTOP_TRUSTED_SUFFIXES` of the BUILD (comma list), none by default.
/// Compiled in on purpose: no argument, environment variable or file can widen the host rule of a built app.
pub const TRUSTED_SUFFIXES: &str = match option_env!("CCT_DESKTOP_TRUSTED_SUFFIXES") {
    Some(s) => s,
    None => "",
};

/// The usable entries of a comma list of suffixes, lower case. An entry that is not a plain DNS name (`*`, an empty label, a slash) is dropped: it trusts nothing.
fn suffixes(list: &str) -> impl Iterator<Item = String> + '_ {
    let label = |l: &str| !l.is_empty() && l.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'-');
    list.split(',').map(|s| s.trim().to_ascii_lowercase()).filter(move |s| s.split('.').all(label))
}

/// True if `host` may be the dash: loopback, a Tailscale address (100.64.0.0/10), `*.ts.net`, or a name under one of this build's `TRUSTED_SUFFIXES`.
/// Never 0.0.0.0 / unspecified, never another public name or LAN address.
pub fn host_allowed(host: &str) -> bool {
    host_allowed_in(host, TRUSTED_SUFFIXES)
}

fn host_allowed_in(host: &str, trusted: &str) -> bool {
    let h = host.trim_matches(|c| c == '[' || c == ']').to_ascii_lowercase();
    if let Ok(ip) = h.parse::<IpAddr>() {
        return match ip {
            IpAddr::V4(v4) => !v4.is_unspecified() && (v4.is_loopback() || in_cgnat(v4)),
            IpAddr::V6(v6) => v6.is_loopback(),
        };
    }
    h == "localhost" || h.ends_with(".ts.net") || suffixes(trusted).any(|s| h.ends_with(&format!(".{s}")))
}

fn in_cgnat(ip: Ipv4Addr) -> bool {
    let o = ip.octets();
    o[0] == 100 && (64..=127).contains(&o[1])
}

/// The dash base URL to load, normalised to `scheme://host[:port]`, or why it is refused.
pub fn base_url(raw: &str) -> Result<url::Url, String> {
    let u = url::Url::parse(raw.trim()).map_err(|e| format!("bad url {raw:?}: {e}"))?;
    if u.scheme() != "https" && u.scheme() != "http" {
        return Err(format!("only http(s) dash URLs, got {}", u.scheme()));
    }
    let host = u.host_str().ok_or("url has no host")?;
    if !host_allowed(host) {
        let own: String = suffixes(TRUSTED_SUFFIXES).map(|s| format!(", *.{s}")).collect();
        return Err(format!("refused host {host}: only loopback, 100.64/10, *.ts.net{own}"));
    }
    url::Url::parse(&u.origin().ascii_serialization()).map_err(|e| e.to_string())
}

/// Navigation lock: the window may only ever show the configured origin.
pub fn same_origin(base: &url::Url, target: &url::Url) -> bool {
    base.origin() == target.origin()
}

// ---- SSE ------------------------------------------------------------------------------------------------------------------

#[derive(Debug, PartialEq, Clone, Default)]
pub struct SseEvent {
    pub id: Option<String>,
    pub event: String,
    pub data: String,
}

/// Incremental text/event-stream parser: feed lines, get a finished event at each blank line. Comments (`: hb`) are ignored.
#[derive(Default)]
pub struct SseParser {
    cur: SseEvent,
    has_data: bool,
}

impl SseParser {
    pub fn line(&mut self, line: &str) -> Option<SseEvent> {
        let line = line.trim_end_matches(['\r', '\n']);
        if line.is_empty() {
            let had = std::mem::take(&mut self.has_data);
            let mut ev = std::mem::take(&mut self.cur);
            if !had && ev.event.is_empty() {
                return None;
            }
            if ev.event.is_empty() {
                ev.event = "message".into();
            }
            return Some(ev);
        }
        if line.starts_with(':') {
            return None;
        }
        let (k, v) = match line.split_once(':') {
            Some((k, v)) => (k, v.strip_prefix(' ').unwrap_or(v)),
            None => (line, ""),
        };
        match k {
            "id" => self.cur.id = Some(v.to_string()),
            "event" => self.cur.event = v.to_string(),
            "data" => {
                if self.has_data {
                    self.cur.data.push('\n');
                }
                self.cur.data.push_str(v);
                self.has_data = true;
            }
            _ => {}
        }
        None
    }
}

// ---- inbox ----------------------------------------------------------------------------------------------------------------

#[derive(Debug, Deserialize, Clone, PartialEq)]
pub struct Item {
    pub id: String,
    #[serde(default)]
    pub kind: String,
    #[serde(default)]
    pub name: String,
    #[serde(default)]
    pub text: String,
}

/// ask / review / blocker want the human; a plain FYI never raises a notification.
pub fn needs_human(kind: &str) -> bool {
    matches!(kind, "q" | "review" | "hard")
}

pub fn kind_label(kind: &str) -> &'static str {
    match kind {
        "q" => "asks",
        "review" => "review",
        "hard" => "blocked",
        _ => "fyi",
    }
}

/// (title, body) of the OS notification for one item: agent + kind as title, the first line of the text (max 140 chars) as body.
pub fn notification(item: &Item) -> (String, String) {
    let first = item.text.lines().next().unwrap_or("").trim();
    let body: String = if first.chars().count() > 140 {
        first.chars().take(139).collect::<String>() + "…"
    } else {
        first.to_string()
    };
    (format!("{} {}", item.name, kind_label(&item.kind)), body)
}

/// Which ask / review / blocker items are open right now. A notification is raised when an item BECOMES open: new, or re-opened under the same id (the dash
/// re-opens an id when an agent asks again after an answered / dismissed / cleared item), never for one that stays open across polls or reconnects.
#[derive(Default)]
pub struct Tracker {
    open: HashSet<String>,
    baselined: bool,
}

impl Tracker {
    /// Replace the known set with a full inbox list. The FIRST list is the baseline (what was already open when the app started never notifies); later lists
    /// (a poll, or a stream `reset`) return the items that were not open in the previous one.
    pub fn sync(&mut self, items: &[Item]) -> Vec<Item> {
        let fresh: Vec<Item> = if self.baselined {
            items.iter().filter(|i| needs_human(&i.kind) && !self.open.contains(&i.id)).cloned().collect()
        } else {
            vec![]
        };
        self.baselined = true;
        self.open = items.iter().filter(|i| needs_human(&i.kind)).map(|i| i.id.clone()).collect();
        fresh
    }

    /// One `inbox.upsert`: Some(item) when it just became open (and should raise a notification).
    pub fn upsert(&mut self, item: Item) -> Option<Item> {
        if !needs_human(&item.kind) {
            self.open.remove(&item.id);
            return None;
        }
        let opened = self.open.insert(item.id.clone());
        (opened && self.baselined).then_some(item)
    }

    pub fn remove(&mut self, id: &str) {
        self.open.remove(id);
    }

    pub fn open_count(&self) -> usize {
        self.open.len()
    }
}

/// Links that leave the dash (target=_blank, window.open, a plain cross-origin <a>) go to the OS browser: only http(s), never file: or app schemes.
pub fn external_ok(u: &url::Url) -> bool {
    matches!(u.scheme(), "http" | "https") && u.host_str().is_some()
}

// ---- reconnect ------------------------------------------------------------------------------------------------------------

/// 1 s, 2 s, 4 s ... capped at 60 s; `reset` after a connection that worked.
#[derive(Default)]
pub struct Backoff {
    n: u32,
}

impl Backoff {
    pub fn next(&mut self) -> Duration {
        let d = Duration::from_secs((1u64 << self.n.min(6)).min(60));
        self.n = self.n.saturating_add(1);
        d
    }
    pub fn reset(&mut self) {
        self.n = 0;
    }
}

#[derive(Debug, PartialEq, Clone, Copy)]
pub enum Mode {
    Stream,
    Poll,
}

/// After 3 failed stream attempts in a row while the dash still answers, poll `/api/v1/inbox` instead; a stream attempt is retried every 20th poll.
pub fn mode(stream_failures: u32, polls_since_try: u32) -> Mode {
    if stream_failures >= 3 && polls_since_try < 20 {
        Mode::Poll
    } else {
        Mode::Stream
    }
}

pub const OFFLINE_JS: &str = "if(!document.getElementById('cct-offline')){var d=document.createElement('div');d.id='cct-offline';d.style.cssText='position:fixed;inset:0;z-index:2147483647;background:#0a0e0b;color:#b5ffc6;font:16px ui-monospace,monospace;display:flex;align-items:center;justify-content:center;text-align:center';d.textContent='tailnet unreachable, retrying…';(document.body||document.documentElement).appendChild(d)}";
pub const ONLINE_JS: &str = "location.reload()";

#[cfg(test)]
mod tests {
    use super::*;

    fn item(id: &str, kind: &str) -> Item {
        Item {
            id: id.into(),
            kind: kind.into(),
            name: "agent".into(),
            text: "hello\nworld".into(),
        }
    }

    #[test]
    fn hosts() {
        for ok in [
            "127.0.0.1",
            "localhost",
            "::1",
            "[::1]",
            "100.90.0.5",
            "100.64.0.1",
            "100.127.255.255",
            "box.tail1234.ts.net",
        ] {
            assert!(host_allowed(ok) && host_allowed_in(ok, ""), "{ok}");
        }
        for bad in [
            "0.0.0.0",
            "::",
            "example.com",
            "ts.net.evil.com",
            "192.168.50.14",
            "100.63.0.1",
            "100.128.0.1",
            "8.8.8.8",
            "evilts.net",
            "dash.corp.example",
            "evil.ts.net.com",
        ] {
            assert!(!host_allowed_in(bad, ""), "{bad}");
        }
    }

    #[test]
    fn trusted_suffixes() {
        let own = " Corp.example, lan ";
        for ok in ["dash.corp.example", "a.b.corp.example", "DASH.LAN", "box.tail1234.ts.net", "127.0.0.1"] {
            assert!(host_allowed_in(ok, own), "{ok}");
        }
        for bad in [
            "corp.example",
            "lan",
            "evilcorp.example",
            "evillan",
            "lan.evil.com",
            "dash.corp.example.evil.com",
            "example.com",
            "192.168.50.14",
            "0.0.0.0",
        ] {
            assert!(!host_allowed_in(bad, own), "{bad}");
        }
        // an entry that is not a plain name trusts nothing, and does not spoil the ones beside it
        for broken in ["", ",", " , ", ".", "*", "*.com", ".com", "com.", "a..com", "a/com", "c om"] {
            assert!(!host_allowed_in("example.com", broken) && !host_allowed_in("x.a..com", broken), "{broken:?}");
            assert!(host_allowed_in("dash.lan", &format!("{broken},lan")), "{broken:?}");
        }
    }

    /// What THIS build has compiled in. `cargo test` with no build settings checks the public build, with them the private one.
    #[test]
    fn this_build() {
        assert!(base_url(DEFAULT_URL).is_ok(), "the built-in dash passes the build's own host rule");
        let own: Vec<String> = suffixes(TRUSTED_SUFFIXES).collect();
        let entries = TRUSTED_SUFFIXES.split(',').filter(|_| !TRUSTED_SUFFIXES.is_empty()).count();
        assert_eq!(own.len(), entries, "a bad entry in CCT_DESKTOP_TRUSTED_SUFFIXES: {TRUSTED_SUFFIXES:?}");
        for s in &own {
            assert!(host_allowed(&format!("dash.{s}")));
            assert!(base_url("http://0.0.0.0").unwrap_err().contains(&format!(", *.{s}")));
        }
        if own.is_empty() {
            assert!(base_url("http://0.0.0.0").unwrap_err().ends_with("*.ts.net"));
            assert!(base_url("https://example.com").is_err() && base_url("https://dash.corp.example").is_err());
        }
        if option_env!("CCT_DESKTOP_URL").unwrap_or("").is_empty() {
            assert_eq!(DEFAULT_URL, "http://127.0.0.1:8765");
        }
    }

    #[test]
    fn base_urls() {
        assert_eq!(
            base_url("https://dash.tail1234.ts.net/anything?x=1").unwrap().as_str(),
            "https://dash.tail1234.ts.net/"
        );
        assert_eq!(base_url(" http://127.0.0.1:8765 ").unwrap().as_str(), "http://127.0.0.1:8765/");
        assert!(base_url("http://0.0.0.0:8765").unwrap_err().contains("refused host"));
        assert!(base_url("file:///etc/passwd").unwrap_err().contains("only http"));
        assert!(base_url("not a url").unwrap_err().contains("bad url"));
        assert!(base_url("http://").is_err());
    }

    #[test]
    fn origin_lock() {
        let b = base_url("https://dash.tail1234.ts.net").unwrap();
        assert!(same_origin(&b, &url::Url::parse("https://dash.tail1234.ts.net/#chat=x").unwrap()));
        assert!(!same_origin(&b, &url::Url::parse("https://evil.example/").unwrap()));
        assert!(!same_origin(&b, &url::Url::parse("http://dash.tail1234.ts.net/").unwrap()));
        assert!(!same_origin(&b, &url::Url::parse("https://dash.tail1234.ts.net:8443/").unwrap()));
    }

    #[test]
    fn sse() {
        let mut p = SseParser::default();
        let text = "id: c2\nevent: hello\ndata: {\"a\":1}\n\n: hb\n\nevent: x\ndata: l1\ndata: l2\n\nid: c9\ndata:nospace\nbogus\n\n\n";
        let evs: Vec<SseEvent> = text.split_inclusive('\n').filter_map(|l| p.line(l)).collect();
        assert_eq!(evs.len(), 3);
        assert_eq!(
            evs[0],
            SseEvent {
                id: Some("c2".into()),
                event: "hello".into(),
                data: "{\"a\":1}".into()
            }
        );
        assert_eq!(evs[1].data, "l1\nl2");
        assert_eq!(
            (evs[2].event.as_str(), evs[2].data.as_str(), evs[2].id.as_deref()),
            ("message", "nospace", Some("c9"))
        );
        assert_eq!(p.line("\r\n"), None);
        let mut q = SseParser::default();
        assert_eq!(q.line("event: ping\r\n"), None);
        assert_eq!(q.line("\r\n").unwrap().event, "ping");
    }

    #[test]
    fn tracker_baseline_and_new() {
        let mut t = Tracker::default();
        assert!(t.sync(&[item("a", "q"), item("b", "fyi")]).is_empty(), "the first list is the baseline");
        assert_eq!(t.open_count(), 1);
        let fresh = t.sync(&[item("a", "q"), item("c", "review"), item("d", "fyi")]);
        assert_eq!(fresh.iter().map(|i| i.id.as_str()).collect::<Vec<_>>(), ["c"]);
        assert_eq!(t.open_count(), 2);
        assert!(t.upsert(item("c", "review")).is_none(), "still open: no second notification");
        assert_eq!(t.upsert(item("e", "hard")).unwrap().id, "e");
        assert!(t.upsert(item("f", "fyi")).is_none());
        assert_eq!(t.open_count(), 3);
        t.remove("e");
        assert_eq!(t.open_count(), 2);
        assert!(t.upsert(item("a", "fyi")).is_none(), "a demoted item is no longer open");
        assert_eq!(t.open_count(), 1);
    }

    #[test]
    fn reopened_item_notifies_again_stream() {
        let mut t = Tracker::default();
        t.sync(&[]);
        assert!(t.upsert(item("q-abc", "q")).is_some());
        t.remove("q-abc"); // answered -> inbox.remove
        assert!(t.upsert(item("q-abc", "q")).is_some(), "asked again under the same id");
        assert!(t.upsert(item("q-abc", "q")).is_none(), "an update of an open item is silent");
    }

    #[test]
    fn reopened_item_notifies_again_poll() {
        let mut t = Tracker::default();
        t.sync(&[]);
        assert_eq!(t.sync(&[item("h-1", "hard")]).len(), 1);
        assert!(t.sync(&[item("h-1", "hard")]).is_empty(), "still open");
        t.sync(&[]); // unblocked
        assert_eq!(t.sync(&[item("h-1", "hard")]).len(), 1);
    }

    #[test]
    fn external_links() {
        let u = |s: &str| url::Url::parse(s).unwrap();
        assert!(external_ok(&u("https://github.com/x/y/pull/1")) && external_ok(&u("http://dash.tail1234.ts.net/view/a")));
        assert!(!external_ok(&u("file:///etc/passwd")) && !external_ok(&u("javascript:alert(1)")) && !external_ok(&u("mailto:a@b.c")));
    }

    #[test]
    fn upsert_before_baseline_is_silent() {
        let mut t = Tracker::default();
        assert!(t.upsert(item("a", "q")).is_none());
        assert_eq!(t.open_count(), 1);
    }

    #[test]
    fn notification_text() {
        let (t, b) = notification(&item("a", "hard"));
        assert_eq!((t.as_str(), b.as_str()), ("agent blocked", "hello"));
        let long = Item {
            text: "x".repeat(300),
            ..item("a", "q")
        };
        let (t, b) = notification(&long);
        assert_eq!(t, "agent asks");
        assert_eq!(b.chars().count(), 140);
        assert_eq!(
            notification(&Item {
                text: String::new(),
                ..item("a", "review")
            })
            .1,
            ""
        );
        assert_eq!(kind_label("other"), "fyi");
    }

    #[test]
    fn backoff_and_mode() {
        let mut b = Backoff::default();
        let s: Vec<u64> = (0..9).map(|_| b.next().as_secs()).collect();
        assert_eq!(s, [1, 2, 4, 8, 16, 32, 60, 60, 60]);
        b.reset();
        assert_eq!(b.next().as_secs(), 1);
        assert_eq!(mode(0, 0), Mode::Stream);
        assert_eq!(mode(2, 0), Mode::Stream);
        assert_eq!(mode(3, 0), Mode::Poll);
        assert_eq!(mode(5, 19), Mode::Poll);
        assert_eq!(mode(5, 20), Mode::Stream);
    }
}
