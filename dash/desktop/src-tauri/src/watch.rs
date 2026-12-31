//! The watcher thread: keeps the dash reachable (auto-reconnect with backoff), follows `/api/v1/stream` (poll fallback), raises OS notifications for new Inbox
//! items and keeps the tray count. Everything the user sees of it goes through `Ui`; the decisions live in `logic` (unit tested).

use crate::logic::{self, Item, Mode, SseEvent, Tracker};
use crate::net;
use std::thread::sleep;
use std::time::Duration;
use tauri::menu::MenuItem;
use tauri::tray::TrayIcon;
use tauri::{AppHandle, Manager, Wry};
use tauri_plugin_notification::NotificationExt;

pub struct Ui {
    pub app: AppHandle,
    pub status: MenuItem<Wry>,
    pub tray: Option<TrayIcon<Wry>>,
}

impl Ui {
    fn say(&self, text: &str) {
        let _ = self.status.set_text(text);
        if let Some(t) = &self.tray {
            let _ = t.set_tooltip(Some(format!("cct dash: {text}")));
        }
    }
    fn count(&self, n: usize) {
        self.say(&format!("Inbox: {n} open"));
        #[cfg(target_os = "macos")]
        if let Some(t) = &self.tray {
            let _ = t.set_title(if n > 0 { Some(n.to_string()) } else { None });
        }
    }
    fn notify(&self, item: &Item) {
        let (title, body) = logic::notification(item);
        let _ = self.app.notification().builder().title(title).body(body).show();
    }
    fn eval(&self, js: &str) {
        if let Some(w) = self.app.get_webview_window("main") {
            let _ = w.eval(js);
        }
    }
}

pub fn spawn(ui: Ui, base: url::Url, token: Option<String>) {
    std::thread::spawn(move || watch(ui, base, token));
}

fn watch(ui: Ui, base: url::Url, token: Option<String>) {
    let (mut tracker, mut backoff) = (Tracker::default(), logic::Backoff::default());
    let (mut online, mut fails, mut polls) = (true, 0u32, 0u32);
    let mut last_id: Option<String> = None;
    loop {
        if !net::reachable(&base) {
            if online {
                online = false;
                ui.eval(logic::OFFLINE_JS);
            }
            ui.say("tailnet unreachable, retrying");
            sleep(backoff.next());
            continue;
        }
        if !online {
            online = true;
            backoff.reset();
            ui.eval(logic::ONLINE_JS); // back: reload the live dash
        }
        let Some(tok) = token.as_deref() else {
            ui.say("not paired (run: cct-dash-desktop --pair CODE)");
            sleep(Duration::from_secs(15));
            continue;
        };
        match net::fetch_inbox(&base, tok) {
            Ok(items) => {
                for it in tracker.sync(&items) {
                    ui.notify(&it);
                }
                ui.count(tracker.open_count());
            }
            Err(e) => {
                ui.say(if e.contains("401") {
                    "pairing rejected: pair again"
                } else {
                    "inbox unavailable, retrying"
                });
                sleep(if e.contains("401") { Duration::from_secs(60) } else { backoff.next() });
                continue;
            }
        }
        if logic::mode(fails, polls) == Mode::Poll {
            polls += 1;
            sleep(Duration::from_secs(15));
            continue;
        }
        polls = 0;
        let mut connected = false;
        let _ = net::stream(&base, tok, &mut last_id, |ev| {
            connected = true;
            handle(&ui, &mut tracker, ev)
        });
        if connected {
            fails = 0;
            backoff.reset();
            sleep(Duration::from_secs(1));
        } else {
            fails += 1;
            sleep(backoff.next());
        }
    }
}

/// One stream event. false = drop the stream and resync from the full list (`reset`: the dash could not replay what we missed).
fn handle(ui: &Ui, tracker: &mut Tracker, ev: SseEvent) -> bool {
    match ev.event.as_str() {
        "inbox.upsert" => {
            if let Ok(item) = serde_json::from_str::<Item>(&ev.data) {
                if let Some(fresh) = tracker.upsert(item) {
                    ui.notify(&fresh);
                }
                ui.count(tracker.open_count());
            }
        }
        "inbox.remove" => {
            if let Some(id) = serde_json::from_str::<serde_json::Value>(&ev.data)
                .ok()
                .and_then(|v| v["id"].as_str().map(str::to_string))
            {
                tracker.remove(&id);
                ui.count(tracker.open_count());
            }
        }
        "reset" => return false,
        _ => {}
    }
    true
}
