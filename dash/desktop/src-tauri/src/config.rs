//! Command line and the tiny on-disk config (device token + dash URL). The token is the ONLY secret the shell keeps: 0600 file in the user's config dir.

use std::path::{Path, PathBuf};

#[derive(Debug, PartialEq)]
pub enum Cmd {
    Run { url: Option<String> },
    Pair { code: String, url: Option<String> },
    Help,
    Bad(String),
}

pub fn parse_args(args: &[String]) -> Cmd {
    let (mut url, mut pair) = (None, None);
    let mut it = args.iter();
    while let Some(a) = it.next() {
        match a.as_str() {
            "-h" | "--help" => return Cmd::Help,
            "--url" => match it.next() {
                Some(v) => url = Some(v.clone()),
                None => return Cmd::Bad("--url needs a value".into()),
            },
            "--pair" => match it.next() {
                Some(v) => pair = Some(v.clone()),
                None => return Cmd::Bad("--pair needs the code from the dash Devices page".into()),
            },
            other => return Cmd::Bad(format!("unknown argument {other}")),
        }
    }
    match pair {
        Some(code) => Cmd::Pair { code, url },
        None => Cmd::Run { url },
    }
}

pub fn help() -> String {
    format!(
        "cct-dash-desktop [--url URL] [--pair CODE]\n  (no args)    open the dash window (default {}; tailnet / loopback hosts only)\n  --url URL    use this dash origin (remembered after --pair)\n  --pair CODE  one-time code from the dash Devices page: lets the app raise OS notifications for Inbox items, then exits\n",
        crate::logic::DEFAULT_URL
    )
}

pub fn dir() -> PathBuf {
    let home = std::env::var_os("HOME")
        .or_else(|| std::env::var_os("USERPROFILE"))
        .map(PathBuf::from)
        .unwrap_or_default();
    if cfg!(target_os = "macos") {
        home.join("Library/Application Support/cct-dash-desktop")
    } else if cfg!(windows) {
        std::env::var_os("APPDATA").map(PathBuf::from).unwrap_or(home).join("cct-dash-desktop")
    } else {
        std::env::var_os("XDG_CONFIG_HOME")
            .map(PathBuf::from)
            .filter(|p| p.is_absolute())
            .unwrap_or_else(|| home.join(".config"))
            .join("cct-dash-desktop")
    }
}

pub fn read(dir: &Path, name: &str) -> Option<String> {
    std::fs::read_to_string(dir.join(name)).ok().map(|s| s.trim().to_string()).filter(|s| !s.is_empty())
}

pub fn write_pairing(dir: &Path, url: &str, token: &str) -> std::io::Result<()> {
    std::fs::create_dir_all(dir)?;
    write_private(&dir.join("token"), token)?;
    std::fs::write(dir.join("url"), url)
}

fn write_private(path: &Path, text: &str) -> std::io::Result<()> {
    #[cfg(unix)]
    {
        use std::io::Write;
        use std::os::unix::fs::OpenOptionsExt;
        let _ = std::fs::remove_file(path);
        let mut f = std::fs::OpenOptions::new().write(true).create_new(true).mode(0o600).open(path)?;
        f.write_all(text.as_bytes())
    }
    #[cfg(not(unix))]
    {
        std::fs::write(path, text)
    }
}

pub fn device_name() -> String {
    std::env::var("HOSTNAME")
        .ok()
        .or_else(|| std::fs::read_to_string("/etc/hostname").ok())
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| "desktop".into())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn v(a: &[&str]) -> Vec<String> {
        a.iter().map(|s| s.to_string()).collect()
    }

    #[test]
    fn args() {
        assert_eq!(parse_args(&v(&[])), Cmd::Run { url: None });
        assert_eq!(
            parse_args(&v(&["--url", "http://127.0.0.1:8765"])),
            Cmd::Run {
                url: Some("http://127.0.0.1:8765".into())
            }
        );
        assert_eq!(
            parse_args(&v(&["--pair", "ABCD2345", "--url", "https://dash.tail1234.ts.net"])),
            Cmd::Pair {
                code: "ABCD2345".into(),
                url: Some("https://dash.tail1234.ts.net".into())
            }
        );
        assert_eq!(parse_args(&v(&["-h"])), Cmd::Help);
        assert!(help().contains(&format!("(default {};", crate::logic::DEFAULT_URL)));
        assert!(matches!(parse_args(&v(&["--url"])), Cmd::Bad(_)));
        assert!(matches!(parse_args(&v(&["--pair"])), Cmd::Bad(_)));
        assert!(matches!(parse_args(&v(&["--wat"])), Cmd::Bad(_)));
    }

    #[test]
    fn pairing_files_are_private() {
        let d = std::env::temp_dir().join(format!("cct-dd-test-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&d);
        assert_eq!(read(&d, "token"), None);
        write_pairing(&d, "https://dash.tail1234.ts.net/", "tok1").unwrap();
        write_pairing(&d, "https://dash.tail1234.ts.net/", "tok2").unwrap();
        assert_eq!(read(&d, "token").as_deref(), Some("tok2"));
        assert_eq!(read(&d, "url").as_deref(), Some("https://dash.tail1234.ts.net/"));
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            assert_eq!(std::fs::metadata(d.join("token")).unwrap().permissions().mode() & 0o777, 0o600);
        }
        std::fs::write(d.join("empty"), "  \n").unwrap();
        assert_eq!(read(&d, "empty"), None);
        let _ = std::fs::remove_dir_all(&d);
        assert!(dir().ends_with("cct-dash-desktop"));
        assert!(!device_name().is_empty());
    }
}
