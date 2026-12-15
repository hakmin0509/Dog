"""로컬 상태판 — 실행 중인 봇의 state/status.json 을 브라우저로 본다.

  python server.py --port 8787      → http://127.0.0.1:8787
읽기 전용입니다(주문·설정 변경 없음). 봇은 bot.py 로 돌립니다.
"""
from __future__ import annotations

import argparse
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

STATE_DIR = Path(os.getenv("STATE_DIR", "state"))

PAGE = """<!doctype html><html lang="ko"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Dog 자동매매 v2 · 상태</title>
<style>
:root{--bg:#0F1216;--card:#171B21;--ink:#F2F4F6;--sub:#8B95A1;--line:#262C35;--up:#FF5A67;--down:#6A97FF;--ok:#2ED3A0}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font-family:Pretendard,-apple-system,system-ui,"Malgun Gothic",sans-serif;font-size:14px}
.wrap{max-width:760px;margin:0 auto;padding:20px 16px}
h1{font-size:18px;letter-spacing:-.03em;margin:0 0 2px}p.sub{color:var(--sub);font-size:12px;margin:0 0 16px}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:14px;margin-bottom:10px}
.kv{display:flex;justify-content:space-between;padding:6px 0;font-size:13px}.kv+.kv{border-top:1px solid var(--line)}
.kv .k{color:var(--sub)}.kv .v{font-variant-numeric:tabular-nums;font-weight:700}
.ok{color:var(--ok)}.warn{color:var(--up)}
pre{background:#0B0D11;border:1px solid var(--line);border-radius:10px;padding:10px;overflow:auto;font-size:11.5px;color:#C9D0D9}
</style>
<div class="wrap">
<h1>Dog 자동매매 v2</h1>
<p class="sub">토스증권 국내주식 단타 · 읽기 전용 상태판 (5초마다 갱신)</p>
<div class="card" id="summary">불러오는 중…</div>
<div class="card"><div class="kv"><span class="k">리스크 이벤트</span></div><pre id="events">—</pre></div>
</div>
<script>
async function tick(){
  /* 안전장치 한 줄 — 공시 차단·경제캘린더 주의·오늘 비중 */
  function guardText(s){
    const g = s.guards || {};
    if (!g.enabled) return '꺼짐';
    const econ = g.econ || {};
    const bits = [];
    if (econ.caution) bits.push(econ.action === 'hold' ? '진입 보류' : econ.action === 'reduce' ? '비중 ' + Math.round((econ.size_factor || 1) * 100) + '%' : '주의');
    if ((g.blocks || 0) > 0) bits.push('차단 ' + g.blocks + '회');
    if (econ.events && econ.events.length) bits.push(econ.events.map(e => e.label).join('·'));
    return bits.length ? bits.join(' · ') : '평온 (' + ((g.disclosure || {}).mode === 'opendart' ? 'DART 연동' : '수동 목록') + ')';
  }
  try{
    const r = await fetch('/api/status'); const s = await r.json();
    const rows = [
      ['갱신', s.updated_at],['모드', s.mode + (s.live_orders ? ' · 실주문' : ' · 주문 잠금')],
      ['전략', s.strategy_label],['종목', s.symbol_name + ' (' + s.symbol + ')'],
      ['현재가', Number(s.price||0).toLocaleString('ko-KR') + '원'],
      ['평가금액', Number(s.equity||0).toLocaleString('ko-KR') + '원'],
      ['보유', (s.qty||0) + '주 · 평단 ' + Number(s.avg_price||0).toLocaleString('ko-KR') + '원'],
      ['오늘 손익', (s.day_pnl_pct>0?'+':'') + (s.day_pnl_pct||0) + '%'],
      ['킬스위치', (s.risk && s.risk.halted) ? '작동' : '정상'],
      ['안전장치', guardText(s)],
    ];
    document.getElementById('summary').innerHTML = rows.map(([k,v]) =>
      '<div class="kv"><span class="k">'+k+'</span><span class="v">'+v+'</span></div>').join('');
    const ev = (s.risk && s.risk.events) || [];
    document.getElementById('events').textContent = ev.length
      ? ev.slice(-10).map(e => e.at + '  ' + e.message).join('\\n') : '기록 없음';
  }catch(e){
    document.getElementById('summary').textContent = '상태 파일이 없습니다. python bot.py --once 를 먼저 실행하세요.';
  }
}
tick(); setInterval(tick, 5000);
</script></html>"""


class Handler(BaseHTTPRequestHandler):
    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        if self.path.startswith("/api/status"):
            path = STATE_DIR / "status.json"
            if not path.exists():
                self._send(404, '{"error":"status.json 없음"}'.encode("utf-8"), "application/json; charset=utf-8")
                return
            try:
                self._send(200, path.read_bytes(), "application/json; charset=utf-8")
            except OSError:
                self._send(500, '{"error":"읽기 실패"}'.encode("utf-8"), "application/json; charset=utf-8")
            return
        if self.path in ("/", "/index.html"):
            self._send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
            return
        self._send(404, b"not found", "text/plain; charset=utf-8")

    def log_message(self, *a) -> None:  # 조용히
        pass


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8787)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--state-dir", default=None)
    args = ap.parse_args()
    global STATE_DIR
    if args.state_dir:
        STATE_DIR = Path(args.state_dir)
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"상태판: http://{args.host}:{args.port}  (state: {STATE_DIR.resolve()})")
    print("읽기 전용입니다. 주문은 bot.py 가 냅니다. 중지: Ctrl+C")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.server_close()


if __name__ == "__main__":
    main()
