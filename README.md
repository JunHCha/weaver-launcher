![펼친 화면과 접은 화면의 Weaver Launcher](launcher/images/hero.jpg)

# Weaver Launcher

안드로이드 홈 화면 앱입니다. 종이색 바탕에 가는 선, 색은 주황 하나만 씁니다. 아이콘 격자 대신 글자로 된 앱 목록과 스위치 다섯 개, 그리고 큰 캘린더가 있습니다.

> **Galaxy Z Fold8 권장.** 폴드8의 두 화면에 맞춰 만들고 확인했습니다. 화면 크기를 보고 배치를 고르므로 다른 폴드나 일반 폰(Android 8.0 이상)에도 설치되지만, 실제 기기로 확인하지는 않았습니다.

## 화면

### 접으면 앱, 펼치면 캘린더

접은 화면에는 시계와 앱 목록이, 펼친 화면에는 월간 캘린더와 앱 목록이 나란히 나옵니다. 돌리면 배치가 바뀝니다. 펼친 채 세우면 위에 캘린더, 아래에 앱이 오고, 접은 채 눕히면 탁상 캘린더가 됩니다.

![펼쳐서 세운 화면과 접어서 눕힌 탁상 캘린더 화면](launcher/images/turned.jpg)

### 앱을 여는 세 가지 방법

- **가장자리 문지르기**: 오른쪽 글자를 위아래로 문지르면 목록이 그 글자까지 달려갑니다. A~Z와 ㄱ~ㅎ을 모두 다룹니다.
- **로커 스위치**: 다섯 칸마다 앱 세 개를 올립니다. 탭, 위로 밀기, 아래로 밀기로 엽니다.
- **검색**: Search apps에 몇 글자만 치면 됩니다.

![글자 문지르기, 스위치 밀기, 에어팟 배터리](launcher/images/details.jpg)

시계 옆 작은 원 세 개는 에어팟의 왼쪽, 오른쪽, 케이스 배터리입니다. 폰과 페어링한 에어팟이 가까이 있으면 나옵니다(Android 12 이상).

### 캘린더 안에서 바로 고치기

폰의 캘린더를 그대로 읽고 씁니다. 날짜를 누르면 새 일정, 일정을 누르면 수정입니다. 옆으로 밀면 달이 넘어가고, 캘린더마다 색이 다릅니다.

![펼친 화면에서 일정을 고치는 모습](launcher/images/calendar.jpg)

### 다크 모드

![다크 모드의 펼친 화면과 접은 화면](launcher/images/night.jpg)

그림 속 기기는 직접 그린 목업이고, 앱과 일정은 예시입니다.

## 개인 정보

인터넷 권한이 없습니다. 일정, 앱 목록, 배터리 정보는 폰 밖으로 나가지 않습니다. 캘린더와 근처 기기 권한은 각각 캘린더와 에어팟 배터리에만 쓰고, 거절해도 나머지는 그대로 쓸 수 있습니다.

## 설치

아직 배포용 파일이 없어 직접 빌드합니다. JDK 21과 Android SDK(`platforms;android-36`)가 필요합니다.

```sh
cd launcher
./gradlew assembleDebug
adb install -r app/build/outputs/apk/debug/app-debug.apk
```

설치 후 앱을 열어 시계 아래의 Set as home을 누르면 기본 홈 앱으로 지정할 수 있습니다.

화면별 자세한 동작, 권한, 바탕화면은 [launcher/README.md](launcher/README.md)에 있습니다.

## 개발

```sh
cd launcher
./gradlew assembleDebug lint testDebugUnitTest
```

같은 검사를 GitHub Actions에서 수동 실행하거나 `v*` 태그를 올릴 때 돌립니다. 작업 규칙은 [AGENTS.md](AGENTS.md)에 있습니다.

글꼴은 [Inter](launcher/licenses/OFL-Inter.txt)와 [Space Grotesk](launcher/licenses/OFL-SpaceGrotesk.txt)입니다(SIL Open Font License).

<sub>Galaxy와 Galaxy Z Fold는 삼성전자의, AirPods는 Apple의 상표입니다. 이 프로젝트는 두 회사와 관련이 없습니다. 이 저장소에 있던 예전 Weaver 코드는 `legacy` 브랜치에 있습니다.</sub>
