# Weaver Launcher

Galaxy Z Fold8에 맞춰 만든 안드로이드 홈 화면 앱입니다. 소개와 그림은 [저장소 README](../README.md)에 있고, 여기에는 설치, 화면별 자세한 동작, 빌드 방법을 적습니다.
이 폴더 하나가 독립된 Gradle 프로젝트입니다.

## 설치

폰에서 [최신 릴리스](https://github.com/JunHCha/weaver-launcher/releases/latest)의 APK를 내려받아 열고, 앱에서 시계 아래의 Set as home을 누릅니다. 자동 업데이트는 없습니다. 새 버전을 받아 덮어 설치하면 설정이 유지됩니다.

## 되는 기기

- Android 8.0(API 26) 이상에 설치됩니다. 에어팟 배터리는 Android 12 이상에서만 나옵니다.
- 기종이 아니라 화면 크기로 배치를 고릅니다. 일반 폰에서는 폴드의 접은 화면과 같은 배치가 나옵니다.
- 실제 기기로 확인한 것은 Galaxy Z Fold8뿐입니다. 다른 크기는 테스트에서 화면을 그려 깨지지 않는 것까지만 봤습니다.

## 화면

- 접힌 화면(커버): 아래에서부터 Search apps, 스위치 바, 앱 목록. 스위치는 위아래로 밀기 때문에 시스템 홈 제스처와 겹치지 않게 검색창 위에 둡니다.
- 접은 채 가로로 돌린 화면: 왼쪽에 월간 캘린더, 오른쪽에 큰 시계와 스위치 바만 나옵니다. 책상에 세워 두는 탁상 캘린더입니다. 앱 목록과 Search apps는 없습니다.
- 펼친 화면: 왼쪽에 월간 캘린더, 오른쪽에 커버와 같은 앱 화면.
- 펼친 채 세로로 돌린 화면: 위에 월간 캘린더, 아래에 앱 화면. 아래쪽은 왼쪽에 시계, 스위치 바, Search apps가, 오른쪽에 앱 목록이 놓입니다. 검색하는 동안에는 캘린더가 접힙니다.
- 어느 화면인지는 가로세로 크기로 정합니다(`ui/HomeLayout.kt`).
- 시와 분은 큰 숫자로, 초는 옆에 작은 카드가 넘어가는 모양으로 나옵니다. 런처가 보일 때만 움직입니다.

### 앱 목록

- RECENT(런처에서 최근에 연 앱 5개, 스위치에 올린 앱은 제외) 다음에 A~Z, ㄱ~ㅎ, # 순서로 모든 앱이 나옵니다.
- 오른쪽 가장자리 글자를 위아래로 문지르면 해당 글자까지 목록이 빠르게 스크롤됩니다.
- 글자 줄은 앱 목록과 같은 높이입니다. 글자가 많으면 읽을 수 있는 간격으로 일부만 보이고, 손을 대면 줄이 왼쪽으로 밀려 나오면서 손가락 근처의 글자가 모두 펼쳐집니다.
- 앱을 길게 누르면 Assign to switch, App info, Uninstall이 나옵니다. 삭제 확인은 시스템 창이 묻습니다.

### 에어팟 배터리

- 이 폰과 페어링한 에어팟을 케이스에서 꺼내거나 케이스를 열면 시계 오른쪽에 왼쪽, 오른쪽, 케이스 잔량이 아이콘을 넣은 원형 차트 세 개로 나옵니다. 돌린 화면 두 가지에서는 날짜 아래에 같은 크기로 모여 있습니다. 에어팟이 Mac 같은 다른 기기에 연결돼 있어도 가까이 있으면 나오고, 30초 동안 신호가 없으면 사라집니다.
- 신호에는 누구 것인지가 없어 가장 가까운 에어팟을 보여 줍니다. 내 에어팟을 안 쓰는 동안 바로 옆 사람의 에어팟이 잠깐 잡힐 수 있습니다.
- 20% 이하는 주황, 충전 중이면 번개 표시가 붙습니다. 케이스 잔량은 이어폰이 케이스 안에 있을 때만 에어팟이 알려 줍니다. 알려 주지 않는 칸은 빈 원으로 남습니다.
- 에어팟이 블루투스로 알리는 값이 10% 단위라 그대로 표시합니다. Apple이 공개한 형식이 아니어서 펌웨어가 바뀌면 안 나올 수 있습니다.
- 홈 화면이 보일 때만 듣습니다. 백그라운드 서비스나 알림은 없습니다.
- 처음에는 그 자리에 빈 원과 Show battery가 나옵니다. 누르면 근처 기기 권한을 한 번 묻습니다. 거절한 뒤 켜려면 앱 정보의 권한에서 허용합니다. Android 12 이상에서만 됩니다.

### 스위치 바

- 다섯 칸이 붙은 바입니다. 칸마다 앱 세 개(위로 밀기, 탭, 아래로 밀기)를 올립니다.
- 손가락을 대면 그 칸의 앱 세 개가 위쪽에 보이고, 떼면 강조된 앱이 열립니다. 옆으로 44dp 넘게 밀면 취소됩니다.
- 처음 실행하면 기본 전화, 메시지, 카메라, 브라우저가 1, 2, 4, 5번 칸의 탭 자리에 올라갑니다.

### 캘린더

- 폰의 캘린더 저장소를 그대로 읽고 씁니다. 삼성 캘린더나 구글 캘린더에 보이는 일정과 같습니다.
- 격자를 왼쪽으로 밀면 다음 달, 오른쪽으로 밀면 이전 달입니다. 편집 카드가 열려 있으면 달은 넘어가지 않습니다.
- 일정 색은 캘린더마다 다릅니다. 폰에서 쓰는 색과 가장 가까운 색을 고르되, 서로 다른 캘린더가 같은 색이 되지 않게 나눕니다(10개까지).
- 날짜 칸을 누르면 새 일정, 일정 바를 누르면 수정 카드가 열립니다. 시작일과 종료일은 카드의 화살표나 격자의 날짜를 눌러 정합니다.
- 새 일정은 종일 일정으로 저장되며, 넣을 캘린더를 고를 수 있습니다(기본값은 마지막에 쓴 캘린더).
- 시간이 있는 일정을 옮기면 시각은 그대로 두고 날짜만 바꿉니다.
- 반복 일정은 제목만 바꿀 수 있습니다. 날짜 변경과 삭제는 캘린더 앱에서 합니다.
- 주황 강조는 런처 안에만 저장되며 캘린더 데이터는 바꾸지 않습니다.

## 빌드와 검사

JDK 21과 Android SDK(`platforms;android-36`)가 필요합니다. `ANDROID_HOME`을 지정하거나 `local.properties`에 `sdk.dir`을 적고, 이 폴더에서 실행합니다.

```sh
./gradlew assembleDebug lint testDebugUnitTest
```

디버그 APK는 `app/build/outputs/apk/debug/app-debug.apk`에 생깁니다. 폰을 연결해 설치합니다.

```sh
adb install -r app/build/outputs/apk/debug/app-debug.apk
```

설치 후 앱을 열어 시계 아래의 Set as home을 누르면 기본 홈 앱으로 지정할 수 있습니다.

화면 테스트는 샘플 앱과 일정으로 실제 화면을 그려 동작을 확인합니다. 아래처럼 실행하면 각 화면을 PNG로도 저장합니다.

```sh
./gradlew testDebugUnitTest -Dweaver.screenshotDir=/tmp/weaver-shots
```

저장소 README의 그림은 예시 앱과 일정으로 그린 화면을 직접 그린 폴드8 목업에 넣은 것입니다. 화면을 고치면 이렇게 다시 만듭니다(Playwright와 Chromium 필요).

```sh
./gradlew testDebugUnitTest --tests '*ReadmeShotsTest*' -Dweaver.screenshotDir=/tmp/weaver-shots
node images/mockup.js /tmp/weaver-shots
```

## 릴리스

자동 배포는 없습니다. 버전을 올릴 때 손으로 만듭니다.

1. `app/build.gradle.kts`의 `versionCode`와 `versionName`을 올려 main에 머지합니다.
2. main에서 `./gradlew lint testDebugUnitTest assembleRelease`를 실행합니다.
3. 저장소 밖에 둔 키로 서명하고 확인합니다. 키가 바뀌면 이미 설치한 사람이 업데이트할 수 없으므로 늘 같은 키를 씁니다.

   ```sh
   KEYS=~/.config/weaver-launcher
   apksigner sign --ks "$KEYS/release.jks" --ks-pass "file:$KEYS/release.pass" \
     --out weaver-launcher-0.1.0.apk app/build/outputs/apk/release/app-release-unsigned.apk
   apksigner verify --print-certs weaver-launcher-0.1.0.apk
   ```

4. `gh release create v0.1.0 weaver-launcher-0.1.0.apk --target main`으로 올립니다. `v*` 태그가 생기면 CI 검사가 한 번 돕니다.

디버그 빌드는 앱 id가 `.debug`로 끝나서 릴리스 앱과 따로 설치됩니다. 서명 키와 비밀번호는 저장소에 넣지 않습니다.

## 바탕화면

`wallpaper/`에 런처와 같은 색의 바탕화면이 있습니다. 최근 앱 화면처럼 시스템이 그리는 곳의 배경을 런처에 맞출 때 씁니다. 커버용과 펼친 화면용이 라이트, 다크로 한 장씩입니다.

## 권한

- `READ_CALENDAR`, `WRITE_CALENDAR`: 캘린더 표시와 일정 편집. 펼친 화면에서 처음 요청합니다.
- `BLUETOOTH_SCAN`, `BLUETOOTH_CONNECT`: 페어링한 에어팟이 있는지 확인하고 배터리 신호를 듣습니다. 위치는 쓰지 않습니다.
- `REQUEST_DELETE_PACKAGES`: 앱 삭제를 시스템 삭제 창으로 넘길 때 필요합니다.

네트워크 권한은 없습니다. 스위치 배정, 실행 기록, 강조한 일정은 기기 안에만 저장합니다.

## 글꼴

Space Grotesk와 Inter를 앱에 포함합니다. 둘 다 SIL Open Font License 1.1이며 전문은 `licenses/`에 있습니다.
