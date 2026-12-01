//! The control panel's model: which commands it runs and how it reads them.
//!
//! The server runs as three launchd agents (`api`, `worker`, `scheduler`,
//! ADR-054). The app never starts server processes itself. Every change goes
//! through the server CLI, so the app does not know the plist format:
//!
//! - start and restart: `weaver install-agent --config <file>` (writes the
//!   three plists and re-bootstraps them; a restart also picks up a new
//!   executable path or a switch to development mode). The server also
//!   removes the agent of the old `weaver run` there, so the panel refuses
//!   while that agent exists until the user confirms replacing it,
//! - stop: `weaver uninstall-agent --process api --process worker --process
//!   scheduler` (bootout and plist removal of exactly those three, so a
//!   stopped server stays stopped across reboots and an old `weaver run`
//!   agent is never touched),
//! - first configuration: written only when the user presses the button,
//! - database: `weaver db migrate`, and `docker compose up -d postgres`.
//!
//! The app itself only reads: `launchctl print gui/<uid>/<label>` for each
//! agent and the old one, the plists, `weaver config check --check-llm
//! --json`, `weaver status` and the agents' error logs. All processes go
//! through [`Host`], so tests replace them with a fake.

use std::io::{Read, Seek, SeekFrom};
use std::path::{Path, PathBuf};
use std::sync::Mutex;
use std::time::Duration;

use serde::Serialize;
use serde_json::Value;

pub const PROCESSES: [&str; 3] = ["api", "worker", "scheduler"];
/// The old `weaver run` agent's label; the processes' labels extend it.
pub const LABEL_PREFIX: &str = "io.github.junhcha.weaver";
pub const UI_URL: &str = "http://127.0.0.1:8765/";
pub const PASSWORD_PLACEHOLDER: &str = "REPLACE_WITH_WEAVER_POSTGRES_PASSWORD";
const LAUNCHCTL: &str = "/bin/launchctl";
/// Extra PATH for Docker started from a GUI app (its credential helpers):
/// launchd gives apps only /usr/bin:/bin.
const TOOL_PATH: &str = "/opt/homebrew/bin:/usr/local/bin:\
/Applications/Docker.app/Contents/Resources/bin:/usr/bin:/bin:/usr/sbin:/sbin";
/// The PATH launchd gives the agents (their plists set none).
const LAUNCHD_PATH: &str = "/usr/bin:/bin:/usr/sbin:/sbin";
/// What a server CLI call keeps from the app's environment, so the panel
/// sees the configuration as the agents do: launchd passes them only these
/// and the plist's own variables, never `WEAVER_DATABASE_URL`, an API key
/// variable or `WEAVER_SUPERVISED`.
pub const SERVER_ENV: [&str; 5] = ["HOME", "USER", "LOGNAME", "SHELL", "TMPDIR"];

const READ_TIMEOUT: Duration = Duration::from_secs(60);
/// install-agent and uninstall-agent boot agents out; the worker may take up
/// to its 300 s ExitTimeOut to finish an in-flight LLM call.
const AGENT_TIMEOUT: Duration = Duration::from_secs(600);
const MIGRATE_TIMEOUT: Duration = Duration::from_secs(600);
/// `docker compose up` may pull the image first.
const COMPOSE_TIMEOUT: Duration = Duration::from_secs(900);

// ---------------------------------------------------------------- boundary

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Cmd {
    pub program: PathBuf,
    pub args: Vec<String>,
    pub cwd: Option<PathBuf>,
    pub env: Vec<(String, String)>,
    /// Start from an empty environment plus [`SERVER_ENV`] and `env`.
    pub clean_env: bool,
    /// Killed (with its process group) when it runs longer.
    pub timeout: Duration,
}

impl Cmd {
    fn new(program: impl Into<PathBuf>, args: &[&str]) -> Self {
        Cmd {
            program: program.into(),
            args: args.iter().map(|a| a.to_string()).collect(),
            cwd: None,
            env: Vec::new(),
            clean_env: false,
            timeout: READ_TIMEOUT,
        }
    }

    fn timeout(mut self, timeout: Duration) -> Self {
        self.timeout = timeout;
        self
    }

    /// `program arg arg` for display and tests.
    pub fn line(&self) -> String {
        let mut parts = vec![self.program.to_string_lossy().into_owned()];
        parts.extend(self.args.iter().cloned());
        parts.join(" ")
    }
}

#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Output {
    /// None when the process was killed by a signal.
    pub code: Option<i32>,
    pub stdout: String,
    pub stderr: String,
}

impl Output {
    pub fn ok(&self) -> bool {
        self.code == Some(0)
    }

    fn text(&self) -> String {
        let mut text = self.stdout.trim_end().to_string();
        let err = self.stderr.trim_end();
        if !err.is_empty() {
            if !text.is_empty() {
                text.push('\n');
            }
            text.push_str(err);
        }
        text
    }
}

/// Everything the panel does outside its own memory.
pub trait Host {
    /// Run to completion. Err when the program could not be started or ran
    /// past its timeout.
    fn run(&self, cmd: &Cmd) -> Result<Output, String>;
    fn exists(&self, path: &Path) -> bool;
    /// A small text file (plists), None when missing or unreadable.
    fn read(&self, path: &Path) -> Option<String>;
}

/// The real host: `std::process::Command` and the file system.
pub struct SystemHost;

impl Host for SystemHost {
    fn run(&self, cmd: &Cmd) -> Result<Output, String> {
        use std::os::unix::process::CommandExt;
        use std::process::{Command, Stdio};
        use std::time::Instant;

        let mut command = Command::new(&cmd.program);
        command
            .args(&cmd.args)
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            // Its own process group, so a timeout also ends what it started
            // (uv's python, docker's plugins) and the pipes close.
            .process_group(0);
        if cmd.clean_env {
            command.env_clear();
            for key in SERVER_ENV {
                if let Ok(value) = std::env::var(key) {
                    command.env(key, value);
                }
            }
        } else {
            command.env_remove("WEAVER_SUPERVISED");
        }
        if let Some(dir) = &cmd.cwd {
            command.current_dir(dir);
        }
        for (key, value) in &cmd.env {
            command.env(key, value);
        }
        let mut child = command
            .spawn()
            .map_err(|e| format!("{}을(를) 실행할 수 없습니다: {e}", cmd.line()))?;
        let drain = |pipe: Option<Box<dyn Read + Send>>| {
            std::thread::spawn(move || {
                let mut bytes = Vec::new();
                if let Some(mut pipe) = pipe {
                    let _ = pipe.read_to_end(&mut bytes);
                }
                bytes
            })
        };
        let stdout = drain(
            child
                .stdout
                .take()
                .map(|p| Box::new(p) as Box<dyn Read + Send>),
        );
        let stderr = drain(
            child
                .stderr
                .take()
                .map(|p| Box::new(p) as Box<dyn Read + Send>),
        );
        let deadline = Instant::now() + cmd.timeout;
        let status = loop {
            match child.try_wait() {
                Ok(Some(status)) => break Some(status),
                Ok(None) if Instant::now() >= deadline => {
                    // SAFETY: kill(2) on our child's process group.
                    unsafe { libc::kill(-(child.id() as i32), libc::SIGKILL) };
                    let _ = child.wait();
                    break None;
                }
                Ok(None) => std::thread::sleep(Duration::from_millis(50)),
                Err(e) => return Err(format!("{}: {e}", cmd.line())),
            }
        };
        let stdout = stdout.join().unwrap_or_default();
        let stderr = stderr.join().unwrap_or_default();
        let Some(status) = status else {
            return Err(format!(
                "{}이(가) {}초 안에 끝나지 않아 중단했습니다.",
                cmd.line(),
                cmd.timeout.as_secs()
            ));
        };
        Ok(Output {
            code: status.code(),
            stdout: String::from_utf8_lossy(&stdout).into_owned(),
            stderr: String::from_utf8_lossy(&stderr).into_owned(),
        })
    }

    fn exists(&self, path: &Path) -> bool {
        path.exists()
    }

    fn read(&self, path: &Path) -> Option<String> {
        std::fs::read_to_string(path).ok()
    }
}

// ------------------------------------------------------------- server mode

/// How the server CLI is invoked. The launchd agents run whatever
/// interpreter `install-agent` was invoked with (`sys.executable`): the
/// frozen binary, or in development mode `<repo>/server/.venv/bin/python`
/// with the editable `weaver` package, so a restart picks up code changes.
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub enum ServerMode {
    /// The PyInstaller binary bundled in the app (`Resources/server`).
    Frozen { exe: PathBuf },
    /// `uv run --no-sync --project <repo>/server python -m weaver.app ...`:
    /// the existing venv as it is, never synced or re-locked by the panel.
    Dev { uv: PathBuf, repo: PathBuf },
}

impl ServerMode {
    pub fn command(&self, args: &[&str]) -> Cmd {
        let mut cmd = match self {
            ServerMode::Frozen { exe } => Cmd::new(exe, args),
            ServerMode::Dev { uv, repo } => {
                let project = repo.join("server");
                let mut all = vec![
                    "run".to_string(),
                    "--no-sync".to_string(),
                    "--project".to_string(),
                    project.to_string_lossy().into_owned(),
                    "python".to_string(),
                    "-m".to_string(),
                    "weaver.app".to_string(),
                ];
                all.extend(args.iter().map(|a| a.to_string()));
                let mut cmd = Cmd::new(uv, &[]);
                cmd.args = all;
                cmd.cwd = Some(repo.clone());
                cmd
            }
        };
        cmd.clean_env = true;
        cmd.env.push(("PATH".into(), LAUNCHD_PATH.into()));
        cmd
    }

    /// compose.yaml: the repository's in development mode, else configured.
    pub fn default_compose(&self) -> Option<PathBuf> {
        match self {
            ServerMode::Dev { repo, .. } => Some(repo.join("compose.yaml")),
            ServerMode::Frozen { .. } => None,
        }
    }

    /// Whether an agent registered to run `program` runs this mode's server.
    pub fn runs(&self, program: &Path) -> bool {
        match self {
            ServerMode::Frozen { exe } => program == exe,
            ServerMode::Dev { repo, .. } => {
                program.parent() == Some(&repo.join("server").join(".venv").join("bin"))
            }
        }
    }

    /// The interpreter the plists will name after a start or restart.
    pub fn program_display(&self) -> PathBuf {
        match self {
            ServerMode::Frozen { exe } => exe.clone(),
            ServerMode::Dev { repo, .. } => repo.join("server/.venv/bin/python"),
        }
    }
}

/// A frozen binary the agents cannot keep using: inside a mounted disk image
/// or a translocated copy, both of which disappear (ad-hoc signed apps run
/// translocated when opened from the download location).
pub fn temporary_location(exe: &Path) -> Option<&'static str> {
    let text = exe.to_string_lossy();
    if text.contains("/AppTranslocation/") {
        Some("앱이 macOS의 임시 격리 위치(App Translocation)에서 실행 중입니다")
    } else if text.starts_with("/Volumes/") {
        Some("앱이 디스크 이미지(/Volumes)에서 실행 중입니다")
    } else {
        None
    }
}

/// The app's own settings (`desktop.json` next to config.toml), each
/// overridable by an environment variable for a terminal launch.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct DesktopSettings {
    /// Repository root for development mode (`WEAVER_DESKTOP_DEV_REPO`).
    pub dev_repo: Option<PathBuf>,
    /// Absolute uv path (`WEAVER_DESKTOP_UV`); searched when absent.
    pub uv: Option<PathBuf>,
    /// compose.yaml holding the postgres service (`WEAVER_DESKTOP_COMPOSE`).
    pub compose_file: Option<PathBuf>,
}

impl DesktopSettings {
    pub fn parse(json: Option<&str>, env: &dyn Fn(&str) -> Option<String>) -> Result<Self, String> {
        let file: Value = match json {
            Some(text) => serde_json::from_str(text)
                .map_err(|e| format!("desktop.json을 읽을 수 없습니다: {e}"))?,
            None => Value::Null,
        };
        let pick = |key: &str, var: &str| -> Option<PathBuf> {
            env(var)
                .filter(|v| !v.is_empty())
                .or_else(|| file.get(key).and_then(Value::as_str).map(str::to_string))
                .map(PathBuf::from)
        };
        Ok(DesktopSettings {
            dev_repo: pick("dev_repo", "WEAVER_DESKTOP_DEV_REPO"),
            uv: pick("uv", "WEAVER_DESKTOP_UV"),
            compose_file: pick("compose_file", "WEAVER_DESKTOP_COMPOSE"),
        })
    }

    /// Development mode when `dev_repo` is set, else the bundled binary.
    pub fn mode(
        &self,
        host: &dyn Host,
        home: &Path,
        frozen_exe: &Path,
    ) -> Result<ServerMode, String> {
        let Some(repo) = &self.dev_repo else {
            return Ok(ServerMode::Frozen {
                exe: frozen_exe.to_path_buf(),
            });
        };
        if !repo.is_absolute() || !host.exists(&repo.join("server").join("pyproject.toml")) {
            return Err(format!(
                "개발 모드 레포 경로가 올바르지 않습니다: {} (server/pyproject.toml이 있는 절대 경로)",
                repo.display()
            ));
        }
        if !host.exists(&repo.join("server/.venv/bin/python")) {
            return Err(format!(
                "개발 모드의 가상환경이 없습니다. 레포에서 `uv sync --project server --locked`를 먼저 실행하세요: {}",
                repo.join("server/.venv").display()
            ));
        }
        let uv = match &self.uv {
            Some(uv) => uv.clone(),
            None => uv_candidates(home)
                .into_iter()
                .find(|p| host.exists(p))
                .ok_or("개발 모드에 필요한 uv를 찾지 못했습니다. desktop.json의 uv에 절대 경로를 적으세요.")?,
        };
        Ok(ServerMode::Dev {
            uv,
            repo: repo.clone(),
        })
    }
}

fn uv_candidates(home: &Path) -> Vec<PathBuf> {
    vec![
        home.join(".local/bin/uv"),
        home.join(".cargo/bin/uv"),
        PathBuf::from("/opt/homebrew/bin/uv"),
        PathBuf::from("/usr/local/bin/uv"),
    ]
}

fn docker_candidates() -> Vec<PathBuf> {
    vec![
        PathBuf::from("/usr/local/bin/docker"),
        PathBuf::from("/opt/homebrew/bin/docker"),
        PathBuf::from("/Applications/Docker.app/Contents/Resources/bin/docker"),
    ]
}

// ----------------------------------------------------------------- context

pub struct Panel<'a> {
    pub host: &'a dyn Host,
    /// Err when development mode is misconfigured: reading launchd and
    /// stopping still work (see [`stop`]).
    pub mode: Result<ServerMode, String>,
    pub config: PathBuf,
    pub home: PathBuf,
    pub uid: u32,
    pub compose: Option<PathBuf>,
}

impl Panel<'_> {
    fn config_arg(&self) -> String {
        self.config.to_string_lossy().into_owned()
    }

    fn mode(&self) -> Result<&ServerMode, String> {
        self.mode.as_ref().map_err(Clone::clone)
    }

    fn server(&self, args: &[&str]) -> Result<Cmd, String> {
        Ok(self.mode()?.command(args))
    }

    fn with_config(&self, args: &[&str]) -> Result<Cmd, String> {
        let config = self.config_arg();
        let mut all: Vec<&str> = args.to_vec();
        all.extend(["--config", config.as_str()]);
        self.server(&all)
    }

    fn run(&self, cmd: &Cmd) -> Result<Output, String> {
        self.host.run(cmd)
    }
}

// ------------------------------------------------------------ first config

/// Same selection order as the server: WEAVER_CONFIG, then XDG_CONFIG_HOME,
/// then ~/.config/weaver/config.toml. An app opened from Finder sees none of
/// the shell's variables, so this is usually the last.
pub fn config_path(env: &dyn Fn(&str) -> Option<String>, home: &Path) -> PathBuf {
    if let Some(p) = env("WEAVER_CONFIG").filter(|p| !p.is_empty()) {
        return PathBuf::from(p);
    }
    let base = match env("XDG_CONFIG_HOME").filter(|p| !p.is_empty()) {
        Some(x) => PathBuf::from(x),
        None => home.join(".config"),
    };
    base.join("weaver").join("config.toml")
}

fn toml_str(path: &Path) -> String {
    let raw = path
        .to_string_lossy()
        .replace('\\', "\\\\")
        .replace('"', "\\\"");
    format!("\"{raw}\"")
}

/// What "설정 만들기" would write, shown before anything is created.
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct FirstConfig {
    pub config_file: PathBuf,
    pub archive_root: PathBuf,
    pub vault_root: PathBuf,
    pub state_root: PathBuf,
    pub log_root: PathBuf,
    pub api_key_file: PathBuf,
}

impl FirstConfig {
    pub fn plan(home: &Path, config_file: &Path) -> Self {
        let data = home.join("Library/Application Support/Weaver");
        let dir = config_file.parent().unwrap_or(Path::new("/"));
        FirstConfig {
            config_file: config_file.to_path_buf(),
            archive_root: data.join("archive"),
            vault_root: home.join("Documents/Weaver Vault"),
            state_root: data.join("state"),
            log_root: data.join("logs"),
            api_key_file: dir.join("anthropic-api-key"),
        }
    }

    /// The database password is a placeholder the panel recognises (see
    /// [`PASSWORD_PLACEHOLDER`]); the API key is read from a file because
    /// launchd passes no shell environment to the agents.
    pub fn text(&self) -> String {
        format!(
            "# Written by Weaver Desktop. Edit freely; it is never overwritten.\n\
             archive_root = {}\nvault_root = {}\nstate_root = {}\nlog_root = {}\n\n\
             [llm]\nbackend = \"anthropic\"\n\
             # A file holding only the key (chmod 600); launchd agents get no shell environment.\n\
             api_key_file = {}\n\n\
             [database]\n\
             # Put WEAVER_POSTGRES_PASSWORD from the .env next to compose.yaml here.\n\
             url = \"postgresql://weaver:{PASSWORD_PLACEHOLDER}@127.0.0.1:5432/weaver\"\n",
            toml_str(&self.archive_root),
            toml_str(&self.vault_root),
            toml_str(&self.state_root),
            toml_str(&self.log_root),
            toml_str(&self.api_key_file),
        )
    }
}

/// Serialises "설정 만들기" so two calls never share the `.partial` file.
static CREATE_CONFIG: Mutex<()> = Mutex::new(());

/// "설정 만들기": write the first configuration, only on the user's request.
/// An existing file is never rewritten. The file appears only after the
/// server accepted it; `--init-directories` also creates the data folders
/// (the vault included).
pub fn create_config(panel: &Panel) -> Result<String, String> {
    let _guard = CREATE_CONFIG.lock().unwrap_or_else(|e| e.into_inner());
    let path = &panel.config;
    if path.exists() {
        return Err(format!("{}이(가) 이미 있어 그대로 둡니다.", path.display()));
    }
    let plan = FirstConfig::plan(&panel.home, path);
    let check = |partial: &str| {
        panel.server(&[
            "config",
            "check",
            "--config",
            partial,
            "--init-directories",
            "--json",
        ])
    };
    // Resolve the command before touching the disk.
    let dir = path.parent().ok_or("config path has no parent")?;
    let partial = path.with_extension("toml.partial");
    let partial_arg = partial.to_string_lossy().into_owned();
    let cmd = check(&partial_arg)?;
    std::fs::create_dir_all(dir).map_err(|e| format!("설정 폴더를 만들 수 없습니다: {e}"))?;
    std::fs::write(&partial, plan.text())
        .map_err(|e| format!("설정 파일을 쓸 수 없습니다: {e}"))?;
    match panel.run(&cmd) {
        Ok(out) if out.ok() => {
            std::fs::rename(&partial, path)
                .map_err(|e| format!("설정 파일을 저장할 수 없습니다: {e}"))?;
            Ok(format!("{}을(를) 만들었습니다.", path.display()))
        }
        Ok(out) => {
            let _ = std::fs::remove_file(&partial);
            Err(format!("설정을 만들지 못했습니다:\n{}", out.text()))
        }
        Err(e) => {
            let _ = std::fs::remove_file(&partial);
            Err(e)
        }
    }
}

// -------------------------------------------------------------- read model

#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
#[serde(tag = "state", rename_all = "snake_case")]
pub enum ConfigState {
    /// No file yet: nothing is created until the user asks.
    Missing {
        plan: FirstConfig,
    },
    Valid {
        llm_available: Option<bool>,
        llm_reason: Option<String>,
        /// `[database] url` still holds the first-run placeholder.
        password_placeholder: bool,
    },
    Invalid {
        field: String,
        reason: String,
    },
    /// The server CLI could not run or answered something unreadable.
    Unknown {
        message: String,
    },
}

/// `weaver config check --check-llm --json`: one JSON object on stdout.
pub fn parse_config_check(out: &Output, config_text: Option<&str>) -> ConfigState {
    let json = out
        .stdout
        .lines()
        .rev()
        .find_map(|line| serde_json::from_str::<Value>(line.trim()).ok());
    match json {
        Some(v) if v.get("ok") == Some(&Value::Bool(true)) => ConfigState::Valid {
            llm_available: v.pointer("/llm/available").and_then(Value::as_bool),
            llm_reason: v
                .pointer("/llm/reason")
                .and_then(Value::as_str)
                .map(str::to_string),
            password_placeholder: config_text.is_some_and(|t| t.contains(PASSWORD_PLACEHOLDER)),
        },
        Some(v) if v.get("ok") == Some(&Value::Bool(false)) => ConfigState::Invalid {
            field: v
                .get("field")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_string(),
            reason: v
                .get("reason")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_string(),
        },
        _ => ConfigState::Unknown {
            message: out.text(),
        },
    }
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
#[serde(tag = "state", rename_all = "snake_case")]
pub enum DatabaseState {
    /// Not asked, because the configuration is invalid.
    Unchecked,
    NotConfigured,
    Unavailable {
        reason: String,
    },
    MigrationNeeded,
    /// The database has migrations this code does not know (or changed ones).
    SchemaMismatch,
    /// Old per-file SQLite state was never imported; the server refuses to
    /// start. The panel only explains `weaver db import-sqlite`.
    LegacyUnimported {
        paths: String,
    },
    Ready,
    Unknown {
        message: String,
    },
}

#[derive(Clone, Debug, PartialEq, Serialize)]
pub struct ServerStatus {
    pub database: DatabaseState,
    /// `weaver status`'s JSON (worker, llm_gate, jobs, recent_failures).
    pub report: Option<Value>,
}

/// `weaver status`: launchd lines, then either the report as indented JSON
/// or one database line; refusals from opening the database go to stderr.
pub fn parse_status(out: &Output) -> ServerStatus {
    let both = format!("{}\n{}", out.stdout, out.stderr);
    let has = |needle: &str| both.contains(needle);
    let database = if has("database: not configured") || has("database.url: not configured") {
        DatabaseState::NotConfigured
    } else if has("state not imported into PostgreSQL") {
        let paths = both
            .split("state not imported into PostgreSQL: ")
            .nth(1)
            .and_then(|rest| rest.split("; run the import").next())
            .unwrap_or("")
            .trim()
            .to_string();
        DatabaseState::LegacyUnimported { paths }
    } else if has("schema is not current") {
        DatabaseState::MigrationNeeded
    } else if has("schema does not match this code") {
        DatabaseState::SchemaMismatch
    } else if let Some(reason) = unavailable_reason(&both) {
        DatabaseState::Unavailable { reason }
    } else {
        match indented_json(&out.stdout) {
            Some(report) => {
                return ServerStatus {
                    database: DatabaseState::Ready,
                    report: Some(report),
                }
            }
            None => DatabaseState::Unknown {
                message: out.text(),
            },
        }
    };
    ServerStatus {
        database,
        report: None,
    }
}

fn unavailable_reason(text: &str) -> Option<String> {
    for marker in ["database: unavailable (", "database unavailable ("] {
        if let Some(rest) = text.split(marker).nth(1) {
            return Some(rest.split(')').next().unwrap_or("").to_string());
        }
    }
    None
}

/// The top-level object printed with `indent=2`: from a `{` line to the next
/// `}` line, both at column 0.
fn indented_json(stdout: &str) -> Option<Value> {
    let lines: Vec<&str> = stdout.lines().collect();
    let start = lines.iter().position(|l| *l == "{")?;
    let end = start + lines[start..].iter().position(|l| *l == "}")?;
    serde_json::from_str(&lines[start..=end].join("\n")).ok()
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct ProcessView {
    pub name: String,
    pub label: String,
    /// The plist is in ~/Library/LaunchAgents (it starts at login).
    pub registered: bool,
    /// launchd has the job (`launchctl print` succeeds).
    pub loaded: bool,
    pub running: bool,
    pub pid: Option<u32>,
    /// `last exit code` as launchd prints it (`1`, `78: EX_CONFIG`,
    /// `(never exited)`).
    pub last_exit: Option<String>,
    /// Its number; set only when the job has exited since it was loaded.
    pub last_exit_code: Option<i32>,
    /// What the server means by that code, when it is one of its own.
    pub exit_meaning: Option<String>,
    /// How often launchd has started it since it was loaded (`runs`).
    pub runs: Option<u32>,
    /// The end of `launchd-<name>.err.log` when the job is not running or
    /// has exited unsuccessfully: why it keeps failing.
    pub err_tail: Option<String>,
}

pub fn label_of(process: &str) -> String {
    format!("{LABEL_PREFIX}.{process}")
}

pub fn plist_path(home: &Path, process: &str) -> PathBuf {
    plist_of_label(home, &label_of(process))
}

fn plist_of_label(home: &Path, label: &str) -> PathBuf {
    home.join("Library/LaunchAgents")
        .join(format!("{label}.plist"))
}

/// The server's own exit codes (`weaver.app`): what a crash loop means.
pub fn exit_meaning(code: i32) -> Option<&'static str> {
    match code {
        0 => None,
        1 => Some("오류로 종료: 데이터베이스 연결 실패, 수신 주소(Tailscale) 없음 등. 아래 오류 로그를 보세요"),
        2 => Some("명령 인자 오류: 포트 충돌이나 잘못된 경로 등. 아래 오류 로그를 보세요"),
        3 => Some("같은 프로세스가 이미 실행 중이라 종료(중복 실행)"),
        78 => Some("설정 오류: 고칠 때까지 약 10분마다 다시 시도"),
        _ => None,
    }
}

/// `launchctl print gui/<uid>/<label>`: the job's first `state`, `pid`,
/// `runs` and `last exit code` lines.
pub fn parse_launchctl_print(
    name: &str,
    label: &str,
    registered: bool,
    out: &Output,
) -> ProcessView {
    let mut view = ProcessView {
        name: name.to_string(),
        label: label.to_string(),
        registered,
        loaded: out.ok(),
        running: false,
        pid: None,
        last_exit: None,
        last_exit_code: None,
        exit_meaning: None,
        runs: None,
        err_tail: None,
    };
    if !view.loaded {
        return view;
    }
    let field = |key: &str| {
        out.stdout
            .lines()
            .map(str::trim)
            .find_map(|l| l.strip_prefix(key).map(|v| v.trim().to_string()))
    };
    view.running = field("state = ").as_deref() == Some("running");
    view.pid = field("pid = ").and_then(|p| p.parse().ok());
    view.runs = field("runs = ").and_then(|r| r.parse().ok());
    view.last_exit = field("last exit code = ");
    view.last_exit_code = view
        .last_exit
        .as_deref()
        .and_then(|e| e.split(':').next())
        .and_then(|n| n.trim().parse().ok());
    view.exit_meaning = view
        .last_exit_code
        .and_then(exit_meaning)
        .map(str::to_string);
    view
}

/// The agent of the removed `weaver run`, which `install-agent` stops and
/// deletes. It may still run a live server with another configuration.
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct LegacyAgent {
    pub plist: PathBuf,
    pub registered: bool,
    pub loaded: bool,
    pub running: bool,
    pub pid: Option<u32>,
    /// `--config` from its plist, when readable.
    pub config: Option<String>,
}

pub fn legacy_agent(panel: &Panel) -> Option<LegacyAgent> {
    let plist = plist_of_label(&panel.home, LABEL_PREFIX);
    let registered = panel.host.exists(&plist);
    let target = format!("gui/{}/{LABEL_PREFIX}", panel.uid);
    let out = panel
        .run(&Cmd::new(LAUNCHCTL, &["print", &target]).timeout(Duration::from_secs(10)))
        .unwrap_or_default();
    let view = parse_launchctl_print("legacy", LABEL_PREFIX, registered, &out);
    if !view.registered && !view.loaded {
        return None;
    }
    let config = panel
        .host
        .read(&plist)
        .and_then(|text| plist_program_arguments(&text))
        .and_then(|args| {
            args.iter()
                .position(|a| a == "--config")
                .and_then(|i| args.get(i + 1).cloned())
        });
    Some(LegacyAgent {
        plist,
        registered: view.registered,
        loaded: view.loaded,
        running: view.running,
        pid: view.pid,
        config,
    })
}

/// `ProgramArguments` of an XML plist as `plistlib` writes it.
pub fn plist_program_arguments(text: &str) -> Option<Vec<String>> {
    let after = text.split("<key>ProgramArguments</key>").nth(1)?;
    let array = after.trim_start().strip_prefix("<array>")?;
    let body = array.split("</array>").next()?;
    let args = body
        .split("<string>")
        .skip(1)
        .filter_map(|part| part.split("</string>").next())
        .map(|raw| {
            raw.replace("&lt;", "<")
                .replace("&gt;", ">")
                .replace("&quot;", "\"")
                .replace("&apos;", "'")
                .replace("&amp;", "&")
        })
        .collect::<Vec<_>>();
    (!args.is_empty()).then_some(args)
}

/// The interpreter the registered agents run (the first plist that names
/// one), so a stop works even when the current mode cannot be resolved.
pub fn registered_program(panel: &Panel) -> Option<PathBuf> {
    PROCESSES.iter().find_map(|name| {
        panel
            .host
            .read(&plist_path(&panel.home, name))
            .and_then(|text| plist_program_arguments(&text))
            .and_then(|args| args.into_iter().next())
            .map(PathBuf::from)
    })
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
#[serde(tag = "state", rename_all = "snake_case")]
pub enum DockerState {
    NotInstalled,
    NotRunning { docker: PathBuf },
    Running { docker: PathBuf },
}

#[derive(Clone, Debug, PartialEq, Serialize)]
pub struct PostgresHelp {
    pub docker: DockerState,
    pub compose_file: Option<PathBuf>,
    pub compose_exists: bool,
    /// `.env` next to compose.yaml (WEAVER_POSTGRES_PASSWORD).
    pub env_exists: bool,
    /// What to run by hand, from the compose file's directory.
    pub command: String,
}

/// What the panel shows for the server as a whole.
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Overall {
    /// No agent registered: stopped by the user (or never started).
    Stopped,
    /// None of the three agents, but the old `weaver run` agent is there.
    Legacy,
    /// No configuration file and no agent: nothing to start yet.
    ConfigMissing,
    Running,
    /// Agents are loaded but the configuration is invalid: each process
    /// waits (exit 78 hold) and retries about every ten minutes.
    ConfigHold,
    ConfigInvalid,
    /// Agents are loaded but cannot open the database (missing,
    /// unmigrated, or old SQLite state not imported).
    DatabaseBlocked,
    /// Some agents are registered and others are not, or one is not running.
    Partial,
}

#[derive(Clone, Debug, PartialEq, Serialize)]
pub struct Snapshot {
    pub overall: Overall,
    /// The resolved mode, or why development mode could not be resolved.
    pub mode: Option<ServerMode>,
    pub mode_error: Option<String>,
    pub config_file: PathBuf,
    pub config: ConfigState,
    pub processes: Vec<ProcessView>,
    pub legacy: Option<LegacyAgent>,
    /// The interpreter in the registered plists, and whether it differs from
    /// what a restart would register now (the app moved or the mode changed).
    pub registered_program: Option<PathBuf>,
    pub program_mismatch: bool,
    /// The interpreter a start or restart would register.
    pub current_program: Option<PathBuf>,
    /// Why this app copy must not be registered (see [`temporary_location`]).
    pub location_problem: Option<String>,
    pub status: ServerStatus,
    pub postgres: Option<PostgresHelp>,
    pub log_root: Option<PathBuf>,
    /// `[llm] api_key_file`, for the key instructions.
    pub llm_key_file: Option<PathBuf>,
}

pub fn process_views(panel: &Panel, log_root: Option<&Path>) -> Vec<ProcessView> {
    PROCESSES
        .iter()
        .map(|name| {
            let label = label_of(name);
            let target = format!("gui/{}/{label}", panel.uid);
            let out = panel
                .run(&Cmd::new(LAUNCHCTL, &["print", &target]).timeout(Duration::from_secs(10)))
                .unwrap_or_default();
            let registered = panel.host.exists(&plist_path(&panel.home, name));
            let mut view = parse_launchctl_print(name, &label, registered, &out);
            let failing = !view.running || view.last_exit_code.is_some_and(|c| c != 0);
            if view.loaded && failing {
                view.err_tail = log_root
                    .and_then(|root| log_tail(root, &format!("launchd-{name}.err.log"), 5).ok())
                    .filter(|t| !t.trim().is_empty());
            }
            view
        })
        .collect()
}

pub fn check_config(panel: &Panel) -> ConfigState {
    if !panel.config.exists() {
        return ConfigState::Missing {
            plan: FirstConfig::plan(&panel.home, &panel.config),
        };
    }
    let text = std::fs::read_to_string(&panel.config).ok();
    let cmd = match panel.with_config(&["config", "check", "--check-llm", "--json"]) {
        Ok(cmd) => cmd,
        Err(message) => return ConfigState::Unknown { message },
    };
    match panel.run(&cmd) {
        Ok(out) => parse_config_check(&out, text.as_deref()),
        Err(message) => ConfigState::Unknown { message },
    }
}

pub fn server_status(panel: &Panel) -> ServerStatus {
    match panel
        .with_config(&["status"])
        .and_then(|cmd| panel.run(&cmd))
    {
        Ok(out) => parse_status(&out),
        Err(message) => ServerStatus {
            database: DatabaseState::Unknown { message },
            report: None,
        },
    }
}

fn find_docker(host: &dyn Host) -> Option<PathBuf> {
    docker_candidates().into_iter().find(|p| host.exists(p))
}

pub fn postgres_help(panel: &Panel) -> PostgresHelp {
    let docker = match find_docker(panel.host) {
        None => DockerState::NotInstalled,
        Some(docker) => {
            let mut info = Cmd::new(&docker, &["info", "--format", "{{.ServerVersion}}"])
                .timeout(Duration::from_secs(15));
            info.env.push(("PATH".into(), TOOL_PATH.into()));
            match panel.run(&info) {
                Ok(out) if out.ok() => DockerState::Running { docker },
                _ => DockerState::NotRunning { docker },
            }
        }
    };
    let compose = panel.compose.clone();
    let compose_exists = compose.as_deref().is_some_and(|c| panel.host.exists(c));
    let env_exists = compose
        .as_deref()
        .and_then(Path::parent)
        .is_some_and(|d| panel.host.exists(&d.join(".env")));
    let command = match &compose {
        Some(c) => format!(
            "cd {} && docker compose up -d postgres",
            shell_quote(&c.parent().unwrap_or(Path::new("/")).to_string_lossy())
        ),
        None => "cd <weaver 레포> && docker compose up -d postgres".to_string(),
    };
    PostgresHelp {
        docker,
        compose_file: compose,
        compose_exists,
        env_exists,
        command,
    }
}

pub fn shell_quote(s: &str) -> String {
    if !s.is_empty()
        && s.chars()
            .all(|c| c.is_ascii_alphanumeric() || "/._-".contains(c))
    {
        s.to_string()
    } else {
        format!("'{}'", s.replace('\'', "'\\''"))
    }
}

pub fn overall(
    config: &ConfigState,
    database: &DatabaseState,
    processes: &[ProcessView],
    legacy: Option<&LegacyAgent>,
) -> Overall {
    let loaded = processes.iter().filter(|p| p.loaded).count();
    let known = processes
        .iter()
        .filter(|p| p.loaded || p.registered)
        .count();
    if known == 0 {
        return match config {
            _ if legacy.is_some() => Overall::Legacy,
            ConfigState::Missing { .. } => Overall::ConfigMissing,
            ConfigState::Invalid { .. } => Overall::ConfigInvalid,
            _ => Overall::Stopped,
        };
    }
    if loaded > 0
        && matches!(
            config,
            ConfigState::Invalid { .. } | ConfigState::Missing { .. }
        )
    {
        return Overall::ConfigHold;
    }
    if loaded > 0
        && matches!(
            database,
            DatabaseState::NotConfigured
                | DatabaseState::Unavailable { .. }
                | DatabaseState::MigrationNeeded
                | DatabaseState::SchemaMismatch
                | DatabaseState::LegacyUnimported { .. }
        )
    {
        return Overall::DatabaseBlocked;
    }
    if processes.iter().all(|p| p.running) {
        Overall::Running
    } else {
        Overall::Partial
    }
}

pub fn snapshot(panel: &Panel) -> Snapshot {
    let config = check_config(panel);
    let config_text = std::fs::read_to_string(&panel.config).ok();
    let log_root = config_text
        .as_deref()
        .and_then(|text| config_path_value(text, None, "log_root", &panel.config, &panel.home));
    let llm_key_file = config_text.as_deref().and_then(|text| {
        config_path_value(
            text,
            Some("llm"),
            "api_key_file",
            &panel.config,
            &panel.home,
        )
    });
    let processes = process_views(panel, log_root.as_deref());
    let legacy = legacy_agent(panel);
    let status = match config {
        ConfigState::Valid { .. } => server_status(panel),
        _ => ServerStatus {
            database: DatabaseState::Unchecked,
            report: None,
        },
    };
    let postgres =
        matches!(status.database, DatabaseState::Unavailable { .. }).then(|| postgres_help(panel));
    let registered_program = registered_program(panel);
    let mode = panel.mode.as_ref().ok();
    let program_mismatch = match (mode, &registered_program) {
        (Some(mode), Some(program)) => !mode.runs(program),
        _ => false,
    };
    let location_problem = match mode {
        Some(ServerMode::Frozen { exe }) => temporary_location(exe).map(str::to_string),
        _ => None,
    };
    Snapshot {
        overall: overall(&config, &status.database, &processes, legacy.as_ref()),
        mode: mode.cloned(),
        mode_error: panel.mode.as_ref().err().cloned(),
        config_file: panel.config.clone(),
        config,
        processes,
        legacy,
        registered_program,
        program_mismatch,
        current_program: mode.map(ServerMode::program_display),
        location_problem,
        status,
        postgres,
        log_root,
        llm_key_file,
    }
}

// ----------------------------------------------------------------- actions

/// Register and start the three agents: create missing data folders, then
/// let the server write and bootstrap its plists. Also the restart: the
/// server's install boots out a loaded agent before bootstrapping it again.
///
/// The server's install also stops and deletes the old `weaver run` agent,
/// which may be a live server with another configuration, so while that
/// agent exists nothing runs unless `replace_legacy` (the user confirmed).
/// A frozen app in a disk image or translocated is refused: the plists
/// would name a binary that disappears.
pub fn start(panel: &Panel, replace_legacy: bool) -> Result<String, String> {
    let mode = panel.mode()?;
    if let ServerMode::Frozen { exe } = mode {
        if let Some(problem) = temporary_location(exe) {
            return Err(format!(
                "{problem}. 이 경로로 등록하면 앱을 닫는 순간 서버 실행 파일이 사라집니다. \
                 Weaver.app을 /Applications(또는 ~/Applications)로 옮긴 뒤 거기서 열고 다시 누르세요.\n{}",
                exe.display()
            ));
        }
    }
    if !replace_legacy {
        if let Some(legacy) = legacy_agent(panel) {
            return Err(format!(
                "옛 `weaver run` LaunchAgent({})가 있어 시작하지 않았습니다. 시작하면 서버가 그 agent를 \
                 중지하고 지웁니다{}. 패널의 “옛 agent를 내리고 새로 시작”으로 확인하세요.",
                legacy.plist.display(),
                legacy
                    .config
                    .map(|c| format!(" (그 agent의 설정: {c})"))
                    .unwrap_or_default()
            ));
        }
    }
    let check =
        panel.run(&panel.with_config(&["config", "check", "--init-directories", "--json"])?)?;
    if !check.ok() {
        return Err(match parse_config_check(&check, None) {
            ConfigState::Invalid { field, reason } => {
                format!("설정 오류로 시작하지 않았습니다: {field}: {reason}")
            }
            _ => format!("설정을 확인하지 못했습니다:\n{}", check.text()),
        });
    }
    let out = panel.run(
        &panel
            .with_config(&["install-agent"])?
            .timeout(AGENT_TIMEOUT),
    )?;
    if out.ok() {
        Ok(out.text())
    } else {
        Err(format!("서버를 등록하지 못했습니다:\n{}", out.text()))
    }
}

pub fn restart(panel: &Panel, replace_legacy: bool) -> Result<String, String> {
    start(panel, replace_legacy)
}

const STOP_ARGS: [&str; 7] = [
    "uninstall-agent",
    "--process",
    "api",
    "--process",
    "worker",
    "--process",
    "scheduler",
];

/// The stop command: the current mode's, else the interpreter the plists
/// name (`<python> -m weaver.app`, which the frozen binary also accepts), so
/// a broken development setting never keeps a running server from stopping.
pub fn stop_command(panel: &Panel) -> Result<Cmd, String> {
    if let Ok(mode) = &panel.mode {
        return Ok(mode.command(&STOP_ARGS));
    }
    let program = registered_program(panel)
        .filter(|p| panel.host.exists(p))
        .ok_or_else(|| {
            let manual = PROCESSES
                .iter()
                .map(|name| {
                    format!(
                        "launchctl bootout gui/{}/{} && rm {}",
                        panel.uid,
                        label_of(name),
                        shell_quote(&plist_path(&panel.home, name).to_string_lossy())
                    )
                })
                .collect::<Vec<_>>()
                .join("\n");
            format!(
                "{}\n등록된 서버 실행 파일도 찾지 못해 중지 명령을 실행할 수 없습니다. 터미널에서 직접 실행하세요:\n{manual}",
                panel.mode().err().unwrap_or_default()
            )
        })?;
    let mut args = vec!["-m", "weaver.app"];
    args.extend(STOP_ARGS);
    let mut cmd = Cmd::new(program, &args);
    cmd.clean_env = true;
    cmd.env.push(("PATH".into(), LAUNCHD_PATH.into()));
    Ok(cmd)
}

/// Stop: boot out and remove the three agents, so nothing starts again at
/// login or reboot until the user presses start. Logs and data are kept.
/// The old `weaver run` agent is left alone.
pub fn stop(panel: &Panel) -> Result<String, String> {
    let out = panel.run(&stop_command(panel)?.timeout(AGENT_TIMEOUT))?;
    if out.ok() {
        Ok(out.text())
    } else {
        Err(format!("서버를 중지하지 못했습니다:\n{}", out.text()))
    }
}

pub fn migrate(panel: &Panel) -> Result<String, String> {
    let out = panel.run(
        &panel
            .with_config(&["db", "migrate"])?
            .timeout(MIGRATE_TIMEOUT),
    )?;
    if out.ok() {
        Ok(out.text())
    } else {
        Err(format!("마이그레이션에 실패했습니다:\n{}", out.text()))
    }
}

/// `docker compose -f <compose> up -d postgres`, only when Docker runs and
/// the compose file and its `.env` exist; otherwise the guidance.
pub fn start_postgres(panel: &Panel) -> Result<String, String> {
    let help = postgres_help(panel);
    let docker = match &help.docker {
        DockerState::Running { docker } => docker.clone(),
        DockerState::NotRunning { .. } => {
            return Err("Docker가 실행 중이 아닙니다. Docker Desktop을 연 뒤 다시 누르세요.".into())
        }
        DockerState::NotInstalled => {
            return Err(format!(
                "Docker를 찾지 못했습니다. PostgreSQL 17을 직접 띄우거나 Docker를 설치한 뒤 실행하세요: {}",
                help.command
            ))
        }
    };
    let compose = match (&help.compose_file, help.compose_exists) {
        (Some(c), true) => c.clone(),
        _ => {
            return Err(
                "compose.yaml 위치를 모릅니다. desktop.json의 compose_file(또는 dev_repo)을 설정하세요."
                    .into(),
            )
        }
    };
    let dir = compose.parent().unwrap_or(Path::new("/")).to_path_buf();
    if !help.env_exists {
        return Err(format!(
            "{}가 없습니다. .env.example을 복사해 WEAVER_POSTGRES_PASSWORD를 정하세요.",
            dir.join(".env").display()
        ));
    }
    let compose_arg = compose.to_string_lossy().into_owned();
    let mut cmd = Cmd::new(
        docker,
        &["compose", "-f", &compose_arg, "up", "-d", "postgres"],
    )
    .timeout(COMPOSE_TIMEOUT);
    cmd.cwd = Some(dir);
    cmd.env.push(("PATH".into(), TOOL_PATH.into()));
    let out = panel.run(&cmd)?;
    if out.ok() {
        Ok(out.text())
    } else {
        Err(format!("PostgreSQL을 띄우지 못했습니다:\n{}", out.text()))
    }
}

/// Closing the panel (or quitting the app) leaves the server alone: the
/// agents belong to launchd. Returns the commands run, which is none.
pub fn on_app_exit(_panel: &Panel) -> Vec<Cmd> {
    Vec::new()
}

// -------------------------------------------------------------------- logs

pub const LOG_FILES: [&str; 6] = [
    "weaver-api.log",
    "weaver-worker.log",
    "weaver-scheduler.log",
    "launchd-api.err.log",
    "launchd-worker.err.log",
    "launchd-scheduler.err.log",
];

/// `log_root = "..."` from config.toml's top level (before the first table).
pub fn log_root_from_config(text: &str, config_file: &Path, home: &Path) -> Option<PathBuf> {
    config_path_value(text, None, "log_root", config_file, home)
}

/// A string path `key` in `table` (None: the top level) of config.toml;
/// `~/` expands to home and a relative path is relative to the file, as the
/// server resolves it.
pub fn config_path_value(
    text: &str,
    table: Option<&str>,
    key: &str,
    config_file: &Path,
    home: &Path,
) -> Option<PathBuf> {
    let mut current: Option<String> = None;
    for line in text.lines() {
        let line = line.trim();
        if let Some(header) = line.strip_prefix('[') {
            current = Some(header.trim_end_matches(']').trim().to_string());
            continue;
        }
        if current.as_deref() != table {
            continue;
        }
        let Some(rest) = line.strip_prefix(key) else {
            continue;
        };
        let Some(value) = rest.trim_start().strip_prefix('=') else {
            continue;
        };
        let value = value.trim();
        let raw = if let Some(inner) = value.strip_prefix('"') {
            unescape_basic(inner.split_once('"').map(|(v, _)| v).unwrap_or(inner))
        } else if let Some(inner) = value.strip_prefix('\'') {
            inner
                .split_once('\'')
                .map(|(v, _)| v)
                .unwrap_or(inner)
                .to_string()
        } else {
            return None;
        };
        let path = match raw.strip_prefix("~/") {
            Some(tail) => home.join(tail),
            None => PathBuf::from(&raw),
        };
        return Some(if path.is_absolute() {
            path
        } else {
            config_file.parent().unwrap_or(Path::new("/")).join(path)
        });
    }
    None
}

fn unescape_basic(s: &str) -> String {
    s.replace("\\\"", "\"").replace("\\\\", "\\")
}

/// The last `lines` lines of `name` (one of [`LOG_FILES`]) under log_root,
/// reading at most the final 256 KiB.
pub fn log_tail(log_root: &Path, name: &str, lines: usize) -> Result<String, String> {
    if !LOG_FILES.contains(&name) {
        return Err("알 수 없는 로그 파일입니다.".into());
    }
    let path = log_root.join(name);
    let mut file = std::fs::File::open(&path)
        .map_err(|_| format!("{}이(가) 아직 없습니다.", path.display()))?;
    const WINDOW: u64 = 256 * 1024;
    let len = file.metadata().map(|m| m.len()).unwrap_or(0);
    let start = len.saturating_sub(WINDOW);
    file.seek(SeekFrom::Start(start))
        .map_err(|e| e.to_string())?;
    let mut bytes = Vec::new();
    file.read_to_end(&mut bytes).map_err(|e| e.to_string())?;
    let text = String::from_utf8_lossy(&bytes);
    let mut all: Vec<&str> = text.lines().collect();
    if start > 0 && !all.is_empty() {
        all.remove(0); // a partial first line
    }
    let from = all.len().saturating_sub(lines);
    Ok(all[from..].join("\n"))
}

#[cfg(test)]
mod tests;
