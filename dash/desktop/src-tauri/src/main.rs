//! cct dash desktop shell. The window loads the LIVE dash origin (no bundled UI, no frontendDist: rule #1, one UI); this crate adds only the native bits:
//! tray / menu bar, OS notifications for Inbox items, auto-reconnect, window state. The page gets no Tauri API (no capability is granted to the remote origin).
#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod config;
mod logic;
mod net;
mod watch;

use config::Cmd;
use tauri::menu::{Menu, MenuItem};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::webview::NewWindowResponse;
use tauri::{AppHandle, Manager, WebviewUrl, WebviewWindowBuilder, WindowEvent};
use tauri_plugin_opener::OpenerExt;

struct HasTray(bool);

/// Hand a link to the OS browser (it has the tailnet too).
fn open_external(app: &AppHandle, u: &url::Url) {
    if logic::external_ok(u) {
        let _ = app.opener().open_url(u.as_str(), None::<&str>);
    }
}

fn focus(app: &AppHandle) {
    if let Some(w) = app.get_webview_window("main") {
        let _ = w.show();
        let _ = w.unminimize();
        let _ = w.set_focus();
    }
}

fn resolve_base(cli: Option<String>, dir: &std::path::Path) -> Result<url::Url, String> {
    let raw = cli.or_else(|| config::read(dir, "url")).unwrap_or_else(|| logic::DEFAULT_URL.to_string());
    logic::base_url(&raw)
}

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let dir = config::dir();
    match config::parse_args(&args) {
        Cmd::Help => print!("{}", config::help()),
        Cmd::Bad(m) => {
            eprintln!("{m}\n{}", config::help());
            std::process::exit(2);
        }
        Cmd::Pair { code, url } => {
            let base = resolve_base(url, &dir).unwrap_or_else(|e| {
                eprintln!("{e}");
                std::process::exit(2)
            });
            match net::pair(&base, &code, &config::device_name()).and_then(|t| config::write_pairing(&dir, base.as_str(), &t).map_err(|e| e.to_string())) {
                Ok(()) => println!("paired with {base}; token kept in {} (0600). Start the app to get notifications.", dir.display()),
                Err(e) => {
                    eprintln!("pairing failed: {e}");
                    std::process::exit(1);
                }
            }
        }
        Cmd::Run { url } => match resolve_base(url, &dir) {
            Ok(base) => run(base, config::read(&dir, "token")),
            Err(e) => {
                eprintln!("{e}");
                std::process::exit(2);
            }
        },
    }
}

fn run(base: url::Url, token: Option<String>) {
    tauri::Builder::default()
        .plugin(tauri_plugin_single_instance::init(|app, _args, _cwd| focus(app)))
        .plugin(tauri_plugin_window_state::Builder::default().build())
        .plugin(tauri_plugin_notification::init())
        .plugin(tauri_plugin_opener::init())
        .setup(move |app| {
            let lock = base.clone();
            let (nav_app, win_app) = (app.handle().clone(), app.handle().clone());
            WebviewWindowBuilder::new(app, "main", WebviewUrl::External(base.clone()))
                .title("cct dash")
                .inner_size(1280.0, 860.0)
                .on_navigation(move |u| {
                    // the window can only ever show the configured dash origin; a plain cross-origin link opens in the OS browser instead of being swallowed
                    let same = logic::same_origin(&lock, u);
                    if !same {
                        open_external(&nav_app, u);
                    }
                    same
                })
                // target=_blank / window.open (GitHub refs, "open in a new tab", raw reports): never a second webview, always the OS browser
                .on_new_window(move |u, _features| {
                    open_external(&win_app, &u);
                    NewWindowResponse::Deny
                })
                .build()?;
            let open = MenuItem::with_id(app, "open", "Open cct dash", true, None::<&str>)?;
            let status = MenuItem::with_id(app, "status", "connecting…", false, None::<&str>)?;
            let quit = MenuItem::with_id(app, "quit", "Quit", true, None::<&str>)?;
            let menu = Menu::with_items(app, &[&open, &status, &quit])?;
            let mut tray = TrayIconBuilder::with_id("main").tooltip("cct dash").menu(&menu).show_menu_on_left_click(false);
            if let Some(icon) = app.default_window_icon() {
                tray = tray.icon(icon.clone());
            }
            let tray = match tray
                .on_menu_event(|app, ev| match ev.id.as_ref() {
                    "open" => focus(app),
                    "quit" => app.exit(0),
                    _ => {}
                })
                .on_tray_icon_event(|tray, ev| {
                    if let TrayIconEvent::Click {
                        button: MouseButton::Left,
                        button_state: MouseButtonState::Up,
                        ..
                    } = ev
                    {
                        focus(tray.app_handle());
                    }
                })
                .build(app)
            {
                Ok(t) => Some(t),
                Err(e) => {
                    eprintln!("no tray icon ({e}): closing the window will quit the app");
                    None
                }
            };
            app.manage(HasTray(tray.is_some()));
            watch::spawn(
                watch::Ui {
                    app: app.handle().clone(),
                    status,
                    tray,
                },
                base.clone(),
                token,
            );
            Ok(())
        })
        .on_window_event(|w, ev| {
            // close-to-tray: the watcher keeps running, so notifications still arrive with the window closed
            // (without a tray host, e.g. a desktop with no StatusNotifier support, a hidden window could never be brought back: then close really quits)
            if let WindowEvent::CloseRequested { api, .. } = ev {
                if w.app_handle().state::<HasTray>().0 {
                    api.prevent_close();
                    let _ = w.hide();
                }
            }
        })
        .run(tauri::generate_context!())
        .expect("error while running the cct dash desktop shell");
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn base_resolution_order_cli_then_saved_then_default() {
        let d = std::env::temp_dir().join(format!("cct-dd-main-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&d);
        assert_eq!(resolve_base(None, &d), logic::base_url(logic::DEFAULT_URL));
        std::fs::create_dir_all(&d).unwrap();
        std::fs::write(d.join("url"), "http://127.0.0.1:8765/").unwrap();
        assert_eq!(resolve_base(None, &d).unwrap().as_str(), "http://127.0.0.1:8765/");
        assert_eq!(resolve_base(Some("https://x.ts.net".into()), &d).unwrap().host_str(), Some("x.ts.net"));
        assert!(resolve_base(Some("http://0.0.0.0:1".into()), &d).is_err());
        std::fs::write(d.join("url"), "http://0.0.0.0:8765/").unwrap();
        assert!(resolve_base(None, &d).is_err(), "a saved url is held to the same host rule");
        let _ = std::fs::remove_dir_all(&d);
    }
}
