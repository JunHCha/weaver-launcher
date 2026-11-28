# 폴드 UI 충돌 조정본 v4

시안: `fold-adjusted-v4.html` (단독으로 열림, 외부 호출 없음). 캡처: `fold-adjusted-v4-folded-412.png`, `fold-adjusted-v4-expanded-900.png`.
HTML 안의 토큰과 폰트는 `embed_assets.py`가 `design/tokens.json` 생성물(web/src/styles/tokens.css)과 `web/node_modules`의 `@fontsource/ibm-plex-sans-kr`에서 주입합니다.
상태: 사용자 승인 대기. 구현(Compose/WebView)은 승인 후 2차 웨이브.

## 반영한 결정
- 2: 3탭(지금·영역·로그), 홍화는 시간 실(문서의 주의할 이력 줄)에만. 묶음·위계·시간 열·선택 표현 통합.
- 3: IBM Plex Sans KR 로컬 내장.
- 4: 승인은 질문·캘린더 미리보기·승인/거절을 한 화면에 두고 원문은 접어 둠. 위험한 건(`risk`)만 승인 때 한 번 더 확인. 스와이프 거절은 헤더 안내 문구, 행 오른쪽 `‹‹`, 첫 행의 한 번 밀림 시연, 거절 후 되돌리기 토스트, 검토 화면의 거절 버튼(제스처 대안).
- 5: 펼침은 폭 600 이상(토큰 `layout.expandMin`). 목록 280~360(`listMin/listMax`), 문서 최소 320(`docMin`). 두 칸까지만. 문서 폭이 700 이상일 때만 문서 안에서 근거·검토 원문을 나란히 놓음(칸 추가 아님).

## 충돌 결정표 (ui-mockup-gap 보고서 "시안과 토큰 충돌표")
| 항목 | v3 시안 | 기존 토큰 | 택한 것 | 이유 |
|---|---|---|---|---|
| surface | #FFFFFF | #FBFBF9 | 토큰 | web과 공유되는 원천. 차이가 작고 카드 구분은 line으로 충분 |
| ink / muted / line | #1F2328 / #6B7078 / #DADDD6 | #1D2330 / #646A73 / #D9DCD5 | 토큰 | 같은 이유. 토큰 muted가 더 진해 작은 글자 대비에 유리 |
| 요청·결정·일정·기록 | 치자#C9962B 쪽#22346E 쑥(기록)#5E7D4F 먹(일정)#4A4E55 | 치자#B8860B 쪽#4A64A8 쑥(일정)#5B7A43 먹(기록)#5E6168 | 토큰 | 시안은 일정=먹, 기록=쑥으로 매핑이 뒤바뀌어 있고 결정 남색이 선택·강조색(#22346E)과 같아 구분 불가. 시안 HTML의 마커를 토큰 매핑으로 교체 |
| '오늘' 홍화 | 홍화 | 홍화는 시간 실 전용 | 쪽(indigo) 굵게 | SPEC 원칙. 오늘·내일·D-n은 모두 같은 처리 |
| 카드 모서리 | 10/12px | card 6 | row 10, group 12 신규, card 6 유지 | 기존 값을 바꾸지 않아 web·Android 기존 화면이 변하지 않음 |
| 한국어 폰트 | IBM Plex Sans KR | 토큰에 이름만 있고 Android는 SansSerif 고정 | Plex 채택 | 결정 3. Android 적용은 2차(아래 라이선스 메모) |
| 본문·헤드라인 | 14/600, 13, 11.5 | tiny 11, small 12, dense 13, body 15 | `size.title`=14 신규, 보조는 12, 11.5 폐기 | 기존 눈금에 합침 |
| 선택 표현 | 왼쪽 3px 쪽 막대 + 연한 회색 | selected = 쪽 8% | 막대 + selected 토큰 | 기존 토큰 재사용 |
| 탭 | 4탭(사람·Wiki) | 3탭 | 3탭 | SPEC 우선 |
| 터치 영역 | 체크 16px, 작은 pill | 48dp 기준 | 그림 20px, 터치 48px 분리. 칩은 36px(보조 필터) | 보고서 권고. 상태 표시는 비상호작용이면 48 강제 안 함 |
| 정보 계약(시간 열·종류) | 있음 | ResultCard에 없음 | 시안엔 표시, 계약 확장은 승인 후 | 보고서 "먼저 시각 승인 후 계약 확장" |

결정 1~5로 정할 수 없던 항목은 없었습니다(칩 높이 36 등 세부 수치는 승인 때 조정 가능).

## 토큰 변경 (모두 추가, 기존 값 불변)
`typography.size.title`=14, `radius.row`=10, `radius.group`=12, `layout.touchMin`=48, `expandMin`=600, `listMin`=280, `listMax`=360, `docMin`=320.
생성물: `web/src/styles/tokens.css`, `android/.../ui/WeaverTokens.kt`.

## IBM Plex Sans KR 사용권
- 라이선스: SIL Open Font License 1.1 (Copyright 2018 IBM Corp.). 패키지 `@fontsource/ibm-plex-sans-kr` 5.3.0도 OFL-1.1.
- Reserved Font Name: 저작권 고지에 지정된 이름이 없음. 서브셋 woff2 변환본을 그대로 이름을 유지해 써도 3항(RFN 제한)에 걸리지 않음.
- 내장·재배포: 허용(번들링 가능). 조건은 (1) 사본마다 저작권 고지와 OFL 전문 동봉, (2) 폰트 단독 판매 금지, (3) 수정본에 저작자 이름으로 보증·홍보 금지. 이 시안에는 `OFL-IBM-Plex-Sans-KR.txt`를 같이 둠.
- APK 내장 시 필요: 라이선스 파일을 앱 안에(assets 또는 오픈소스 고지 화면) 두는 것. 앱 이름은 제한 없음.
- 기술 메모(2차 웨이브): Android `res/font`는 woff2를 쓸 수 없고 ttf/otf가 필요. fontsource에는 ttf가 없으므로 IBM/Google Fonts 배포본 ttf를 받아 가변 서브셋을 만들지 정해야 함. 전체 KR 폰트는 크므로 APK 크기(웨이트별 수 MB)를 보고 400/600 두 웨이트만 쓰는 방안을 권장. WebView 방식(b1)이면 woff2 서브셋을 그대로 쓸 수 있음.
- 사용권상 막히는 점이나 애매한 점은 없음.
