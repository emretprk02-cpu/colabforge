use serde::Serialize;
use std::io::{Read, Write};
use std::net::{IpAddr, Ipv4Addr, SocketAddr, TcpStream};
use std::time::Duration;
use tauri::Manager;

const DEFAULT_BACKEND_PORT: u16 = 8000;
const HEALTH_TIMEOUT_SECS: u64 = 3;

/// Public Centralized Auth Proxy URL (Zero Client Secrets: no OAuth secrets exist in this binary).
/// Can be customized at compile time via the `AUTH_PROXY_URL` environment variable
/// (any valid `https://` origin without userinfo `@`, or loopback `http://` for local dev).
/// `tauri.conf.json` keeps `frontendDist` at `http://localhost:3000` (Next.js `output: "standalone"`;
/// switching to bundled static assets would require `output: "export"` and `frontendDist: "../web/out"`),
/// and `app.security.csp` permits `https:` in `connect-src`/`form-action` so custom `AUTH_PROXY_URL`
/// deployments work while keeping `'unsafe-eval'` isolated to `devCsp`.
/// OAuth authentication completes via the web-proxy HTTP callback on localhost.
const DEFAULT_AUTH_PROXY_URL: &str = "https://auth-proxy-steel.vercel.app";
const AUTH_CALLBACK_MODE: &str = "web_proxy_callback";

#[derive(Debug, Serialize)]
pub struct BackendHealthStatus {
    pub healthy: bool,
    pub status_code: Option<u16>,
    pub service: Option<String>,
    pub version: Option<String>,
    pub url: String,
    pub error: Option<String>,
}

#[derive(Debug, Serialize)]
pub struct DesktopMetadata {
    pub product_name: String,
    pub version: String,
    pub platform: String,
    pub backend_health_url: String,
    pub auth_proxy_url: String,
    pub auth_callback_mode: String,
}

fn is_loopback_authority(authority: &str) -> bool {
    let lower = authority.to_ascii_lowercase();
    lower == "localhost"
        || lower.starts_with("localhost:")
        || lower == "127.0.0.1"
        || lower.starts_with("127.0.0.1:")
        || lower == "[::1]"
        || lower.starts_with("[::1]:")
}

fn is_valid_auth_proxy_url(candidate: &str) -> bool {
    if candidate.is_empty() || candidate.chars().any(char::is_whitespace) {
        return false;
    }
    let (is_http, rest) = if let Some(after) = candidate.strip_prefix("https://") {
        (false, after)
    } else if let Some(after) = candidate.strip_prefix("http://") {
        (true, after)
    } else {
        return false;
    };

    let authority = rest.split(['/', '?', '#']).next().unwrap_or("");
    if authority.is_empty() || authority.contains('@') {
        return false;
    }
    !is_http || is_loopback_authority(authority)
}

fn resolved_auth_proxy_url() -> String {
    let raw = option_env!("AUTH_PROXY_URL").unwrap_or(DEFAULT_AUTH_PROXY_URL);
    let trimmed = raw.trim().trim_end_matches('/');
    if is_valid_auth_proxy_url(trimmed) {
        trimmed.to_string()
    } else {
        DEFAULT_AUTH_PROXY_URL.to_string()
    }
}

fn find_header_end(raw: &[u8]) -> Option<usize> {
    raw.windows(4).position(|w| w == b"\r\n\r\n")
}

fn is_chunked_transfer_encoding(headers_text: &str) -> bool {
    headers_text.lines().any(|line| {
        if let Some((name, value)) = line.split_once(':') {
            name.trim().eq_ignore_ascii_case("transfer-encoding")
                && value
                    .split(',')
                    .any(|token| token.trim().eq_ignore_ascii_case("chunked"))
        } else {
            false
        }
    })
}

fn decode_chunked_body(raw: &[u8]) -> Result<Vec<u8>, String> {
    let mut out = Vec::new();
    let mut rest = raw;

    loop {
        let crlf_pos = rest
            .windows(2)
            .position(|w| w == b"\r\n")
            .ok_or_else(|| "Malformed chunked response: missing chunk size CRLF".to_string())?;
        let size_line = std::str::from_utf8(&rest[..crlf_pos])
            .map_err(|_| "Malformed chunked response: non-UTF8 chunk size".to_string())?;
        let size_hex = size_line.split(';').next().unwrap_or("").trim();
        let chunk_len = usize::from_str_radix(size_hex, 16)
            .map_err(|_| "Malformed chunked response: invalid chunk length".to_string())?;

        rest = &rest[crlf_pos + 2..];
        if chunk_len == 0 {
            break;
        }
        let chunk_with_crlf = chunk_len
            .checked_add(2)
            .ok_or_else(|| "Malformed chunked response: chunk length overflow".to_string())?;
        if rest.len() < chunk_with_crlf {
            return Err("Malformed chunked response: truncated chunk payload".to_string());
        }
        out.extend_from_slice(&rest[..chunk_len]);
        if &rest[chunk_len..chunk_with_crlf] != b"\r\n" {
            return Err("Malformed chunked response: missing chunk terminator".to_string());
        }
        rest = &rest[chunk_with_crlf..];
    }

    Ok(out)
}

fn probe_backend_health(target_port: u16) -> BackendHealthStatus {
    let url = format!("http://127.0.0.1:{}/health", target_port);
    let addr = SocketAddr::new(IpAddr::V4(Ipv4Addr::LOCALHOST), target_port);
    let timeout = Duration::from_secs(HEALTH_TIMEOUT_SECS);

    let mut stream = match TcpStream::connect_timeout(&addr, timeout) {
        Ok(s) => s,
        Err(err) => {
            return BackendHealthStatus {
                healthy: false,
                status_code: None,
                service: None,
                version: None,
                url,
                error: Some(format!("Backend unreachable: {}", err)),
            };
        }
    };

    let _ = stream.set_read_timeout(Some(timeout));
    let _ = stream.set_write_timeout(Some(timeout));

    let request = format!(
        "GET /health HTTP/1.1\r\nHost: 127.0.0.1:{}\r\nUser-Agent: ColabForge-Desktop/2.0\r\nAccept: application/json\r\nConnection: close\r\n\r\n",
        target_port
    );

    if let Err(err) = stream.write_all(request.as_bytes()) {
        return BackendHealthStatus {
            healthy: false,
            status_code: None,
            service: None,
            version: None,
            url,
            error: Some(format!("Failed sending health request: {}", err)),
        };
    }

    let mut raw_response = Vec::with_capacity(2048);
    let mut limited_reader = stream.take(16 * 1024);
    if let Err(err) = limited_reader.read_to_end(&mut raw_response) {
        return BackendHealthStatus {
            healthy: false,
            status_code: None,
            service: None,
            version: None,
            url,
            error: Some(format!("Failed reading health response: {}", err)),
        };
    }

    let header_end = match find_header_end(&raw_response) {
        Some(idx) => idx,
        None => {
            return BackendHealthStatus {
                healthy: false,
                status_code: None,
                service: None,
                version: None,
                url,
                error: Some("Malformed HTTP health response: missing header terminator".to_string()),
            };
        }
    };

    let headers_text = String::from_utf8_lossy(&raw_response[..header_end]);
    let status_code = headers_text
        .lines()
        .next()
        .and_then(|status_line| status_line.split_whitespace().nth(1))
        .and_then(|code_str| code_str.parse::<u16>().ok());

    let raw_body = &raw_response[header_end + 4..];
    let body_bytes = if is_chunked_transfer_encoding(&headers_text) {
        match decode_chunked_body(raw_body) {
            Ok(decoded) => decoded,
            Err(err) => {
                return BackendHealthStatus {
                    healthy: false,
                    status_code,
                    service: None,
                    version: None,
                    url,
                    error: Some(err),
                };
            }
        }
    } else {
        raw_body.to_vec()
    };

    let parsed_json: Option<serde_json::Value> = serde_json::from_slice(&body_bytes).ok();
    let service = parsed_json
        .as_ref()
        .and_then(|v| v.get("service"))
        .and_then(|v| v.as_str())
        .map(String::from);
    let version = parsed_json
        .as_ref()
        .and_then(|v| v.get("version"))
        .and_then(|v| v.as_str())
        .map(String::from);
    let status_ok = parsed_json
        .as_ref()
        .and_then(|v| v.get("status"))
        .and_then(|v| v.as_str())
        .map(|s| s.eq_ignore_ascii_case("ok"))
        .unwrap_or(false);

    let healthy = status_code == Some(200) && status_ok;

    BackendHealthStatus {
        healthy,
        status_code,
        service,
        version,
        url,
        error: if healthy {
            None
        } else {
            Some(format!(
                "Unexpected backend health response (status={:?})",
                status_code
            ))
        },
    }
}

/// Performs a strict localhost-only HTTP/1.1 GET /health probe against the configured FastAPI backend port.
/// Only `DEFAULT_BACKEND_PORT` (8000) is permitted to prevent localhost port-scanning from the webview layer.
#[tauri::command]
async fn check_backend_health(port: Option<u16>) -> BackendHealthStatus {
    let target_port = port.unwrap_or(DEFAULT_BACKEND_PORT);
    let url = format!("http://127.0.0.1:{}/health", target_port);

    if target_port != DEFAULT_BACKEND_PORT {
        return BackendHealthStatus {
            healthy: false,
            status_code: None,
            service: None,
            version: None,
            url,
            error: Some(format!(
                "Refusing non-default port {}; only configured backend port {} is permitted.",
                target_port, DEFAULT_BACKEND_PORT
            )),
        };
    }

    match tauri::async_runtime::spawn_blocking(move || probe_backend_health(target_port)).await {
        Ok(status) => status,
        Err(err) => BackendHealthStatus {
            healthy: false,
            status_code: None,
            service: None,
            version: None,
            url,
            error: Some(format!("Health check task failed: {}", err)),
        },
    }
}

#[tauri::command]
fn get_desktop_metadata() -> DesktopMetadata {
    DesktopMetadata {
        product_name: "ColabForge".to_string(),
        version: env!("CARGO_PKG_VERSION").to_string(),
        platform: std::env::consts::OS.to_string(),
        backend_health_url: format!("http://127.0.0.1:{}/health", DEFAULT_BACKEND_PORT),
        auth_proxy_url: resolved_auth_proxy_url(),
        auth_callback_mode: AUTH_CALLBACK_MODE.to_string(),
    }
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    tauri::Builder::default()
        .setup(|app| {
            if let Some(main_window) = app.get_webview_window("main") {
                let _ = main_window.set_title("ColabForge");
                let _ = main_window.show();
                let _ = main_window.set_focus();
            }
            Ok(())
        })
        .invoke_handler(tauri::generate_handler![
            check_backend_health,
            get_desktop_metadata
        ])
        .run(tauri::generate_context!())
        .expect("error while running ColabForge desktop application");
}
