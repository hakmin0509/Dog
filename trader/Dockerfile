# Dog 자동매매 v2 — 토스증권 국내주식 단타 실행 엔진
# 빌드: docker build -t dog-trader .
# 실행: docker run --rm --env-file .env -v "$PWD/state:/app/state" dog-trader
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TZ=Asia/Seoul \
    DRY_RUN=true \
    TOSS_LIVE_ORDERS=false \
    STATE_DIR=/app/state

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt && rm -rf /root/.cache

# root 가 아닌 사용자로 돈다 (컨테이너가 뚫려도 권한을 줄이기 위해)
RUN useradd --create-home --uid 10001 trader && mkdir -p /app/state && chown -R trader:trader /app
USER trader

COPY --chown=trader:trader . /app/

# 기본: 설정 점검만 하고 끝낸다(실수로 주문이 나가지 않게). 자동매매는 --run 을 붙인다.
ENTRYPOINT ["python", "bot.py"]
CMD ["--check"]
