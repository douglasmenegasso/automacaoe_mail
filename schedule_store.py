"""Persistência da agenda de verificações (schedule_config.json) no GitHub.

Mesmo padrão do rules_store: lê/grava via Contents API usando GITHUB_PAT.
Se o arquivo não existir ou a leitura falhar, usa os defaults (não quebra).
"""
import base64
import json
import os

import requests

GITHUB_PAT = os.environ.get("GITHUB_PAT", "")
GITHUB_REPO = os.environ.get("GITHUB_REPO", "douglasmenegasso/automacaoe_mail")
PATH = "schedule_config.json"

DEFAULTS = {
    "dias": [1, 2, 3, 4, 5],
    "hora_inicio": "08:00",
    "hora_fim": "18:30",
    "intervalo_min": 60,
    "ultimo_disparo": "",
}


def _headers():
    return {"Authorization": f"token {GITHUB_PAT}",
            "Accept": "application/vnd.github+json"}


def _url():
    return f"https://api.github.com/repos/{GITHUB_REPO}/contents/{PATH}"


def load_schedule() -> dict:
    cfg = {k: (list(v) if isinstance(v, list) else v) for k, v in DEFAULTS.items()}
    if not GITHUB_PAT:
        return cfg
    try:
        r = requests.get(_url(), headers=_headers(), timeout=15)
        if r.status_code == 404:
            return cfg
        r.raise_for_status()
        dados = json.loads(base64.b64decode(r.json()["content"]).decode("utf-8"))
        for k, v in dados.items():
            cfg[k] = v
        return cfg
    except Exception as e:
        print(f"[AGENDA] falha ao ler, usando defaults: {e}")
        return cfg


def save_schedule(cfg: dict) -> bool:
    if not GITHUB_PAT:
        return False
    conteudo = base64.b64encode(
        json.dumps(cfg, ensure_ascii=False, indent=2).encode("utf-8")).decode("utf-8")
    try:
        r = requests.get(_url(), headers=_headers(), timeout=15)
        sha = r.json().get("sha") if r.status_code == 200 else None
        payload = {"message": "automail: agenda de verificacoes", "content": conteudo}
        if sha:
            payload["sha"] = sha
        r = requests.put(_url(), headers=_headers(), json=payload, timeout=15)
        if r.status_code in (200, 201):
            return True
        if r.status_code == 409:
            r = requests.get(_url(), headers=_headers(), timeout=15)
            payload["sha"] = r.json().get("sha")
            r = requests.put(_url(), headers=_headers(), json=payload, timeout=15)
            return r.status_code in (200, 201)
        print(f"[AGENDA] falha ao gravar: {r.status_code} {r.text[:120]}")
        return False
    except Exception as e:
        print(f"[AGENDA] erro ao gravar: {e}")
        return False
