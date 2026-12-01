// Weaver Desktop: a control panel for the server that launchd runs.
//
// The server is three launchd agents (api, worker, scheduler, ADR-054). The
// app registers, stops and restarts them through the server CLI, shows their
// state, the database and the logs, and opens the loopback UI in a second
// window. Closing the windows or quitting the app leaves the server running;
// only "서버 중지" stops it. See `control.rs`.
#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod control;

use std::path::PathBuf;
use std::time::Duration;

use tauri::{Manager, RunEvent, Url, WebviewUrl, WebviewWindowBuilder};

use control::{DesktopSettings, Host, Panel, ServerMode, Snapshot, SystemHost};

/// What the app resolved at startup: how to call the server, and where.
struct AppState {
    mode: Result<ServerMode, String>,
    config: PathBuf,
    home: PathBuf,
    compose: Option<PathBuf>,
}

fn env_var(key: &str) -> Option<String> {
    std::env::var(key).ok()
}

fn resolve(frozen_exe: PathBuf) -> AppState {
    let home = env_var("HOME")
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from("/"));
    let config = control::config_path(&env_var, &home);
    let desktop_json = config.with_file_name("desktop.json");
    let settings = DesktopSettings::parse(
        std::fs::read_to_string(&desktop_json).ok().as_deref(),
        &env_var,
    );
    let mode = settings
        .clone()
        .and_then(|s| s.mode(&SystemHost, &home, &frozen_exe));
    let compose = settings
        .ok()
        .and_then(|s| s.compose_file)
        .or_else(|| mode.as_ref().ok().and_then(ServerMode::default_compose));
    AppState {
        mode,
        config,
        home,
        compose,
    }
}

fn with_panel<T>(
    state: &AppState,
    f: impl FnOnce(&Panel) -> Result<T, String>,
) -> Result<T, String> {
    let host = SystemHost;
    let panel = Panel {
        host: &host as &dyn Host,
        // A mode error still lets the panel read launchd and stop the agents.
        mode: state.mode.clone(),
        config: state.config.clone(),
        home: state.home.clone(),
        // SAFETY: getuid has no preconditions and cannot fail.
        uid: unsafe { libc::getuid() },
        compose: state.compose.clone(),
    };
    f(&panel)
}

/// Commands wait on child processes, so they run off the main thread.
async fn blocking<T: Send + 'static>(
    app: tauri::AppHandle,
    f: impl FnOnce(&AppState) -> Result<T, String> + Send + 'static,
) -> Result<T, String> {
    tauri::async_runtime::spawn_blocking(move || f(&app.state::<AppState>()))
        .await
        .map_err(|e| e.to_string())?
}

#[tauri::command]
async fn snapshot(app: tauri::AppHandle) -> Result<Snapshot, String> {
    blocking(app, |s| with_panel(s, |p| Ok(control::snapshot(p)))).await
}

/// Writes the first configuration; only when the user presses the button.
#[tauri::command]
async fn create_config(app: tauri::AppHandle) -> Result<String, String> {
    blocking(app, |s| with_panel(s, control::create_config)).await
}

/// `replace_legacy`: the user confirmed that the old `weaver run` agent
/// may be stopped and removed by the install.
#[tauri::command]
async fn start_server(app: tauri::AppHandle, replace_legacy: bool) -> Result<String, String> {
    blocking(app, move |s| {
        with_panel(s, |p| control::start(p, replace_legacy))
    })
    .await
}

#[tauri::command]
async fn restart_server(app: tauri::AppHandle, replace_legacy: bool) -> Result<String, String> {
    blocking(app, move |s| {
        with_panel(s, |p| control::restart(p, replace_legacy))
    })
    .await
}

#[tauri::command]
async fn stop_server(app: tauri::AppHandle) -> Result<String, String> {
    blocking(app, |s| with_panel(s, control::stop)).await
}

#[tauri::command]
async fn migrate_database(app: tauri::AppHandle) -> Result<String, String> {
    blocking(app, |s| with_panel(s, control::migrate)).await
}

#[tauri::command]
async fn start_postgres(app: tauri::AppHandle) -> Result<String, String> {
    blocking(app, |s| with_panel(s, control::start_postgres)).await
}

#[tauri::command]
async fn read_log(app: tauri::AppHandle, name: String) -> Result<String, String> {
    blocking(app, move |s| {
        let text = std::fs::read_to_string(&s.config).map_err(|e| e.to_string())?;
        let root = control::log_root_from_config(&text, &s.config, &s.home)
            .ok_or("설정 파일에서 log_root를 찾지 못했습니다.")?;
        control::log_tail(&root, &name, 400)
    })
    .await
}

#[tauri::command]
async fn open_ui(app: tauri::AppHandle) -> Result<(), String> {
    let reachable = tauri::async_runtime::spawn_blocking(|| {
        let addr = std::net::SocketAddr::from(([127, 0, 0, 1], 8765));
        std::net::TcpStream::connect_timeout(&addr, Duration::from_millis(500)).is_ok()
    })
    .await
    .unwrap_or(false);
    if !reachable {
        return Err(
            "127.0.0.1:8765가 응답하지 않습니다. api 프로세스가 실행 중인지 확인하세요.".into(),
        );
    }
    let url = Url::parse(control::UI_URL).map_err(|e| e.to_string())?;
    if let Some(window) = app.get_webview_window("ui") {
        let _ = window.navigate(url);
        return window.set_focus().map_err(|e| e.to_string());
    }
    WebviewWindowBuilder::new(&app, "ui", WebviewUrl::External(url))
        .title("Weaver")
        .inner_size(1280.0, 860.0)
        .build()
        .map(|_| ())
        .map_err(|e| e.to_string())
}

fn main() {
    let app = tauri::Builder::default()
        .setup(|app| {
            let exe = app
                .path()
                .resource_dir()?
                .join("server")
                .join("weaver-server");
            app.manage(resolve(exe));
            Ok(())
        })
        .invoke_handler(tauri::generate_handler![
            snapshot,
            create_config,
            start_server,
            restart_server,
            stop_server,
            migrate_database,
            start_postgres,
            read_log,
            open_ui
        ])
        .build(tauri::generate_context!())
        .expect("failed to build Weaver desktop");

    app.run(|handle, event| {
        if let RunEvent::Exit = event {
            // The agents belong to launchd; quitting the panel stops nothing.
            let state = handle.state::<AppState>();
            let _ = with_panel(&state, |p| Ok(control::on_app_exit(p)));
        }
    });
}
