# Local sensor gateway

The local integration uses one serial owner and the existing loopback services:

1. `back.api.sensor_ingest_api` owns the narrow PostgreSQL write surface.
2. `realtime.local_sensor_gateway` alone opens `/dev/cu.usbserial-0001`.
3. `realtime.sensor_gateway_control` sends observation/ACK commands to the
   already running gateway and never imports or opens a serial device.
4. Voice generates an allowlisted phrase and Anger relays it to the single
   READY `/player` WebSocket. HTTP success alone is not a playback ACK.

## Environment

Load the existing PostgreSQL variables from `back/.env.local`, then set these
local-only values without committing their values:

```sh
export SENSOR_INGEST_INTERNAL_TOKEN="$PLAYBACK_INTERNAL_TOKEN"
export SENSOR_INGEST_BASE_URL='http://127.0.0.1:8011'
export SENSOR_INGEST_HOST='127.0.0.1'
export SENSOR_INGEST_PORT='8011'
export SENSOR_GATEWAY_HOST='127.0.0.1'
export SENSOR_GATEWAY_PORT='8012'
export SENSOR_GATEWAY_BASE_URL='http://127.0.0.1:8012'
export SENSOR_GATEWAY_CONTROL_TOKEN="$SENSOR_INGEST_INTERNAL_TOKEN"
export SENSOR_HOUSEHOLD_TYPE='one_person'
export CSI_OBSERVE_SECONDS='5'
export CSI_WARMUP_SECONDS='2'
export CSI_NO_MOVEMENT_RATIO='0.7'
export CSI_MIN_VALID_WINDOWS='3'
export DOOR_OPEN_STABLE_MS='500'
export DOOR_CLOSE_STABLE_MS='1000'
export DOOR_REARM_CLOSED_MS='2000'
export DOOR_EPISODE_COOLDOWN_SECONDS='15'
export SENSOR_DOOR_OPEN_GUIDANCE_SECONDS='7'
export SENSOR_RESPONSE_TIMEOUT_SECONDS='300'
export SENSOR_AUTO_OBSERVE_ON_OPEN='true'
export VOICE_CARE_GUIDANCE_BASE_URL='http://127.0.0.1:8081'
export SENSOR_GUIDANCE_TIMEOUT_SECONDS='165'
export SENSOR_RESPONSE_TIMEOUT_SECONDS='300'
```

`SENSOR_AUTO_OBSERVE_ON_OPEN` defaults to `false`. Voice and Anger must use the
same `PLAYBACK_INTERNAL_TOKEN` (at least 32 characters). Do not print either
token. Keep `ALARM_DELIVERY_ENABLED=false`; the sensor flow calls the care
guidance endpoint directly and does not need the alarm scheduler.

## Replay (no DB write)

```sh
.venv/bin/python back/src/realtime/sensor_gateway_replay.py \
  tests/fixtures/activity/door_noise_039_135ms.jsonl

# The captured 2026-09-30 hardware stream contained long false episodes spread
# over about four minutes.  Use the configurable 300-second demo cooldown for
# this specific device/fixture; the code default remains 15 seconds.
.venv/bin/python back/src/realtime/sensor_gateway_replay.py \
  tests/fixtures/activity/door_actual_long_noise_20260930.jsonl \
  --door-episode-cooldown-seconds 300
```

## Actual demo processes (six terminals)

Do not run this section during mock-only verification. Before the actual run,
confirm that `back/anger/.env` contains `PLAYBACK_INTERNAL_TOKEN`,
`PLAYER_PAIRING_CODE`, and `PLAYER_SESSION_SECRET`, and that Voice has its
ElevenLabs key. The existing 64-character `PLAYBACK_INTERNAL_TOKEN` is reused
locally as the sensor token in terminals 4 and 6 without printing its value.

Terminal 1 (read-only dashboard API):

```sh
cd <프로젝트 루트>
set -a
source back/.env.local
set +a
export PSQL_BIN="${PSQL_BIN:-/opt/homebrew/opt/libpq/bin/psql}"
.venv/bin/python -m back.api.appliance_api
```

Terminal 2 (Anger Gateway and the single Player WebSocket):

```sh
cd <프로젝트 루트>/back/anger
npm start
```

Terminal 3 (Voice/TTS; the alarm scheduler remains disabled):

```sh
cd <프로젝트 루트>/back/voice
set -a
source ../anger/.env
set +a
export ALARM_DELIVERY_ENABLED='false'
export ANGER_INTERNAL_BASE_URL='http://127.0.0.1:3001'
./gradlew bootRun
```

Terminal 4 (authenticated sensor ingest API):

```sh
cd <프로젝트 루트>
set -a
source back/.env.local
set +a
export PSQL_BIN="${PSQL_BIN:-/opt/homebrew/opt/libpq/bin/psql}"
export SENSOR_INGEST_INTERNAL_TOKEN="$PLAYBACK_INTERNAL_TOKEN"
export SENSOR_INGEST_HOST='127.0.0.1'
export SENSOR_INGEST_PORT='8011'
.venv/bin/python -m back.api.sensor_ingest_api
```

Terminal 5 (dashboard and `/player`):

```sh
cd <프로젝트 루트>/back/local_frontend
npm run dev -- --host 0.0.0.0
```

Open `http://127.0.0.1:5175/player?debug=1` on the MacBook that must play the
sound. Enter `PLAYER_PAIRING_CODE`, click **시연 화면 준비**, allow audio, and
wait until the debug state is `READY`. Keep this tab open.

Terminal 6 (the only serial owner; start with the refrigerator closed):

```sh
cd <프로젝트 루트>
set -a
source back/anger/.env
set +a
export SENSOR_INGEST_INTERNAL_TOKEN="$PLAYBACK_INTERNAL_TOKEN"
export SENSOR_GATEWAY_CONTROL_TOKEN="$SENSOR_INGEST_INTERNAL_TOKEN"
export SENSOR_AUTO_OBSERVE_ON_OPEN='true'
export SENSOR_INGEST_BASE_URL='http://127.0.0.1:8011'
export VOICE_CARE_GUIDANCE_BASE_URL='http://127.0.0.1:8081'
PYTHONPATH=back/src .venv/bin/python -m realtime.local_sensor_gateway \
  --port /dev/cu.usbserial-0001 \
  --door-open-stable-ms 500 \
  --door-close-stable-ms 1000 \
  --door-rearm-closed-ms 2000 \
  --door-episode-cooldown-seconds 300 \
  --door-open-guidance-seconds 7 \
  --response-timeout-seconds 300 \
  --observe-seconds 5 \
  --warmup-seconds 2 \
  --no-movement-ratio 0.7 \
  --auto-observe-on-open
```

After `SENSOR_READY`, open the refrigerator once. Wait without moving through
the two-second warm-up and five-second decision window. If CSI cannot decide,
the confirmed-OPEN seven-second fallback still requests guidance. After the
MacBook says `엄마~~ 반찬꺼내먹어~~` and the gateway prints
`GUIDANCE_ACKNOWLEDGED`, close the door and
hold it closed for at least one second. Expected gateway event order:

```text
SENSOR_READY
CONFIRMED_DOOR_EVENT (state=OPEN, ingest_status=inserted)
CSI_OBSERVATION_STARTED
CSI_AUTO_OBSERVATION_REQUESTED
CSI_OBSERVATION_COMPLETED (decision=NO_MOVEMENT)
or DOOR_OPEN_TIMEOUT
GUIDANCE_REQUIRED (once per episode)
GUIDANCE_PLAYBACK_REQUESTED
GUIDANCE_ACKNOWLEDGED
CONFIRMED_DOOR_EVENT (state=CLOSED, same episode_id)
CARE_RESPONSE_EVIDENCE_READY (response_event_type=APPLIANCE)
CARE_RESPONSE_CONFIRMED
```

Open `http://127.0.0.1:5175/`, choose **ThinQ 늘봄**, then **최근 돌봄 보기**.
The completed item must show `주방에서 식사를 안내했어요.` and
`식사 준비 행동이 확인됐어요.` Refresh if the view was already open.

For another hardware attempt, keep the door closed and restart only terminal 6.
That re-arms from stable CLOSED and avoids waiting for the configured 300-second
episode cooldown. Never start a second serial reader.

## Manual debug commands

The original manual observe/ACK path remains available and does not open the
serial device:

```sh
cd <프로젝트 루트>
export SENSOR_GATEWAY_CONTROL_TOKEN='<same-local-token-at-least-32-characters>'
PYTHONPATH=back/src .venv/bin/python -m realtime.sensor_gateway_control status
PYTHONPATH=back/src .venv/bin/python -m realtime.sensor_gateway_control observe \
  --observe-seconds 5 --warmup-seconds 2 --no-movement-ratio 0.7
# CSI-only measurement does not require/open a care episode or write care data.
PYTHONPATH=back/src .venv/bin/python -m realtime.sensor_gateway_control observe \
  --csi-only --observe-seconds 5 --warmup-seconds 2 --no-movement-ratio 0.7
PYTHONPATH=back/src .venv/bin/python -m realtime.sensor_gateway_control ack \
  --care-event-id '<GUIDANCE_REQUIRED care_event_id>'
```
