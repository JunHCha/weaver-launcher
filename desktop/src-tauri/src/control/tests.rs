//! The control panel manages the server only through launchd and the server
//! CLI: opening or closing the app never starts or kills a server process,
//! "서버 중지" is the only stop and it survives reboots, and the panel tells
//! apart a stopped server, a running one, a configuration hold, a missing or
//! unmigrated database and old SQLite state that must be imported by hand.
//! It never creates a configuration or folders until asked, never removes an
//! old `weaver run` agent without the user's confirmation, never registers a
//! binary that disappears, and can stop the agents even when its own mode is
//! broken. Processes are faked at the `Host` boundary; files are real temp
//! files except plists, which the fake host holds.

use std::cell::RefCell;
use std::collections::{HashMap, HashSet};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};

use super::*;

struct FakeHost {
    /// First rule whose pattern occurs in the command line answers.
    rules: Vec<(String, Output)>,
    files: HashSet<PathBuf>,
    texts: HashMap<PathBuf, String>,
    calls: RefCell<Vec<Cmd>>,
}

impl FakeHost {
    fn new() -> Self {
        FakeHost {
            rules: Vec::new(),
            files: HashSet::new(),
            texts: HashMap::new(),
            calls: RefCell::new(Vec::new()),
        }
    }

    fn on(mut self, pattern: &str, code: i32, stdout: &str, stderr: &str) -> Self {
        self.rules.push((
            pattern.to_string(),
            Output {
                code: Some(code),
                stdout: stdout.to_string(),
                stderr: stderr.to_string(),
            },
        ));
        self
    }

    fn file(mut self, path: impl Into<PathBuf>) -> Self {
        self.files.insert(path.into());
        self
    }

    fn text(mut self, path: impl Into<PathBuf>, text: &str) -> Self {
        let path = path.into();
        self.files.insert(path.clone());
        self.texts.insert(path, text.to_string());
        self
    }

    fn lines(&self) -> Vec<String> {
        self.calls.borrow().iter().map(Cmd::line).collect()
    }
}

impl Host for FakeHost {
    fn run(&self, cmd: &Cmd) -> Result<Output, String> {
        self.calls.borrow_mut().push(cmd.clone());
        let line = cmd.line();
        Ok(self
            .rules
            .iter()
            .find(|(pattern, _)| line.contains(pattern.as_str()))
            .map(|(_, out)| out.clone())
            // launchctl print of an unknown job exits 113.
            .unwrap_or(Output {
                code: Some(113),
                ..Output::default()
            }))
    }

    fn exists(&self, path: &Path) -> bool {
        self.files.contains(path)
    }

    fn read(&self, path: &Path) -> Option<String> {
        self.texts.get(path).cloned()
    }
}

struct TempDir(PathBuf);

impl TempDir {
    fn new() -> Self {
        static NEXT: AtomicUsize = AtomicUsize::new(0);
        let dir = std::env::temp_dir().join(format!(
            "weaver-desktop-test-{}-{}",
            std::process::id(),
            NEXT.fetch_add(1, Ordering::SeqCst)
        ));
        std::fs::create_dir_all(&dir).unwrap();
        TempDir(dir)
    }
}

impl Drop for TempDir {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

const EXE: &str = "/Applications/Weaver.app/Contents/Resources/server/weaver-server";
const HOME: &str = "/Users/tester";

fn frozen() -> ServerMode {
    ServerMode::Frozen {
        exe: PathBuf::from(EXE),
    }
}

fn panel<'a>(host: &'a FakeHost, config: &Path, mode: ServerMode) -> Panel<'a> {
    Panel {
        host,
        mode: Ok(mode),
        config: config.to_path_buf(),
        home: PathBuf::from(HOME),
        uid: 501,
        compose: Some(PathBuf::from("/repo/compose.yaml")),
    }
}

fn written_config(dir: &TempDir, text: &str) -> PathBuf {
    let path = dir.0.join("config.toml");
    std::fs::write(&path, text).unwrap();
    path
}

/// `launchctl print` of the three agents, not of the old `weaver run` one.
const AGENT_PRINT: &str = "print gui/501/io.github.junhcha.weaver.";
const LEGACY_PRINT: &str = "print gui/501/io.github.junhcha.weaver";
const STOP: &str = "uninstall-agent --process api --process worker --process scheduler";

fn dev() -> ServerMode {
    ServerMode::Dev {
        uv: PathBuf::from("/bin/uv"),
        repo: PathBuf::from("/src/weaver"),
    }
}

/// A plist as `plistlib` writes it, running `program`.
fn plist_running(program: &str, process: &str, config: &str) -> String {
    format!(
        "<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n<plist version=\"1.0\">\n<dict>\n\
         \t<key>Label</key>\n\t<string>io.github.junhcha.weaver.{process}</string>\n\
         \t<key>ProgramArguments</key>\n\t<array>\n\t\t<string>{program}</string>\n\
         \t\t<string>-m</string>\n\t\t<string>weaver.app</string>\n\t\t<string>{process}</string>\n\
         \t\t<string>--config</string>\n\t\t<string>{config}</string>\n\t</array>\n</dict>\n</plist>\n"
    )
}

fn legacy_plist() -> PathBuf {
    PathBuf::from(HOME).join("Library/LaunchAgents/io.github.junhcha.weaver.plist")
}

const VALID: &str =
    r#"{"llm": {"available": true, "backend": "anthropic", "reason": "configured"}, "ok": true}"#;

fn running_print(pid: u32) -> String {
    format!(
        "gui/501/io.github.junhcha.weaver.api = {{\n\tactive count = 1\n\tstate = running\n\
         \tprogram = {EXE}\n\tpid = {pid}\n\tlast exit code = (never exited)\n\
         \tendpoints = {{\n\t\tstate = active\n\t}}\n}}\n"
    )
}

fn plists(host: FakeHost) -> FakeHost {
    PROCESSES
        .iter()
        .fold(host, |h, p| h.file(plist_path(Path::new(HOME), p)))
}

const STATUS_READY: &str = "launchd api: state = running\npid = 11\nlast exit code = (never exited)\n\
launchd worker: state = running\npid = 12\nlast exit code = (never exited)\n\
launchd scheduler: state = running\npid = 13\nlast exit code = (never exited)\n\
{\n  \"jobs\": {\n    \"held\": {\n      \"policy\": 2\n    },\n    \"queued\": 4,\n    \"running\": 1\n  },\n\
  \"llm_gate\": {\n    \"reason\": null,\n    \"resume_at\": null,\n    \"state\": \"open\"\n  },\n\
  \"recent_failures\": [],\n  \"sources\": {},\n  \"worker\": \"running\"\n}\n\
log api: /data/logs/weaver-api.log\nlog worker: /data/logs/weaver-worker.log\n";

// ------------------------------------------------------------ server modes

#[test]
fn frozen_mode_runs_the_bundled_binary_with_the_cli_arguments() {
    let cmd = frozen().command(&["config", "check", "--json"]);
    assert_eq!(cmd.line(), format!("{EXE} config check --json"));
}

#[test]
fn development_mode_runs_the_repository_server_through_uv() {
    let mode = ServerMode::Dev {
        uv: PathBuf::from("/Users/tester/.local/bin/uv"),
        repo: PathBuf::from("/src/weaver"),
    };
    let cmd = mode.command(&["install-agent", "--config", "/c.toml"]);
    assert_eq!(
        cmd.line(),
        "/Users/tester/.local/bin/uv run --no-sync --project /src/weaver/server python -m weaver.app \
         install-agent --config /c.toml"
    );
    assert_eq!(cmd.cwd, Some(PathBuf::from("/src/weaver")));
}

#[test]
fn server_commands_see_the_environment_launchd_gives_the_agents() {
    for mode in [frozen(), dev()] {
        let cmd = mode.command(&["status"]);
        assert!(cmd.clean_env, "{}", cmd.line());
        assert_eq!(
            cmd.env,
            vec![(
                "PATH".to_string(),
                "/usr/bin:/bin:/usr/sbin:/sbin".to_string()
            )]
        );
    }
    assert!(!SERVER_ENV.contains(&"WEAVER_DATABASE_URL"));
}

#[test]
fn a_config_path_with_spaces_and_quotes_stays_one_argument() {
    let config = Path::new("/Users/t/Library/Application Support/We'aver/config.toml");
    let host = FakeHost::new()
        .on("config check", 0, r#"{"ok": true}"#, "")
        .on("install-agent", 0, "", "");
    start(&panel(&host, config, dev()), false).unwrap();
    let calls = host.calls.borrow();
    let install = calls.last().unwrap();
    assert_eq!(install.program, PathBuf::from("/bin/uv"));
    assert_eq!(
        install.args,
        vec![
            "run",
            "--no-sync",
            "--project",
            "/src/weaver/server",
            "python",
            "-m",
            "weaver.app",
            "install-agent",
            "--config",
            "/Users/t/Library/Application Support/We'aver/config.toml",
        ]
    );
    assert_eq!(
        shell_quote(&config.to_string_lossy()),
        r#"'/Users/t/Library/Application Support/We'\''aver/config.toml'"#
    );
}

#[test]
fn development_mode_is_chosen_by_dev_repo_and_finds_uv() {
    let host = FakeHost::new()
        .file("/src/weaver/server/pyproject.toml")
        .file("/src/weaver/server/.venv/bin/python")
        .file("/opt/homebrew/bin/uv");
    let settings =
        DesktopSettings::parse(Some(r#"{"dev_repo": "/src/weaver"}"#), &|_| None).unwrap();
    let mode = settings
        .mode(&host, Path::new(HOME), Path::new(EXE))
        .unwrap();
    assert_eq!(
        mode,
        ServerMode::Dev {
            uv: PathBuf::from("/opt/homebrew/bin/uv"),
            repo: PathBuf::from("/src/weaver")
        }
    );
    assert_eq!(
        mode.default_compose(),
        Some(PathBuf::from("/src/weaver/compose.yaml"))
    );
}

#[test]
fn environment_variables_override_desktop_json() {
    let env = |key: &str| match key {
        "WEAVER_DESKTOP_DEV_REPO" => Some("/other".to_string()),
        "WEAVER_DESKTOP_UV" => Some("/bin/uv".to_string()),
        _ => None,
    };
    let settings = DesktopSettings::parse(Some(r#"{"dev_repo": "/src/weaver"}"#), &env).unwrap();
    assert_eq!(settings.dev_repo, Some(PathBuf::from("/other")));
    assert_eq!(settings.uv, Some(PathBuf::from("/bin/uv")));
}

#[test]
fn without_dev_repo_the_bundled_binary_is_used() {
    let settings = DesktopSettings::parse(None, &|_| None).unwrap();
    let mode = settings
        .mode(&FakeHost::new(), Path::new(HOME), Path::new(EXE))
        .unwrap();
    assert_eq!(mode, frozen());
}

#[test]
fn a_dev_repo_without_a_server_project_is_refused() {
    let settings = DesktopSettings::parse(Some(r#"{"dev_repo": "/nowhere"}"#), &|_| None).unwrap();
    let error = settings
        .mode(
            &FakeHost::new().file("/bin/uv"),
            Path::new(HOME),
            Path::new(EXE),
        )
        .unwrap_err();
    assert!(error.contains("/nowhere"), "{error}");
}

#[test]
fn a_dev_repo_without_a_venv_asks_for_uv_sync() {
    let settings =
        DesktopSettings::parse(Some(r#"{"dev_repo": "/src/weaver"}"#), &|_| None).unwrap();
    let error = settings
        .mode(
            &FakeHost::new()
                .file("/src/weaver/server/pyproject.toml")
                .file("/bin/uv"),
            Path::new(HOME),
            Path::new(EXE),
        )
        .unwrap_err();
    assert!(
        error.contains("uv sync --project server --locked"),
        "{error}"
    );
}

// ------------------------------------------------------------- read model

#[test]
fn an_unregistered_server_is_stopped_and_no_command_changes_anything() {
    let dir = TempDir::new();
    let config = written_config(&dir, "log_root = \"/data/logs\"\n");
    let host = FakeHost::new().on("config check", 0, VALID, "").on(
        " status",
        1,
        "launchd api: not loaded\n",
        "Error: database unavailable (OperationalError)\n",
    );
    let snap = snapshot(&panel(&host, &config, frozen()));
    assert_eq!(snap.overall, Overall::Stopped);
    assert!(snap.processes.iter().all(|p| !p.registered && !p.loaded));
    assert_eq!(snap.log_root, Some(PathBuf::from("/data/logs")));
    for line in host.lines() {
        assert!(
            !line.contains("install-agent")
                && !line.contains("uninstall-agent")
                && !line.contains(" bootstrap")
                && !line.contains(" bootout")
                && !line.contains(" kickstart")
                && !line.contains("compose"),
            "opening the panel ran {line}"
        );
    }
}

#[test]
fn running_agents_and_the_database_report_are_shown() {
    let dir = TempDir::new();
    let config = written_config(&dir, "");
    let host = plists(FakeHost::new())
        .on(AGENT_PRINT, 0, &running_print(11), "")
        .on("config check", 0, VALID, "")
        .on(" status", 0, STATUS_READY, "");
    let snap = snapshot(&panel(&host, &config, frozen()));
    assert_eq!(snap.overall, Overall::Running);
    let api = &snap.processes[0];
    assert_eq!(
        (api.registered, api.loaded, api.running, api.pid),
        (true, true, true, Some(11))
    );
    assert_eq!(api.last_exit.as_deref(), Some("(never exited)"));
    assert_eq!(snap.status.database, DatabaseState::Ready);
    let report = snap.status.report.unwrap();
    assert_eq!(report["jobs"]["queued"], 4);
    assert_eq!(report["jobs"]["held"]["policy"], 2);
    assert_eq!(report["llm_gate"]["state"], "open");
    assert_eq!(
        snap.config,
        ConfigState::Valid {
            llm_available: Some(true),
            llm_reason: Some("configured".into()),
            password_placeholder: false
        }
    );
    assert!(host
        .lines()
        .contains(&"/bin/launchctl print gui/501/io.github.junhcha.weaver.worker".to_string()));
}

#[test]
fn loaded_agents_with_an_invalid_configuration_are_on_config_hold() {
    let dir = TempDir::new();
    let config = written_config(&dir, "");
    let host = plists(FakeHost::new())
        .on(AGENT_PRINT, 0, &running_print(11), "")
        .on(
            "config check",
            78,
            r#"{"error": "vault_root: missing required field", "field": "vault_root", "ok": false, "reason": "missing required field"}"#,
            "",
        );
    let snap = snapshot(&panel(&host, &config, frozen()));
    assert_eq!(snap.overall, Overall::ConfigHold);
    assert_eq!(
        snap.config,
        ConfigState::Invalid {
            field: "vault_root".into(),
            reason: "missing required field".into()
        }
    );
    assert_eq!(snap.status.database, DatabaseState::Unchecked);
    assert!(!host
        .lines()
        .iter()
        .any(|l| l.ends_with(" status") || l.contains(" status --config")));
}

#[test]
fn an_unreachable_database_shows_how_to_start_postgres() {
    let dir = TempDir::new();
    let config = written_config(&dir, "");
    let docker = "/usr/local/bin/docker";
    let host = plists(FakeHost::new())
        .file(docker)
        .file("/repo/compose.yaml")
        .on(AGENT_PRINT, 0, &running_print(11), "")
        .on("config check", 0, VALID, "")
        .on(
            " status",
            1,
            "launchd api: state = running\n",
            "Error: database unavailable (OperationalError)\n",
        )
        .on("docker info", 1, "", "Cannot connect to the Docker daemon");
    let snap = snapshot(&panel(&host, &config, frozen()));
    assert_eq!(snap.overall, Overall::DatabaseBlocked);
    assert_eq!(
        snap.status.database,
        DatabaseState::Unavailable {
            reason: "OperationalError".into()
        }
    );
    let help = snap.postgres.unwrap();
    assert_eq!(
        help.docker,
        DockerState::NotRunning {
            docker: docker.into()
        }
    );
    assert!(help.compose_exists);
    assert!(!help.env_exists);
    assert_eq!(help.command, "cd /repo && docker compose up -d postgres");
}

#[test]
fn a_database_behind_the_code_asks_for_migration() {
    let out = Output {
        code: Some(1),
        stdout: "launchd api: not loaded\n".into(),
        stderr: "Error: database schema is not current; run `weaver db migrate`\n".into(),
    };
    assert_eq!(parse_status(&out).database, DatabaseState::MigrationNeeded);
}

#[test]
fn a_database_ahead_of_the_code_is_a_schema_mismatch() {
    let out = Output {
        code: Some(1),
        stdout: String::new(),
        stderr: "Error: database schema does not match this code (changed or unknown migrations); \
                 run `weaver db status` and use the matching release\n"
            .into(),
    };
    assert_eq!(parse_status(&out).database, DatabaseState::SchemaMismatch);
}

#[test]
fn unimported_sqlite_state_is_reported_and_never_imported_automatically() {
    let dir = TempDir::new();
    let config = written_config(&dir, "");
    let host = plists(FakeHost::new())
        .on(AGENT_PRINT, 0, &running_print(11), "")
        .on("config check", 0, VALID, "")
        .on(
            " status",
            1,
            "",
            "Error: state not imported into PostgreSQL: /s/fabric.sqlite3, /s/spinner.sqlite3; \
             run the import command first (nothing was started or written)\n",
        );
    let snap = snapshot(&panel(&host, &config, frozen()));
    assert_eq!(
        snap.status.database,
        DatabaseState::LegacyUnimported {
            paths: "/s/fabric.sqlite3, /s/spinner.sqlite3".into()
        }
    );
    assert_eq!(snap.overall, Overall::DatabaseBlocked);
    assert!(!host.lines().iter().any(|l| l.contains("import-sqlite")));
}

#[test]
fn a_missing_database_url_is_not_configured() {
    let out = Output {
        code: Some(0),
        stdout: "launchd api: not loaded\ndatabase: not configured\n".into(),
        stderr: String::new(),
    };
    assert_eq!(parse_status(&out).database, DatabaseState::NotConfigured);
}

#[test]
fn the_first_run_password_placeholder_is_flagged() {
    let out = Output {
        code: Some(0),
        stdout: r#"{"ok": true}"#.into(),
        stderr: String::new(),
    };
    let text = format!(
        "[database]\nurl = \"postgresql://weaver:{PASSWORD_PLACEHOLDER}@127.0.0.1/weaver\"\n"
    );
    assert_eq!(
        parse_config_check(&out, Some(&text)),
        ConfigState::Valid {
            llm_available: None,
            llm_reason: None,
            password_placeholder: true
        }
    );
}

#[test]
fn a_crashed_agent_waiting_for_restart_shows_its_exit_code() {
    let out = Output {
        code: Some(0),
        stdout: "gui/501/x = {\n\tstate = not running\n\tlast exit code = 1\n}\n".into(),
        stderr: String::new(),
    };
    let view = parse_launchctl_print("worker", "w", true, &out);
    assert!(view.loaded && !view.running);
    assert_eq!(view.pid, None);
    assert_eq!(view.last_exit.as_deref(), Some("1"));
    assert_eq!(view.last_exit_code, Some(1));
    assert!(view.exit_meaning.unwrap().contains("Tailscale"));
}

#[test]
fn exit_codes_of_the_server_are_explained() {
    let out = Output {
        code: Some(0),
        stdout: "gui/501/x = {\n\tstate = not running\n\truns = 7\n\tlast exit code = 78: EX_CONFIG\n}\n"
            .into(),
        stderr: String::new(),
    };
    let view = parse_launchctl_print("api", "x", true, &out);
    assert_eq!((view.runs, view.last_exit_code), (Some(7), Some(78)));
    assert!(view.exit_meaning.unwrap().contains("설정 오류"));
    assert!(exit_meaning(3).unwrap().contains("이미 실행 중"));
    assert_eq!(exit_meaning(0), None);
}

#[test]
fn a_failing_agent_shows_the_end_of_its_error_log() {
    let dir = TempDir::new();
    let logs = dir.0.join("logs");
    std::fs::create_dir_all(&logs).unwrap();
    std::fs::write(
        logs.join("launchd-api.err.log"),
        "old\nError: tailnet address 100.64.0.1 is not assigned; nothing was started\n",
    )
    .unwrap();
    let config = written_config(&dir, &format!("log_root = \"{}\"\n", logs.display()));
    let crashed = "gui/501/x = {\n\tstate = not running\n\truns = 4\n\tlast exit code = 1\n}\n";
    let host = plists(FakeHost::new())
        .on("print gui/501/io.github.junhcha.weaver.api", 0, crashed, "")
        .on(AGENT_PRINT, 0, &running_print(11), "")
        .on("config check", 0, VALID, "")
        .on(" status", 0, STATUS_READY, "");
    let snap = snapshot(&panel(&host, &config, frozen()));
    assert_eq!(snap.overall, Overall::Partial);
    let api = &snap.processes[0];
    assert_eq!(api.runs, Some(4));
    assert!(api.err_tail.as_deref().unwrap().contains("not assigned"));
    assert_eq!(snap.processes[1].err_tail, None);
}

#[test]
fn some_agents_registered_is_partial() {
    let views = vec![
        parse_launchctl_print(
            "api",
            "api",
            true,
            &Output {
                code: Some(0),
                stdout: running_print(1),
                stderr: String::new(),
            },
        ),
        parse_launchctl_print(
            "worker",
            "worker",
            false,
            &Output {
                code: Some(113),
                ..Output::default()
            },
        ),
        parse_launchctl_print(
            "scheduler",
            "scheduler",
            false,
            &Output {
                code: Some(113),
                ..Output::default()
            },
        ),
    ];
    let config = ConfigState::Valid {
        llm_available: None,
        llm_reason: None,
        password_placeholder: false,
    };
    assert_eq!(
        overall(&config, &DatabaseState::Ready, &views, None),
        Overall::Partial
    );
}

// ----------------------------------------------------------------- actions

#[test]
fn start_creates_directories_then_lets_the_server_install_the_agents() {
    let host = FakeHost::new()
        .on("config check", 0, r#"{"ok": true}"#, "")
        .on(
            "install-agent",
            0,
            "Installed /Users/tester/Library/LaunchAgents/x.plist\n",
            "",
        );
    start(&panel(&host, Path::new("/c/config.toml"), frozen()), false).unwrap();
    assert_eq!(
        host.lines(),
        vec![
            "/bin/launchctl print gui/501/io.github.junhcha.weaver".to_string(),
            format!("{EXE} config check --init-directories --json --config /c/config.toml"),
            format!("{EXE} install-agent --config /c/config.toml"),
        ]
    );
}

#[test]
fn start_with_an_invalid_configuration_installs_nothing() {
    let host = FakeHost::new().on(
        "config check",
        78,
        r#"{"field": "database.url", "ok": false, "reason": "expected a postgresql:// URL"}"#,
        "",
    );
    let error = start(&panel(&host, Path::new("/c/config.toml"), frozen()), false).unwrap_err();
    assert!(error.contains("database.url"), "{error}");
    assert!(!host.lines().iter().any(|l| l.contains("install-agent")));
}

#[test]
fn restart_in_development_mode_reinstalls_from_the_repository() {
    let host = FakeHost::new()
        .on("config check", 0, r#"{"ok": true}"#, "")
        .on("install-agent", 0, "", "");
    restart(&panel(&host, Path::new("/c.toml"), dev()), false).unwrap();
    assert_eq!(
        host.lines().last().unwrap(),
        "/bin/uv run --no-sync --project /src/weaver/server python -m weaver.app install-agent --config /c.toml"
    );
}

#[test]
fn an_old_weaver_run_agent_blocks_start_until_the_user_confirms() {
    let legacy = plist_running(
        "/old/venv/bin/python",
        "run",
        "/Users/tester/Weaver/config.toml",
    );
    let host = FakeHost::new()
        .text(legacy_plist(), &legacy)
        .on(LEGACY_PRINT, 0, &running_print(42), "")
        .on("config check", 0, r#"{"ok": true}"#, "")
        .on(
            "install-agent",
            0,
            "Removed the old weaver run LaunchAgent\n",
            "",
        );
    let p = panel(&host, Path::new("/c.toml"), frozen());
    for result in [start(&p, false), restart(&p, false)] {
        let error = result.unwrap_err();
        assert!(
            error.contains("/Users/tester/Weaver/config.toml"),
            "{error}"
        );
    }
    assert!(!host
        .lines()
        .iter()
        .any(|l| l.contains("install-agent") || l.contains("config check")));

    start(&p, true).unwrap();
    assert_eq!(
        host.lines().last().unwrap(),
        &format!("{EXE} install-agent --config /c.toml")
    );
}

#[test]
fn the_panel_shows_an_old_weaver_run_agent_and_its_configuration() {
    let dir = TempDir::new();
    let config = written_config(&dir, "");
    let legacy = plist_running(
        "/old/venv/bin/python",
        "run",
        "/Users/tester/Weaver/config.toml",
    );
    let host = FakeHost::new()
        .text(legacy_plist(), &legacy)
        .on(AGENT_PRINT, 113, "", "")
        .on(LEGACY_PRINT, 0, &running_print(42), "")
        .on("config check", 0, VALID, "")
        .on(" status", 0, "database: not configured\n", "");
    let snap = snapshot(&panel(&host, &config, frozen()));
    assert_eq!(snap.overall, Overall::Legacy);
    let legacy = snap.legacy.unwrap();
    assert!(legacy.running && legacy.registered);
    assert_eq!(legacy.pid, Some(42));
    assert_eq!(
        legacy.config.as_deref(),
        Some("/Users/tester/Weaver/config.toml")
    );
}

#[test]
fn an_app_in_a_disk_image_or_translocated_is_never_registered() {
    for exe in [
        "/Volumes/Weaver/Weaver.app/Contents/Resources/server/weaver-server",
        "/private/var/folders/ab/T/AppTranslocation/1234/d/Weaver.app/Contents/Resources/server/weaver-server",
    ] {
        let host = FakeHost::new()
            .on("config check", 0, r#"{"ok": true}"#, "")
            .on("install-agent", 0, "", "");
        let mode = ServerMode::Frozen { exe: exe.into() };
        let error = start(&panel(&host, Path::new("/c.toml"), mode.clone()), true).unwrap_err();
        assert!(error.contains("/Applications"), "{error}");
        assert!(host.lines().is_empty());

        let dir = TempDir::new();
        let config = written_config(&dir, "");
        let read = FakeHost::new().on("config check", 0, VALID, "").on(" status", 0, "database: not configured\n", "");
        assert!(snapshot(&panel(&read, &config, mode)).location_problem.is_some());
    }
}

#[test]
fn agents_registered_from_another_app_location_are_flagged() {
    let dir = TempDir::new();
    let config = written_config(&dir, "");
    let moved = "/Users/tester/Downloads/Weaver.app/Contents/Resources/server/weaver-server";
    let host = PROCESSES
        .iter()
        .fold(FakeHost::new(), |h, p| {
            h.text(
                plist_path(Path::new(HOME), p),
                &plist_running(moved, p, "/c.toml"),
            )
        })
        .on(AGENT_PRINT, 0, &running_print(11), "")
        .on("config check", 0, VALID, "")
        .on(" status", 0, STATUS_READY, "");
    let snap = snapshot(&panel(&host, &config, frozen()));
    assert_eq!(snap.registered_program, Some(PathBuf::from(moved)));
    assert!(snap.program_mismatch);

    let venv = "/src/weaver/server/.venv/bin/python3";
    let dev_host = PROCESSES
        .iter()
        .fold(FakeHost::new(), |h, p| {
            h.text(
                plist_path(Path::new(HOME), p),
                &plist_running(venv, p, "/c.toml"),
            )
        })
        .on("config check", 0, VALID, "")
        .on(" status", 0, STATUS_READY, "");
    assert!(!snapshot(&panel(&dev_host, &config, dev())).program_mismatch);
}

#[test]
fn stop_removes_the_agents_so_they_stay_stopped_after_reboot() {
    let host = FakeHost::new().on("uninstall-agent", 0, "Removed 3 LaunchAgents.\n", "");
    let message = stop(&panel(&host, Path::new("/c.toml"), frozen())).unwrap();
    assert_eq!(message, "Removed 3 LaunchAgents.");
    // Exactly the three agents: an old `weaver run` agent is never touched.
    assert_eq!(host.lines(), vec![format!("{EXE} {STOP}")]);

    // After a reboot or app relaunch: no plist, nothing loaded, still stopped.
    let dir = TempDir::new();
    let config = written_config(&dir, "");
    let after = FakeHost::new().on("config check", 0, VALID, "").on(
        " status",
        0,
        "database: not configured\n",
        "",
    );
    let snap = snapshot(&panel(&after, &config, frozen()));
    assert_eq!(snap.overall, Overall::Stopped);
    assert!(!after.lines().iter().any(|l| l.contains("install-agent")));
}

#[test]
fn a_broken_development_setting_still_stops_the_registered_agents() {
    let venv = "/src/weaver/server/.venv/bin/python3";
    let host = PROCESSES
        .iter()
        .fold(FakeHost::new(), |h, p| {
            h.text(
                plist_path(Path::new(HOME), p),
                &plist_running(venv, p, "/c.toml"),
            )
        })
        .file(venv)
        .on("uninstall-agent", 0, "Removed 3 LaunchAgents.\n", "");
    let mut p = panel(&host, Path::new("/c.toml"), frozen());
    p.mode = Err("개발 모드에 필요한 uv를 찾지 못했습니다.".into());
    stop(&p).unwrap();
    let calls = host.calls.borrow();
    assert_eq!(calls[0].line(), format!("{venv} -m weaver.app {STOP}"));
    assert!(calls[0].clean_env);
    drop(calls);
    assert!(start(&p, true).is_err());

    // Nothing usable registered: the manual commands, nothing run.
    let empty = FakeHost::new();
    let mut p = panel(&empty, Path::new("/c.toml"), frozen());
    p.mode = Err("uv 없음".into());
    let error = stop(&p).unwrap_err();
    assert!(
        error.contains("launchctl bootout gui/501/io.github.junhcha.weaver.worker"),
        "{error}"
    );
    assert!(empty.lines().is_empty());
}

#[test]
fn a_broken_development_setting_still_shows_the_agents() {
    let dir = TempDir::new();
    let config = written_config(&dir, "");
    let host = plists(FakeHost::new()).on(AGENT_PRINT, 0, &running_print(11), "");
    let mut p = panel(&host, &config, frozen());
    p.mode = Err("uv 없음".into());
    let snap = snapshot(&p);
    assert_eq!(snap.mode, None);
    assert_eq!(snap.mode_error.as_deref(), Some("uv 없음"));
    assert!(snap.processes.iter().all(|v| v.running));
    assert!(matches!(snap.config, ConfigState::Unknown { .. }));
}

#[test]
fn a_failed_stop_reports_the_server_error() {
    let host = FakeHost::new().on(
        "uninstall-agent",
        1,
        "",
        "Error: io.github.junhcha.weaver.worker: bootout exited 5; plist kept\n",
    );
    let error = stop(&panel(&host, Path::new("/c.toml"), frozen())).unwrap_err();
    assert!(error.contains("bootout exited 5"), "{error}");
}

#[test]
fn closing_the_app_runs_no_command_and_leaves_the_server_running() {
    let host = FakeHost::new();
    let commands = on_app_exit(&panel(&host, Path::new("/c.toml"), frozen()));
    assert!(commands.is_empty());
    assert!(host.lines().is_empty());
}

#[test]
fn migrate_runs_db_migrate_with_the_configuration() {
    let host = FakeHost::new().on("db migrate", 0, "applied 0009_llm_call\n", "");
    let message = migrate(&panel(&host, Path::new("/c.toml"), frozen())).unwrap();
    assert_eq!(message, "applied 0009_llm_call");
    assert_eq!(
        host.lines(),
        vec![format!("{EXE} db migrate --config /c.toml")]
    );
}

#[test]
fn postgres_starts_with_compose_when_docker_runs_and_env_exists() {
    let host = FakeHost::new()
        .file("/usr/local/bin/docker")
        .file("/repo/compose.yaml")
        .file("/repo/.env")
        .on("docker info", 0, "27.0.1\n", "")
        .on("compose", 0, "", " Container weaver-postgres-1  Started\n");
    start_postgres(&panel(&host, Path::new("/c.toml"), frozen())).unwrap();
    let calls = host.calls.borrow();
    let up = calls.last().unwrap();
    assert_eq!(
        up.line(),
        "/usr/local/bin/docker compose -f /repo/compose.yaml up -d postgres"
    );
    assert_eq!(up.cwd, Some(PathBuf::from("/repo")));
}

#[test]
fn without_docker_postgres_is_only_explained() {
    let host = FakeHost::new()
        .file("/repo/compose.yaml")
        .file("/repo/.env");
    let error = start_postgres(&panel(&host, Path::new("/c.toml"), frozen())).unwrap_err();
    assert!(error.contains("docker compose up -d postgres"), "{error}");
    assert!(host.lines().is_empty());
}

#[test]
fn without_env_file_postgres_is_not_started() {
    let host = FakeHost::new()
        .file("/usr/local/bin/docker")
        .file("/repo/compose.yaml")
        .on("docker info", 0, "27.0.1\n", "");
    let error = start_postgres(&panel(&host, Path::new("/c.toml"), frozen())).unwrap_err();
    assert!(error.contains("/repo/.env"), "{error}");
    assert!(!host.lines().iter().any(|l| l.contains("compose")));
}

// ------------------------------------------------------------ first config

#[test]
fn opening_the_panel_without_a_config_creates_nothing_and_shows_the_plan() {
    let dir = TempDir::new();
    let config = dir.0.join("weaver").join("config.toml");
    let host = FakeHost::new();
    let snap = snapshot(&panel(&host, &config, frozen()));
    assert_eq!(snap.overall, Overall::ConfigMissing);
    let ConfigState::Missing { plan } = snap.config else {
        panic!("{:?}", snap.config)
    };
    assert_eq!(plan.config_file, config);
    assert_eq!(
        plan.vault_root,
        PathBuf::from("/Users/tester/Documents/Weaver Vault")
    );
    assert_eq!(
        plan.api_key_file,
        dir.0.join("weaver").join("anthropic-api-key")
    );
    assert!(!dir.0.join("weaver").exists());
    assert!(!host.lines().iter().any(|l| l.contains("config check")));
}

#[test]
fn create_config_writes_a_checked_config_with_a_database_url_and_no_sync_root() {
    let dir = TempDir::new();
    let config = dir.0.join("weaver").join("config.toml");
    let host = FakeHost::new().on("--init-directories", 0, r#"{"ok": true}"#, "");
    create_config(&panel(&host, &config, frozen())).unwrap();
    let text = std::fs::read_to_string(&config).unwrap();
    assert!(!text.contains("sync_root"));
    assert!(text.contains("[database]\n"));
    assert!(text.contains(
        "url = \"postgresql://weaver:REPLACE_WITH_WEAVER_POSTGRES_PASSWORD@127.0.0.1:5432/weaver\""
    ));
    assert!(text.contains("log_root = \"/Users/tester/Library/Application Support/Weaver/logs\""));
    let partial = config.with_extension("toml.partial");
    assert_eq!(
        host.lines(),
        vec![format!(
            "{EXE} config check --config {} --init-directories --json",
            partial.display()
        )]
    );
    assert!(!partial.exists());
}

#[test]
fn a_rejected_first_config_leaves_no_file() {
    let dir = TempDir::new();
    let config = dir.0.join("config.toml");
    let host = FakeHost::new().on(
        "--init-directories",
        78,
        r#"{"field": "vault_root", "ok": false, "reason": "x"}"#,
        "",
    );
    assert!(create_config(&panel(&host, &config, frozen())).is_err());
    assert!(!config.exists());
    assert!(!config.with_extension("toml.partial").exists());
}

#[test]
fn an_existing_config_is_never_rewritten() {
    let dir = TempDir::new();
    let config = written_config(&dir, "# mine\n");
    let host = FakeHost::new();
    assert!(create_config(&panel(&host, &config, frozen())).is_err());
    assert_eq!(std::fs::read_to_string(&config).unwrap(), "# mine\n");
    assert!(host.lines().is_empty());
}

#[test]
fn the_llm_key_file_is_read_from_the_llm_table() {
    let text = "log_root = \"/l\"\n[llm]\nbackend = \"anthropic\"\napi_key_file = \"~/.config/weaver/key\"\n";
    assert_eq!(
        config_path_value(
            text,
            Some("llm"),
            "api_key_file",
            Path::new("/c/config.toml"),
            Path::new(HOME)
        ),
        Some(PathBuf::from("/Users/tester/.config/weaver/key"))
    );
    assert_eq!(
        config_path_value(
            text,
            None,
            "api_key_file",
            Path::new("/c/config.toml"),
            Path::new(HOME)
        ),
        None
    );
}

// -------------------------------------------------------------------- logs

#[test]
fn log_root_is_read_from_the_top_level_of_the_config() {
    let home = Path::new(HOME);
    let file = Path::new("/c/config.toml");
    assert_eq!(
        log_root_from_config("vault_root = \"/v\"\nlog_root = \"~/logs\"\n", file, home),
        Some(PathBuf::from("/Users/tester/logs"))
    );
    assert_eq!(
        log_root_from_config("log_root = 'logs'\n", file, home),
        Some(PathBuf::from("/c/logs"))
    );
    assert_eq!(
        log_root_from_config("[wiki]\nlog_root = \"/x\"\n", file, home),
        None
    );
}

#[test]
fn log_tail_returns_the_last_lines_of_a_process_log() {
    let dir = TempDir::new();
    let body: String = (1..=500).map(|i| format!("line {i}\n")).collect();
    std::fs::write(dir.0.join("weaver-worker.log"), body).unwrap();
    assert_eq!(
        log_tail(&dir.0, "weaver-worker.log", 3).unwrap(),
        "line 498\nline 499\nline 500"
    );
}

#[test]
fn log_tail_of_a_large_log_drops_the_cut_first_line() {
    let dir = TempDir::new();
    let line = "x".repeat(99) + "\n";
    std::fs::write(dir.0.join("weaver-api.log"), line.repeat(5000)).unwrap();
    let tail = log_tail(&dir.0, "weaver-api.log", 100_000).unwrap();
    assert!(tail.lines().all(|l| l.len() == 99));
    assert_eq!(tail.lines().count(), 256 * 1024 / 100);
}

#[test]
fn log_tail_reads_only_the_known_log_files() {
    let dir = TempDir::new();
    assert!(log_tail(&dir.0, "../config.toml", 10).is_err());
    assert!(log_tail(&dir.0, "weaver-api.log", 10)
        .unwrap_err()
        .contains("아직 없습니다"));
}

// ------------------------------------------------------------- real host

#[test]
fn the_real_host_stops_a_command_past_its_timeout() {
    let started = std::time::Instant::now();
    let slow = Cmd::new("/bin/sh", &["-c", "sleep 30 & wait"]).timeout(Duration::from_millis(300));
    let error = SystemHost.run(&slow).unwrap_err();
    assert!(error.contains("끝나지 않아"), "{error}");
    assert!(started.elapsed() < Duration::from_secs(10));

    let mut quick = Cmd::new(
        "/bin/sh",
        &[
            "-c",
            "printf \"$1\"; echo \"$WEAVER_DATABASE_URL\" >&2",
            "sh",
            "a b",
        ],
    );
    quick.clean_env = true;
    let out = SystemHost.run(&quick).unwrap();
    assert_eq!(
        (out.code, out.stdout.as_str(), out.stderr.trim()),
        (Some(0), "a b", "")
    );
}
