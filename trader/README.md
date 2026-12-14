# Dog 자동매매 v2 — 실행 엔진 (`trader/`)

토스증권 Open API(`https://openapi.tossinvest.com`)로 **국내주식 단타**를 규칙대로 사고파는 파이썬 패키지입니다.
같은 코드가 세 가지로 돕니다.

| 모드 | 조건 | 주문 | 쓰는 때 |
|---|---|---|---|
| **paper** | `--demo` 또는 키 없음 | 가상 | 화면·규칙 확인 (인터넷 불필요) |
| **dry** | `DRY_RUN=true` (기본) | **전송 안 함**, 체결만 로컬 기록 | 실시세로 리허설 |
| **live** | `DRY_RUN=false` **그리고** `TOSS_LIVE_ORDERS=true` | 실제 전송 | 소액으로 첫 실전 |

> 토스증권 Open API에는 **모의투자 서버가 없습니다.** live 주문은 곧 실계좌 주문입니다.
> 그래서 두 스위치를 **모두** 열어야만 나가고, 하나라도 닫혀 있으면 기록만 남깁니다.

---

## 1. 5분 실행 (PC)

```bash
cd trader
python -m pip install -r requirements.txt

cp .env.example .env          # 윈도우: copy .env.example .env
#  .env 에 TOSS_CLIENT_ID / TOSS_CLIENT_SECRET 입력
python bot.py --check         # 토큰·계좌·시세 점검 (주문 없음)
python bot.py --plan          # 오늘의 매수 사다리
python bot.py --signal        # 지금 필터(추세·거래량·팩터)를 통과하는 자리인지
python bot.py --backtest      # 섀도 계좌 20일
python bot.py --run           # 자동매매 시작 (모의)
```

키가 없어도 화면과 계산은 전부 됩니다: `python bot.py --demo`, `python bot.py --backtest --days 60`.

키 발급은 **PC 웹** <https://wts.tossinvest.com> → 설정 → Open API 에서 합니다(모바일 앱에는 없습니다).
같은 화면의 **허용 IP 관리**에 지금 컴퓨터의 공인 IP를 등록해야 403이 나지 않습니다.
공유기·휴대폰 테더링은 IP가 바뀌므로, 오래 돌릴 때는 고정 IP(AWS Elastic IP 등)를 권합니다.

`TOSS_ACCOUNT_SEQ` 를 모르면 비워 두세요. `--check` 가 계좌 목록과 넣을 값을 알려 줍니다.

---

## 2. 도커 / AWS

```bash
cp .env.example .env
docker compose run --rm trader --check
docker compose up -d trader            # 자동매매
docker compose logs -f trader
docker compose run --rm -p 8787:8787 panel   # 상태판 http://127.0.0.1:8787
```

**AWS Lightsail / EC2** 순서
1. 인스턴스 생성(Ubuntu 22.04, 최소 1GB) → **고정 IP 연결** → 그 IP를 토스 허용 IP에 등록
2. `sudo apt update && sudo apt install -y docker.io docker-compose-v2 git`
3. `git clone https://github.com/hakmin0509/Dog.git && cd Dog/trader`
4. `.env` 작성 → `sudo docker compose run --rm trader --check`
5. `sudo docker compose up -d trader` (재부팅 뒤에도 살아 있게 `restart: unless-stopped`)

> 장중에 프로그램이 켜져 있어야 주문이 나갑니다. 내 PC를 끄면 멈춥니다 — 그게 AWS를 쓰는 이유입니다.

---

## 3. 전략 3종 (단타)

| 전략 | 규칙 | 익절 | 손절 | 보유 |
|---|---|---|---|---|
| 🧮 **짐 사이먼스식 분할매수** (기본·초보 추천) | 기준가에서 -2%마다 5차 | +3% | -5% | 제한 없음 |
| 🔥 **마하세븐 눌림목** | 상승 추세에서 고점 -1%·-2% 두 번 | +3% | -2% | 60분 |
| ⚡ **변동성 돌파** | 시가 + 전일변동폭×0.5 돌파 1회 | +4% | -2.5% | 장 마감 전 |

> 기본 종목은 **대한전선(001440)** 입니다. 1회 5만원 한도로 1주를 살 수 있는 종목을 골랐습니다.
> 삼성전자(7만원대)로 바꾸면 `PER_BUY_KRW`·`MAX_ORDER_KRW` 도 함께 올리세요.

여기에 **트레일링 스탑**(고점 대비 -1.2%면 청산)과 **본전 보호**(+1.5% 도달 시 평단 +0.2% 아래로는 안 팔림),
**장 마감 전 정리**(마감 10분 전)가 옵션으로 붙습니다. 셋 다 `.env` 로 끄고 켤 수 있습니다.

### 3-1. 진입 필터 — 사기 전에 자리를 봅니다

세 필터를 **모두 통과할 때만** 신규 진입하고, 청산은 막지 않습니다.

| 필터 | 환경변수 (기본값) | 규칙 |
|---|---|---|
| 상승 추세 (이평선 정배열) | `TREND_FILTER_ENABLED=true` · `TREND_MA_SHORT=20` `TREND_MA_MID=60` `TREND_MA_LONG=150` | 현재가 > 20일선 > 60일선 (일봉이 충분하면 150일선 위) |
| 거래량 급증 | `VOLUME_FILTER_ENABLED=true` · `VOLUME_SURGE_RATIO=1.3` · `VOLUME_LOOKBACK_DAYS=20` | 오늘 거래량(장중이면 환산) ≥ 20일 평균 × 1.3 |
| qlib 팩터 점수 | `QLIB_FACTOR_ENABLED=true` · `QLIB_MIN_SCORE=55` | 모멘텀(5·20일) 40 + 변동성 대비 효율 30 + 20일 레인지 위치 30 = 100점 중 55점 이상 |

팩터는 `microsoft/qlib` 의 **Alpha158** 에서 단타에 바로 쓸 수 있는 3개만 뽑아 옮겼습니다(`filters.py`).
일봉은 `FILTER_CACHE_SECONDS`(기본 300초) 동안 재사용해 토스 429를 줄입니다.
일봉이 모자라거나 조회가 실패하면 **막지 않고 '판단 보류(통과)'** 로 두고 이유를 남깁니다.

```bash
python bot.py --signal        # 통과/차단과 사유, 이평선 값, 거래량 배수, 팩터 점수를 보여 줍니다
```

> 세 필터를 다 켜면 진입이 크게 줄어듭니다(가상 20일 거래 9.8건 → 1.3건, 60일 27.3건 → 4.6건).
> `--backtest` 는 필터 켬/끔을 나란히 출력합니다. 진입이 너무 없으면 `QLIB_MIN_SCORE` 를 낮추거나 필터 하나를 끄세요.

---

## 4. 안전장치 — 무엇이 막아 주나

| 장치 | 기본값 | 동작 |
|---|---|---|
| 주문 이중 잠금 | `DRY_RUN=true`, `TOSS_LIVE_ORDERS=false` | 둘 다 열려야 실주문 |
| 1회 주문 한도 | 50,000원 | 이 금액을 넘는 주문은 전송 전에 차단 |
| 하루 투입 한도 | 300,000원 | 누적 투입이 넘으면 그날 매수 중지 |
| 일일 손실 킬스위치 | -3% | 하루 시작 자산 대비 -3% → 신규 매수 정지 + 보유 청산 |
| 급락 감지 | 5분 -3% | 그 뒤 10분간 신규 매수 금지 |
| 상승 추세 필터 | 20일선 > 60일선 위 | 역배열·하락 구간 신규 진입 차단 |
| 거래량 급증 필터 | 20일 평균 × 1.3 | 거래량 없는 가짜 돌파 차단 |
| qlib 팩터 점수 | 55점 이상 | 모멘텀·효율·레인지 점수 미달이면 진입 차단 |
| 가격 이상치 | ±30% | 현재가와 동떨어진 지정가 거부 |
| rate limit 방어 | 요청 간 0.15초 | 429면 Retry-After/백오프로 최대 4회 |
| 중복 주문 방지 | 같은 칸 5초 | 연타·재시작 중복 전송 차단 |
| marketable LIMIT | 매수 현재가+0.2% / 매도 -0.2% | 시장가 거부(현금 부족) 회피 |

모든 차단은 `state/journal.jsonl` 과 `state/status.json` 에 남습니다.

---

## 5. 섀도 계좌 (복기)

```bash
python bot.py --backtest --days 20
python bot.py --backtest --days 60
```

전략·기준가·금액·시드가 같으면 결과도 같습니다(재현 가능). 누적 손익, 승률, 손익비, MDD,
킬스위치 작동 횟수, 매매 일지(진입 평단 → 청산가 → 사유)를 보여 줍니다.
가격은 **가상 경로**이고 수수료·세금·슬리피지는 가정치입니다. 수익 예측이 아니라 규칙 점검용입니다.

---

## 6. 파일

```
trader/
  bot.py           명령줄 (--check/--plan/--signal/--backtest/--run/--once/--status/--reset/--demo)
  engine.py        사이클: 시세 → 리스크 게이트 → 주문 → 기록
  risk.py          킬스위치·한도·트레일링·본전·급락
  filters.py       진입 필터 (추세·거래량·qlib 팩터 점수)
  strategies.py    전략 3종·호가단위·사다리 계산
  shadow.py        섀도 계좌 시뮬레이션
  toss_client.py   토스 Open API (OAuth2·계좌·시세·캔들·잔고·주문)
  server.py        로컬 상태판(읽기 전용)
  config.py        .env 로딩·안전 기본값
  Dockerfile · docker-compose.yml
  .env.example
```

## 7. 알아 둘 한계

- 토스 API에는 모의 서버가 없어 **첫 실전은 1회 3~5만 원**으로 규칙만 확인하는 것을 권합니다.
- 한국 거래소 휴장일(공휴일)은 달력으로 판별하지 않습니다. 장 시간(평일 09:00~15:30)만 봅니다.
- 지정가 주문이 즉시 체결되지 않으면 `open_orders` 로 남습니다. 체결 확인·정정은 아직 자동화하지 않았습니다.
- 호가창(orderbook)은 토스 API에 없습니다.
