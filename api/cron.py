"""Cron do Vercel: acorda a cada 15 min, mas só dispara o GitHub se a agenda permitir.

Agenda (schedule_config.json): dias da semana, janela de horário e intervalo
mínimo entre disparos. O verificar manual NÃO passa por aqui (vai direto).
"""
import os
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler

import requests

from schedule_store import load_schedule, save_schedule

GITHUB_PAT = os.environ.get("GITHUB_PAT", "")
GITHUB_REPO = os.environ.get("GITHUB_REPO", "douglasmenegasso/automacaoe_mail")
GITHUB_WORKFLOW = os.environ.get("GITHUB_WORKFLOW", "automail.yml")
CRON_SECRET = os.environ.get("CRON_SECRET", "")


def _agora_brt():
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("America/Sao_Paulo"))
    except Exception:
        return datetime.now(timezone(timedelta(hours=-3)))


def _dentro_da_agenda(cfg, agora):
    dia = agora.weekday() + 1  # 1=seg ... 7=dom
    if dia not in cfg.get("dias", []):
        return False, f"dia {dia} fora da agenda"
    hhmm = agora.strftime("%H:%M")
    if not (cfg.get("hora_inicio", "00:00") <= hhmm <= cfg.get("hora_fim", "23:59")):
        return False, f"hora {hhmm} fora da janela"
    ultimo = cfg.get("ultimo_disparo") or ""
    if ultimo:
        try:
            ult = datetime.fromisoformat(ultimo)
            if ult.tzinfo is None:
                ult = ult.replace(tzinfo=timezone(timedelta(hours=-3)))
            decorrido = (agora - ult).total_seconds()
            if decorrido < int(cfg.get("intervalo_min", 60)) * 60:
                return False, f"intervalo: faltam {int(cfg.get('intervalo_min',60))*60 - int(decorrido)}s"
        except Exception:
            pass
    return True, "dentro da agenda"


class handler(BaseHTTPRequestHandler):
    def _resp(self, code, body):
        self.send_response(code)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(body.encode())

    def do_GET(self):
        if CRON_SECRET and self.headers.get("Authorization", "") != f"Bearer {CRON_SECRET}":
            print("🚫 /api/cron sem segredo válido: bloqueado.")
            self._resp(403, "forbidden")
            return

        cfg = load_schedule()
        agora = _agora_brt()
        ok, motivo = _dentro_da_agenda(cfg, agora)
        if not ok:
            print(f"⏸️ cron pulado: {motivo}")
            self._resp(200, f"skip: {motivo}")
            return

        url = (f"https://api.github.com/repos/{GITHUB_REPO}"
               f"/actions/workflows/{GITHUB_WORKFLOW}/dispatches")
        r = requests.post(
            url,
            headers={"Authorization": f"token {GITHUB_PAT}",
                     "Accept": "application/vnd.github+json"},
            json={"ref": "main", "inputs": {"dry_run": "false", "origem": "cron"}},
        )
        print(f"🔄 GitHub disparado: {r.status_code}")
        if r.status_code in (200, 204):
            cfg["ultimo_disparo"] = agora.isoformat()
            save_schedule(cfg)
        self._resp(200, f"ok {r.status_code}")

    def do_POST(self):
        self.do_GET()
