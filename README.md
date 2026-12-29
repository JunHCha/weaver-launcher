# Weaver Launcher

갤럭시 폴드용 안드로이드 홈 화면 앱입니다. 종이색 바탕, 잉크색 가는 선, 주황 하나만 씁니다.

- **접힌 화면**: 아래에서부터 스위치 바, Search apps, 앱 목록. 오른쪽 가장자리 글자를 문질러 목록을 넘깁니다.
- **스위치 바**: 다섯 칸이 붙은 바에 칸마다 앱 세 개(위로 밀기, 탭, 아래로 밀기)를 올립니다. 손가락을 대면 앱 이름이 보이고 떼면 열립니다.
- **펼친 화면**: 왼쪽에 월간 캘린더, 오른쪽에 접힌 화면과 같은 앱 화면. 일정은 런처 안에서 추가, 수정, 삭제합니다.

화면별 동작, 권한, 글꼴 라이선스는 [launcher/README.md](launcher/README.md)에 있습니다.

## 빌드

JDK 21과 Android SDK(`platforms;android-36`)가 필요합니다.

```sh
cd launcher
./gradlew assembleDebug lint testDebugUnitTest
adb install -r app/build/outputs/apk/debug/app-debug.apk
```

설치 후 앱을 열어 시계 아래의 Set as home을 누르면 기본 홈 앱으로 지정할 수 있습니다.

## 이전 코드

이 저장소는 원래 Weaver(서버, 웹 화면, 데스크톱 패널, 폰 앱)였습니다. 그 코드는 main에서 지웠고, 지우기 직전 상태는 `legacy` 브랜치에 그대로 있습니다.
