# ThinQ 늘봄: 재가 치매 돌봄 서비스

> 보호자가 식사·복약을 반복해서 확인하는 부담을 줄이도록, 행동을 감지해 안내하고 필요할 때 알려 주는 서비스

<p align="center">
  <img src="docs/images/10.png" width="230" alt="돌봄 메인 화면">
  <img src="docs/images/12.png" width="230" alt="긴급 알림과 대응 이력">
  <img src="docs/images/13.png" width="230" alt="데일리 안심 리포트">
</p>

| 기간 | 팀 | 결과 |
|---|---|---|
| 2026.09 ~ 10 | 5인 | LG DX School 최종 프로젝트 **대상** |

**담당:** Wi-Fi CSI·도어센서, 행동 모델, 예약 알림, 재생 확인, 백엔드·DB, 프론트 연동, 배포

※ 프론트 화면과 음성 모듈의 기반은 팀원이 만들었고, 그 위에 API 연동과 알림·재생 확인 기능을 구현했습니다.

---

## 구조

```
ESP32 (CSI · 도어센서) → 센서 게이트웨이 → API · PostgreSQL → 보호자 화면 · 리포트
예약 알림 스케줄러 → 음성 생성(ElevenLabs) → WebSocket Player → 재생 결과 확인
```

## 핵심 구현

| 문제 | 해결 |
|---|---|
| 알림을 저장해도 소리가 나지 않음 | 스케줄러가 알림을 한 번만 선점해 생성·전달하고 실행 상태를 기록 |
| 안내를 보낸 것과 들린 것이 다름 | 재생 완료 응답과 문 닫힘이 모두 있어야 돌봄 완료 |
| CSI 모델만으로는 안내가 불안정 | 문이 7초 이상 열려 있으면 안내하는 보조 규칙 |
| 센서 떨림과 오신호로 중복 기록 | 500ms 디바운싱 + 한 번의 사용을 묶는 정책 (재현 시험 4건 → 1건) |

## 성능과 한계

- 행동 이진 분류(Random Forest): test F1 0.74로 목표 0.85 미달, 세션 단위 정확도 88.9%
- 현장 반복 시험 20회 중 19회 성공
- 중복 방지를 위한 300초 대기는 정상적인 재사용도 막는 한계가 있습니다
- 시연용 프로토타입이며 리포트 데이터는 합성 데이터입니다

## 폴더 안내

| 폴더 | 내용 | 기술 |
|---|---|---|
| `back/src` | CSI 수집·전처리·학습, 실시간 센서 게이트웨이 | Python, scikit-learn |
| `back/api` | 센서 적재 · 가전·돌봄 조회 API | Python, PostgreSQL |
| `back/voice` | 목소리 등록, 예약 알림, 돌봄 안내 | Java 21, Spring Boot, ElevenLabs |
| `back/anger` | 음성 분석, Player 재생 명령과 상태 확인 | Node.js, WebSocket |
| `daily_report` | 규칙으로 사실을 계산하고 LLM은 요약 문장만 작성 | FastAPI, OpenAI |
| `frontend`, `back/local_frontend` | 사용자 화면과 API 연결 | React, Vite |
| `firmware` | Espressif [esp-csi](https://github.com/espressif/esp-csi)에서 수정한 부분 | ESP-IDF |

센서 실행 방법은 [back/SENSOR_GATEWAY_LOCAL.md](back/SENSOR_GATEWAY_LOCAL.md)에 있습니다. 원본 CSI 데이터와 학습한 모델 파일은 포함하지 않았습니다.

## 장비 없이 테스트

센서 적재와 냉장고 상태 로직은 ESP32 없이 확인할 수 있습니다.

```bash
PYTHONPATH=.:back/src python -m unittest back.tests.test_sensor_care_pipeline back.tests.test_sensor_ingest_api tests.test_fridge_behavior_state_machine tests.test_local_sensor_gateway
```
