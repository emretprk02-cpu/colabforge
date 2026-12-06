use serde::Serialize;
use std::io::{Read, Write};
use std::net::{IpAddr, Ipv4Addr, SocketAddr, TcpStream};
use std::time::Duration;
use tauri::Manager;

const DEFAULT_BACKEND_PORT: u16 = 8000;
const HEALTH_TIMEOUT_SECS: u64 = 3;

/// Public Centralized Auth Proxy URL (Zero Client Secrets: no OAuth secrets exist in this binary).
/// Can be customized at compile time via `AUTH_PROXY_URL` environment variable.
const DEFAULT_AUTH_PROXY_URL: &str = "https://auth.colab-agent.workers.dev";
const DEEP_LINK_CALLBACK_URI: &str = "colabagent://auth/callback";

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
    pub deep_link_callback_uri: String,
}

fn resolved_auth_proxy_url() -> String {
    let raw = option_env!("AUTH_PROXY_URL").unwrap_or(DEFAULT_AUTH_PROXY_URL);
    let trimmed = raw.trim().trim_end_matches('/');
    if trimmed.starts_with("https://") {
        trimmed.to_string()
    } else {
        DEFAULT_AUTH_PROXY_URL.to_string()
    }
}

/// Performs a strict localhost-only HTTP/1.1 GET /health probe against the FastAPI backend.
/// Restricting the target address to 127.0.0.1 prevents SSRF from the webview layer.
#[tauri::command]
fn check_backend_health(port: Option<u16>) -> BackendHealthStatus {
    let target_port = port.unwrap_or(DEFAULT_BACKEND_PORT);
    let url = format!("http://127.0.0.1:{}/health", target_port);

    if target_port < 1024 {
        return BackendHealthStatus {
            healthy: false,
            status_code: None,
            service: None,
            version: None,
            url,
            error: Some("Refusing privileged port (<1024) for backend health check.".to_string()),
        };
    }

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
        "GET /health HTTP/1.1\r\nHost: 127.0.0.1:{}\r\nUser-Agent: ColabAgentIDE-Desktop/2.0\r\nAccept: application/json\r\nConnection: close\r\n\r\n",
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

    let response_text = String::from_utf8_lossy(&raw_response);
    let status_code = response_text
        .lines()
        .next()
        .and_then(|status_line| status_line.split_whitespace().nth(1))
        .and_then(|code_str| code_str.parse::<u16>().ok());

    let body_str = response_text
        .split_once("\r\n\r\n")
        .map(|(_, body)| body.trim())
        .unwrap_or("");

    let parsed_json: Option<serde_json::Value> = serde_json::from_str(body_str).ok();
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

#[tauri::command]
fn get_desktop_metadata() -> DesktopMetadata {
    DesktopMetadata {
        product_name: "Colab Agent IDE".to_string(),
        version: env!("CARGO_PKG_VERSION").to_string(),
        platform: std::env::consts::OS.to_string(),
        backend_health_url: format!("http://127.0.0.1:{}/health", DEFAULT_BACKEND_PORT),
        auth_proxy_url: resolved_auth_proxy_url(),
        deep_link_callback_uri: DEEP_LINK_CALLBACK_URI.to_string(),
    }
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    tauri::Builder::default()
        .setup(|app| {
            if let Some(main_window) = app.get_webview_window("main") {
                let _ = main_window.set_title("Colab Agent IDE v2.0");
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
        .expect("error while running Colab Agent IDE desktop application");
}
