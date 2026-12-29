# Development

This repository holds one thing: `launcher/`, the Weaver home screen app. It is made for and checked
on the Galaxy Z Fold8; layouts are chosen by screen size, not by model.

## Launcher

`launcher/` is a standalone Gradle project. Requires JDK 21 and an Android SDK with
`platforms;android-36` (set `ANDROID_HOME` or `launcher/local.properties`). Run from `launcher/`:

```sh
./gradlew assembleDebug lint testDebugUnitTest
```

List, switch, calendar and notification rules are plain Kotlin (`apps/AppModel.kt`, `dock/Dock.kt`,
`calendar/CalendarModel.kt`, `notices/NoticeModel.kt`) with JVM tests. `ui/LauncherScreenTest` renders
the real screens under Robolectric with fake sources; add `-Dweaver.screenshotDir=<dir>` to save a PNG
of each screen. Tests must not read the real app list, calendar or notifications. The launcher only
counts notifications: never keep or log what they say.

The pictures in the root README are screens from `ui/ReadmeShotsTest` set into a drawn phone by
`launcher/images/mockup.js` (commands in `launcher/README.md`). Renew them when a pictured screen
changes. The root README is the front page: one line, the pictures and the download link. Features
and behaviour belong in `launcher/README.md`. The pictures show made-up data only: never commit a capture from a real phone, and do not use the
maker's product pictures.

The UI text is English. The app asks for no network permission; keep it that way unless a feature
is decided that needs one. It has no release signing config; never commit keys, passwords or their
copies. Releases are made by hand, with an APK signed outside the build (steps in
`launcher/README.md`); there is no release pipeline.

Keep the adaptive icon in `res/mipmap-anydpi-v26`: moving it to `mipmap-anydpi`, as lint suggests,
breaks resource processing.

## CI

PR validation relies on the worker passing the local checks above before opening a PR.
`.github/workflows/ci.yml` runs `./gradlew --no-daemon lint testDebugUnitTest assembleDebug` in
`launcher/` on manual `workflow_dispatch` or a release tag push matching `v*`. PRs, branch pushes
(including main) and schedules do not trigger CI.
Pin new actions to a full commit SHA with the tag in a comment; CI uses no secrets.
