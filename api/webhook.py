"""Webhook do WhatsApp (Fase C+): recebe mensagens, interpreta comandos E cliques de botões."""
import base64
import json
import os
import re
import time
import unicodedata
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from html import escape as html_escape
from http.server import BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

import requests
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build

from rules_store import load_rules, save_rules
from schedule_store import load_schedule, save_schedule

META_TOKEN = os.environ.get("META_WA_ACCESS_TOKEN", "")
META_PHONE_ID = os.environ.get("META_WA_PHONE_NUMBER_ID", "")
META_API = os.environ.get("META_API_VERSION", "v27.0")
VERIFY_TOKEN = os.environ.get("WEBHOOK_VERIFY_TOKEN", "")
GITHUB_PAT = os.environ.get("GITHUB_PAT", "")
GITHUB_REPO = os.environ.get("GITHUB_REPO", "douglasmenegasso/automacaoe_mail")
GITHUB_WORKFLOW = os.environ.get("GITHUB_WORKFLOW", "automail.yml")
GMAIL_TOKEN_JSON = os.environ.get("GMAIL_TOKEN", "{}")
GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "")

SITE_URL = "https://douglasmenegasso.github.io/automacaoe_mail/"
ASSINATURA_TXT = "Esse e-mail foi enviado por AutoMail via WhatsApp."

LABEL = "AutoMail"
SUBPASTAS = ["Spam", "Atencao", "Seguranca", "Financeiro", "Bancos",
             "Pessoal", "Trabalho", "Outros", "Respostas", "Contas", "Vagas"]

_EMOJI_PASTA = {
    "Spam": "🗑️", "Atencao": "🙋", "Seguranca": "🔒", "Financeiro": "💰",
    "Bancos": "🏦", "Pessoal": "👤", "Contas": "🧾", "Fornecedores": "📦",
    "Trabalho": "🛠️", "Outros": "📁", "Respostas": "✉️", "Vagas": "💼",
}

PENDING_FILE = "/tmp/automail_pending_reply.json"
PENDING_GH_PATH = "pending_state.json"
PENDING_TTL_SEGUNDOS = 600


def _gmail():
    creds = Credentials.from_authorized_user_info(json.loads(GMAIL_TOKEN_JSON))
    return build("gmail", "v1", credentials=creds, cache_discovery=False)


def _label_id(service, name, create=False):
    resp = service.users().labels().list(userId="me").execute()
    for lb in resp.get("labels", []):
        if lb["name"].lower() == name.lower():
            return lb["id"]
    if not create:
        return None
    novo = service.users().labels().create(
        userId="me",
        body={"name": name, "labelListVisibility": "labelShow",
              "messageListVisibility": "show"}).execute()
    return novo["id"]


def _latest(service, q, label_ids=None):
    kwargs = {"userId": "me", "maxResults": 1}
    if q:
        kwargs["q"] = q
    if label_ids:
        kwargs["labelIds"] = label_ids
    resp = service.users().messages().list(**kwargs).execute()
    ids = resp.get("messages", [])
    return ids[0]["id"] if ids else None


def _modify(service, mid, add=None, remove=None):
    body = {}
    if add:
        body["addLabelIds"] = add
    if remove:
        body["removeLabelIds"] = remove
    service.users().messages().modify(userId="me", id=mid, body=body).execute()


def _sem_acento(s: str) -> str:
    return unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode("ascii")


def _norm_cmd(s: str) -> str:
    return _sem_acento(s or "").strip().strip("!?.;, ").strip()


def _fon(s: str) -> str:
    s = _sem_acento((s or "").lower()).replace("ph", "f")
    s = re.sub(r"[^a-z]", "", s)
    s = s.translate(str.maketrans("kyw", "civ"))
    s = re.sub(r"(.)\1+", r"\1", s)
    return re.sub(r"[aeiou]", "", s)


def _extrair_endereco(texto: str) -> str:
    texto = (texto or "").strip().lower()
    m = re.search(r"<([^>]+)>", texto)
    if m:
        return m.group(1).strip()
    return texto.strip()


def _fmt_data(data_str: str) -> str:
    if not data_str:
        return ""
    try:
        from email.utils import parsedate_to_datetime
        from datetime import timedelta, timezone
        dt = parsedate_to_datetime(data_str)
        if dt.tzinfo is not None:
            try:
                from zoneinfo import ZoneInfo
                dt = dt.astimezone(ZoneInfo("America/Sao_Paulo"))
            except Exception:
                dt = dt.astimezone(timezone(timedelta(hours=-3)))
        return dt.strftime("%d/%m %H:%M")
    except Exception:
        return data_str[:16]


def _sync_spam_nativo(service, mid, alvo_eh_spam):
    full = service.users().messages().get(
        userId="me", id=mid, format="metadata", metadataHeaders=[]).execute()
    atuais = set(full.get("labelIds", []))
    add, remove = [], []
    if alvo_eh_spam:
        if "SPAM" not in atuais:
            add.append("SPAM")
        if "INBOX" in atuais:
            remove.append("INBOX")
    else:
        if "SPAM" in atuais:
            remove.append("SPAM")
    if add or remove:
        _modify(service, mid, add=add or None, remove=remove or None)


def _html_email(texto):
    corpo = html_escape(texto).replace("\n", "<br>\n")
    return (
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
        'style="background-color:#f3f1fc;padding:28px 12px;">'
        '<tr><td align="center">'
        '<table role="presentation" width="600" cellpadding="0" cellspacing="0" border="0" '
        'style="width:600px;max-width:600px;border-radius:16px;overflow:hidden;'
        'box-shadow:0 8px 28px rgba(20,18,39,.14);">'
        '<tr><td bgcolor="#4c2fd0" style="background-color:#4c2fd0;'
        'background-image:linear-gradient(100deg,#4c2fd0 0%,#6d28d9 55%,#7c5cff 100%);'
        'padding:22px 30px;">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"><tr>'
        '<td style="font-family:Arial,Helvetica,sans-serif;font-size:20px;font-weight:bold;'
        'color:#ffffff;">&#128236; AutoMail</td>'
        '<td align="right" style="font-family:Arial,Helvetica,sans-serif;font-size:10.5px;'
        'letter-spacing:1.2px;color:#ded5ff;font-weight:bold;">IA + WHATSAPP</td>'
        '</tr></table>'
        '<div style="font-family:Arial,Helvetica,sans-serif;font-size:12px;color:#ded5ff;'
        'margin-top:5px;">sua caixa de entrada, organizada sob comando</div>'
        '<table role="presentation" cellpadding="0" cellspacing="0" border="0" style="margin-top:12px;"><tr>'
        '<td bgcolor="#6a48e6" style="background-color:#6a48e6;border:1px solid #9d86ff;'
        'border-radius:999px;padding:6px 14px;font-family:Arial,Helvetica,sans-serif;'
        'font-size:11px;font-weight:bold;color:#ffffff;">'
        '&#127912; Este espa&#231;o pode ser personalizado com a sua marca'
        '</td></tr></table>'
        '</td></tr>'
        '<tr><td bgcolor="#ec4899" style="background-color:#ec4899;'
        'background-image:linear-gradient(90deg,#7c5cff 0%,#ec4899 35%,#ffb020 70%,#2dd4bf 100%);'
        'height:4px;line-height:4px;font-size:0;">&nbsp;</td></tr>'
        '<tr><td bgcolor="#ffffff" style="background-color:#ffffff;padding:30px 32px;'
        'font-family:Arial,Helvetica,sans-serif;font-size:15px;line-height:1.75;color:#242838;">'
        f'{corpo}'
        '</td></tr>'
        '<tr><td bgcolor="#141a2e" style="background-color:#141a2e;padding:22px 30px;">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"><tr>'
        '<td valign="middle" style="font-family:Arial,Helvetica,sans-serif;font-size:12.5px;'
        'line-height:1.65;color:#b9b3d9;">'
        'Esse e-mail foi enviado por <b style="color:#ffffff;">AutoMail</b> via WhatsApp.<br>'
        '<span style="color:#8f89b8;">Classifica, responde e organiza sua caixa de e-mail.</span>'
        '</td>'
        '<td align="right" valign="middle" style="padding-left:18px;">'
        f'<a href="{SITE_URL}" target="_blank" rel="noopener" '
        'style="display:inline-block;background-color:#2dd4bf;'
        'background-image:linear-gradient(90deg,#2dd4bf,#4ade80);color:#06210f;'
        'font-family:Arial,Helvetica,sans-serif;font-size:12.5px;font-weight:bold;'
        'text-decoration:none;padding:11px 20px;border-radius:999px;white-space:nowrap;">'
        'Saiba mais &#8594;</a>'
        '</td></tr></table>'
        '<div style="margin-top:14px;font-family:Arial,Helvetica,sans-serif;font-size:10.5px;'
        'color:#8f89b8;">'
        '<span style="color:#7c5cff;">&#9679;</span>&nbsp;'
        '<span style="color:#ec4899;">&#9679;</span>&nbsp;'
        '<span style="color:#ffb020;">&#9679;</span>&nbsp;'
        '<span style="color:#2dd4bf;">&#9679;</span>&nbsp;&nbsp;'
        'AutoMail &middot; automa&ccedil;&atilde;o de e-mail com IA e WhatsApp'
        '</div>'
        '</td></tr>'
        '</table>'
        '</td></tr></table>'
    )


def _mime_com_assinatura(texto):
    plain = (texto.rstrip() + "\n\n-- \n" + ASSINATURA_TXT
             + "\nSaiba mais: " + SITE_URL)
    msg = MIMEMultipart("alternative")
    msg.attach(MIMEText(plain, "plain", "utf-8"))
    msg.attach(MIMEText(_html_email(texto), "html", "utf-8"))
    return msg


def _baixar_audio_wa(media_id):
    r = requests.get(
        f"https://graph.facebook.com/{META_API}/{media_id}",
        headers={"Authorization": f"Bearer {META_TOKEN}"}, timeout=15)
    r.raise_for_status()
    info = r.json()
    url = info.get("url", "")
    mime = info.get("mime_type", "audio/ogg")
    if not url:
        raise ValueError("Meta não devolveu URL da mídia")
    r2 = requests.get(
        url, headers={"Authorization": f"Bearer {META_TOKEN}"}, timeout=20)
    r2.raise_for_status()
    return r2.content, mime


def _transcrever_audio(conteudo, mime):
    if not GROQ_API_KEY:
        raise ValueError("GROQ_API_KEY ausente no Vercel Env")
    ultimo_erro = ""
    for modelo in ("whisper-large-v3-turbo", "whisper-large-v3"):
        try:
            r = requests.post(
                "https://api.groq.com/openai/v1/audio/transcriptions",
                headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
                files={"file": ("audio.ogg", conteudo, mime or "audio/ogg")},
                data={"model": modelo, "language": "pt",
                      "response_format": "json"},
                timeout=25)
            if r.status_code == 200:
                return (r.json().get("text") or "").strip()
            ultimo_erro = f"{modelo}: {r.status_code} {r.text[:120]}"
            continue
        except Exception as e:
            ultimo_erro = f"{modelo}: {str(e)[:120]}"
            continue
    raise ValueError(ultimo_erro or "transcrição falhou")


def _gh_headers():
    return {"Authorization": f"token {GITHUB_PAT}",
            "Accept": "application/vnd.github+json"}


def _gh_get(path):
    url = f"https://api.github.com/repos/{GITHUB_REPO}/contents/{path}"
    r = requests.get(url, headers=_gh_headers(), timeout=15)
    if r.status_code == 404:
        return {}, None
    r.raise_for_status()
    d = r.json()
    return json.loads(base64.b64decode(d["content"]).decode("utf-8")), d["sha"]


def _gh_put(path, data, sha):
    url = f"https://api.github.com/repos/{GITHUB_REPO}/contents/{path}"
    payload = {
        "message": "automail: estado pendente do fluxo",
        "content": base64.b64encode(
            json.dumps(data, ensure_ascii=False).encode("utf-8")).decode("utf-8"),
    }
    if sha:
        payload["sha"] = sha
    r = requests.put(url, headers=_gh_headers(), json=payload, timeout=15)
    return r.status_code in (200, 201)


def _pending_load() -> dict:
    try:
        with open(PENDING_FILE, encoding="utf-8") as f:
            dados = json.load(f)
        if dados:
            return dados
    except Exception:
        pass
    try:
        dados, _sha = _gh_get(PENDING_GH_PATH)
        try:
            with open(PENDING_FILE, "w", encoding="utf-8") as f:
                json.dump(dados, f, ensure_ascii=False)
        except Exception:
            pass
        return dados or {}
    except Exception as e:
        print(f"[PENDENTE] falha ao ler GitHub: {e}")
        return {}


def _pending_save(dados: dict):
    try:
        with open(PENDING_FILE, "w", encoding="utf-8") as f:
            json.dump(dados, f, ensure_ascii=False)
    except Exception as e:
        print(f"[PENDENTE] falha ao salvar /tmp: {e}")
    try:
        _atual, sha = _gh_get(PENDING_GH_PATH)
        if not _gh_put(PENDING_GH_PATH, dados, sha):
            _atual, sha = _gh_get(PENDING_GH_PATH)
            _gh_put(PENDING_GH_PATH, dados, sha)
    except Exception as e:
        print(f"[PENDENTE] falha ao salvar GitHub: {e}")


def _pending_set(wa_id, entrada: dict):
    dados = _pending_load()
    entrada["ts"] = time.time()
    dados[wa_id] = entrada
    _pending_save(dados)


def _pending_get(wa_id):
    dados = _pending_load()
    ent = dados.get(wa_id)
    if not ent:
        return None
    if time.time() - ent.get("ts", 0) > PENDING_TTL_SEGUNDOS:
        dados.pop(wa_id, None)
        _pending_save(dados)
        return None
    return ent


def _pending_clear(wa_id):
    dados = _pending_load()
    if dados.pop(wa_id, None) is not None:
        _pending_save(dados)


def _eh_comando_conhecido(tn: str) -> bool:
    if tn in ("ajuda", "help", "?"):
        return True
    for prefixo in ("verificar", "status", "nao e spam", "nao eh spam",
                    "arquivar", "ultimos", "limpar", "lixeira",
                    "pesquisar", "buscar", "escrever", "enviar",
                    "novo email", "novo e-mail", "email para", "e-mail para",
                    "mandar", "configuracoes", "config"):
        if tn.startswith(prefixo):
            return True
    if tn.startswith("mover ") and " para " in tn:
        return True
    return False


def _coletar_contatos(termo):
    alvo = _sem_acento((termo or "").lower()).strip()
    if not alvo:
        return []
    qkeys = [_fon(t) for t in alvo.split() if _fon(t)]
    s = _gmail()
    achados = {}

    def _varrer(q):
        resp = s.users().messages().list(userId="me", q=q, maxResults=25).execute()
        for m in resp.get("messages", []):
            full = s.users().messages().get(
                userId="me", id=m["id"], format="metadata",
                metadataHeaders=["From", "To"]).execute()
            hdr = {h["name"]: h["value"]
                   for h in full.get("payload", {}).get("headers", [])}
            for campo in ("From", "To"):
                for parte in (hdr.get(campo, "") or "").split(","):
                    parte = parte.strip()
                    if not parte:
                        continue
                    mm = re.search(r"(.*)<([^>]+)>", parte)
                    if mm:
                        nome, addr = mm.group(1).strip(), mm.group(2).strip()
                    else:
                        nome, addr = "", parte
                    if "@" not in addr:
                        continue
                    n = _sem_acento(nome.lower())
                    a = addr.lower()
                    nkeys = [_fon(t) for t in n.split() if _fon(t)]
                    askel = _fon(a.split("@")[0])
                    casa = bool(alvo) and (alvo in n or alvo in a)
                    if not casa and qkeys:
                        if len(qkeys) == 1:
                            casa = qkeys[0] in nkeys or qkeys[0] in askel
                        else:
                            casa = (all(k in nkeys for k in qkeys)
                                    or all(k in askel for k in qkeys))
                    if casa:
                        anterior = achados.get(addr, "")
                        if len(nome) > len(anterior):
                            achados[addr] = nome
        return bool(achados)

    try:
        _varrer(termo)
        if not achados and len(alvo.split()) > 1:
            _varrer(alvo.split()[0])
    except Exception as e:
        print(f"[CONTATOS] falha na busca: {e}")
    return [(nome or addr, addr) for addr, nome in achados.items()]


def _pos_para(wa_id, pend):
    if pend.get("etapa") == "editar_para":
        pend["etapa"] = "confirmar"
        _pending_set(wa_id, pend)
        return _msg_confirmar(pend)
    if pend.get("assunto") and pend.get("texto"):
        pend["etapa"] = "confirmar"
        _pending_set(wa_id, pend)
        return _msg_confirmar(pend)
    if pend.get("assunto"):
        pend["etapa"] = "mensagem"
        _pending_set(wa_id, pend)
        return (f"✅ Para: {pend['para']}\n"
                f"✅ Assunto: {pend['assunto']}\n\n"
                f"*Agora a mensagem.* (texto ou voz)"), None, None
    pend["etapa"] = "assunto"
    _pending_set(wa_id, pend)
    return (f"✅ Para: {pend['para']}\n\n"
            f"*Qual o assunto?* (texto ou voz)"), None, None


def _avancar_para(wa_id, pend, entrada):
    pend["para_nome"] = entrada
    matches = _coletar_contatos(entrada)
    if not matches:
        _pending_set(wa_id, pend)
        return (f"🤷 Não achei contato com \"{entrada.strip()}\".\n"
                f"Mande o e-mail completo (texto ou voz)."), None, None
    if len(matches) == 1:
        pend["para"] = matches[0][1]
        return _pos_para(wa_id, pend)
    rows = []
    for nome, addr in matches[:10]:
        rows.append({"id": f"contato_ok::{addr}",
                     "title": (nome or addr)[:24],
                     "description": addr[:72]})
    _pending_set(wa_id, pend)
    return (f"👥 Achei {len(matches)} contatos com \"{entrada.strip()}\".\n"
            f"Toque no certo:"), None, rows


def _cmd_responder_inicio(msg_id, wa_id):
    s = _gmail()
    full = s.users().messages().get(
        userId="me", id=msg_id, format="metadata",
        metadataHeaders=["From", "Subject"]).execute()
    hdr = {h["name"]: h["value"]
           for h in full.get("payload", {}).get("headers", [])}
    de = hdr.get("From", "?")
    assunto = hdr.get("Subject", "?")
    _pending_set(wa_id, {"modo": "reply", "etapa": "reply_texto",
                         "msg_id": msg_id, "de": de, "assunto": assunto})
    texto = (
        f"✍️ *Responder*\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"*Para:* {de}\n"
        f"*Assunto:* {assunto[:60]}\n\n"
        f"Escreva a resposta na próxima mensagem (texto ou voz).\n"
        f"Por voz, você confere antes de enviar.\n"
        f"Para desistir, digite: cancelar"
    )
    return texto, None, None


def _cmd_escrever_inicio(wa_id, para_nome="", assunto="", mensagem=""):
    pend = {"modo": "compose", "etapa": "para",
            "para": "", "assunto": assunto, "texto": mensagem,
            "para_nome": para_nome}
    _pending_set(wa_id, pend)
    if para_nome:
        return _avancar_para(wa_id, pend, para_nome)
    texto = (
        f"✍️ *Escrever Novo*\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"*Para quem?* Mande o e-mail ou o nome do contato\n"
        f"(texto ou voz). Ex: ayla  ou  nome@dominio.com\n\n"
        f"Para desistir, digite: cancelar"
    )
    return texto, None, None


def _parse_compose_nl(tn):
    m = re.match(
        r"^(?:escrever|mandar|enviar)?\s*(?:um\s+)?(?:novo\s+)?(?:e-?mail\s+)?"
        r"para\s+(?P<para>.+?)"
        r"(?:\s*,?\s*(?:com\s+o\s+|o\s+)?assunto\s+(?P<assunto>.+?))?"
        r"(?:\s*,?\s*(?:com\s+a\s+|a\s+)?(?:mensagem|dizendo|texto)\s+(?P<mensagem>.+))?$",
        tn)
    if not m:
        return None
    return (m.group("para").strip(),
            (m.group("assunto") or "").strip(),
            (m.group("mensagem") or "").strip())


def _msg_confirmar(pend):
    if pend.get("modo") == "reply":
        corpo = (
            f"✉️ *Conferir resposta*\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"*Para:* {pend.get('de', '?')}\n"
            f"*Assunto:* {pend.get('assunto', '?')[:60]}\n\n"
            f"{pend.get('texto', '')}"
        )
    else:
        corpo = (
            f"✉️ *Conferir e-mail novo*\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"*Para:* {pend.get('para', '?')}\n"
            f"*Assunto:* {pend.get('assunto', '?')}\n\n"
            f"{pend.get('texto', '')}"
        )
    buttons = [
        {"id": "conf_enviar", "title": "✅ Enviar assim"},
        {"id": "conf_editar", "title": "✏️ Editar"},
        {"id": "conf_cancelar", "title": "❌ Cancelar"},
    ]
    return corpo, buttons, None


def _enviar_resposta(msg_id, texto):
    s = _gmail()
    full = s.users().messages().get(
        userId="me", id=msg_id, format="metadata",
        metadataHeaders=["From", "Subject", "Message-ID"]).execute()
    hdr = {h["name"]: h["value"]
           for h in full.get("payload", {}).get("headers", [])}
    de = hdr.get("From", "")
    assunto = hdr.get("Subject", "")
    message_id = hdr.get("Message-ID", "")
    if not assunto.lower().startswith("re:"):
        assunto = f"Re: {assunto}"
    perfil = s.users().getProfile(userId="me").execute()
    mime = _mime_com_assinatura(texto)
    mime["To"] = de
    mime["From"] = perfil.get("emailAddress", "")
    mime["Subject"] = assunto
    if message_id:
        mime["In-Reply-To"] = message_id
        mime["References"] = message_id
    raw = base64.urlsafe_b64encode(mime.as_bytes()).decode()
    s.users().messages().send(
        userId="me",
        body={"raw": raw, "threadId": full.get("threadId")}).execute()
    return de, assunto


def _enviar_novo(para, assunto, texto):
    s = _gmail()
    perfil = s.users().getProfile(userId="me").execute()
    mime = _mime_com_assinatura(texto)
    mime["To"] = para
    mime["From"] = perfil.get("emailAddress", "")
    mime["Subject"] = assunto
    raw = base64.urlsafe_b64encode(mime.as_bytes()).decode()
    s.users().messages().send(userId="me", body={"raw": raw}).execute()
    return para, assunto


def _processar_entrada(wa_id, texto, voz):
    pend = _pending_get(wa_id)
    if not pend:
        return False
    tn = _norm_cmd(texto.strip().lower())
    if tn in ("cancelar", "cancela"):
        _pending_clear(wa_id)
        send_wa(wa_id, "ℹ️ Cancelado. Nada foi enviado.")
        return True
    if _eh_comando_conhecido(tn):
        _pending_clear(wa_id)
        return False

    etapa = pend.get("etapa", "")

    if etapa in ("reply_texto", "reply_editar", "confirmar_reply"):
        pend["texto"] = texto.strip()
        if voz or etapa in ("reply_editar", "confirmar_reply"):
            pend["etapa"] = "confirmar_reply"
            _pending_set(wa_id, pend)
            corpo, botoes, _ = _msg_confirmar(pend)
            send_wa(wa_id, corpo, buttons=botoes)
            return True
        _pending_clear(wa_id)
        try:
            de, assunto = _enviar_resposta(pend["msg_id"], pend["texto"])
            send_wa(wa_id,
                    f"✅ *Resposta enviada*\n"
                    f"━━━━━━━━━━━━━━━━━━\n"
                    f"*Para:* {de}\n"
                    f"*Assunto:* {assunto[:60]}")
        except Exception as e:
            send_wa(wa_id, f"⚠️ Falha ao enviar resposta: {str(e)[:80]}")
        return True

    if etapa in ("para", "editar_para"):
        corpo, botoes, lista = _avancar_para(wa_id, pend, texto)
        send_wa(wa_id, corpo, buttons=botoes, list_items=lista)
        return True

    if etapa in ("assunto", "editar_assunto"):
        pend["assunto"] = texto.strip()
        if etapa == "editar_assunto":
            pend["etapa"] = "confirmar"
            _pending_set(wa_id, pend)
            corpo, botoes, _ = _msg_confirmar(pend)
            send_wa(wa_id, corpo, buttons=botoes)
        else:
            pend["etapa"] = "mensagem"
            _pending_set(wa_id, pend)
            send_wa(wa_id,
                    f"✅ Assunto: {pend['assunto']}\n\n"
                    f"*Agora a mensagem.* (texto ou voz)")
        return True

    if etapa in ("mensagem", "editar_msg", "confirmar"):
        pend["texto"] = texto.strip()
        pend["etapa"] = "confirmar"
        _pending_set(wa_id, pend)
        corpo, botoes, _ = _msg_confirmar(pend)
        send_wa(wa_id, corpo, buttons=botoes)
        return True

    return False


def send_wa(to, text, buttons=None, list_items=None, header="", footer=""):
    print(f"📤 Tentando enviar para {to}: {text[:30]}...")

    payload = {"messaging_product": "whatsapp", "to": to}

    if list_items and len(list_items) > 0:
        rows = []
        for item in list_items[:10]:
            row = {"id": item["id"], "title": item["title"][:24]}
            if item.get("description"):
                row["description"] = item["description"][:72]
            rows.append(row)

        payload.update({
            "type": "interactive",
            "interactive": {
                "type": "list",
                "header": {"type": "text", "text": header or "Menu"},
                "body": {"text": text},
                "action": {
                    "button": footer or "Escolha uma opção",
                    "sections": [{"rows": rows}]
                }
            }
        })
    elif buttons and len(buttons) > 0:
        payload.update({
            "type": "interactive",
            "interactive": {
                "type": "button",
                "body": {"text": text},
                "action": {
                    "buttons": [
                        {"type": "reply", "reply": {"id": b["id"], "title": b["title"][:20]}}
                        for b in buttons[:3]
                    ]
                }
            }
        })
    else:
        payload.update({"type": "text", "text": {"body": text}})

    r = requests.post(
        f"https://graph.facebook.com/{META_API}/{META_PHONE_ID}/messages",
        headers={"Authorization": f"Bearer {META_TOKEN}"},
        json=payload,
    )
    print(f"📥 Resposta do envio: {r.status_code} - {r.text}")
    return r.ok


def _descobrir_pastas(service):
    resp = service.users().labels().list(userId="me").execute()
    pastas_encontradas = []
    for lb in resp.get("labels", []):
        nome = lb["name"]
        if nome.startswith(f"{LABEL}/"):
            pasta_nome = nome.split("/", 1)[1]
            pastas_encontradas.append((pasta_nome, nome))
    return sorted(pastas_encontradas)


def _query_limpeza(data_str):
    from datetime import datetime
    dt_limit = datetime.strptime(data_str.strip(), "%d/%m/%Y")
    query_date = dt_limit.strftime("%Y/%m/%d")
    return f"in:inbox before:{query_date}"


def _cmd_ajuda():
    texto = "🤖 *AUTOMAIL*\nComo posso ajudar?"
    list_rows = [
        {"id": "menu_acoes", "title": "⚡ Ações rápidas", "description": "Verificar, status, últimos"},
        {"id": "menu_lixeira", "title": "🗑️ Lixeira", "description": "Ver / recuperar recentes"},
        {"id": "menu_comandos", "title": "📋 Todos comandos", "description": "Lista completa"},
        {"id": "menu_config", "title": "⚙️ Configurações", "description": "Dias, horário e intervalo"},
    ]
    return texto, None, list_rows


def _dias_label(dias):
    d = sorted(set(dias or []))
    if d == [1, 2, 3, 4, 5]:
        return "Seg a Sex"
    if d == [1, 2, 3, 4, 5, 6]:
        return "Seg a Sáb"
    if d == [1, 2, 3, 4, 5, 6, 7]:
        return "Todos os dias"
    nomes = {1: "Seg", 2: "Ter", 3: "Qua", 4: "Qui", 5: "Sex", 6: "Sáb", 7: "Dom"}
    return ", ".join(nomes[i] for i in d if i in nomes) or "—"


def _cfg_rows():
    return [
        {"id": "cfg_menu_dias", "title": "📅 Dias", "description": "Seg–Sex, Seg–Sáb, todos"},
        {"id": "cfg_menu_ini", "title": "⏰ Hora início", "description": "Quando começa a verificar"},
        {"id": "cfg_menu_fim", "title": "⏰ Hora fim", "description": "Quando para de verificar"},
        {"id": "cfg_menu_int", "title": "⏱️ Intervalo", "description": "De quanto em quanto tempo"},
        {"id": "cfg_status", "title": "ℹ️ Status", "description": "Configuração vigente"},
        {"id": "cfg_sair", "title": "✅ Concluído", "description": "Sair das configurações"},
    ]


def _cmd_menu_config():
    cfg = load_schedule()
    texto = (
        f"⚙️ *CONFIGURAÇÕES*\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"📅 Dias: {_dias_label(cfg.get('dias', []))}\n"
        f"⏰ Horário: {cfg.get('hora_inicio')} às {cfg.get('hora_fim')}\n"
        f"⏱️ Intervalo: {cfg.get('intervalo_min')} min\n"
        f"🤖 Manual: sempre disponível\n\n"
        f"Escolha o que ajustar:"
    )
    return texto, None, _cfg_rows()


def _menu_config_continuar(confirmacao):
    """Confirma o ajuste e REABRE o menu para emendar outro ajuste ou sair."""
    cfg = load_schedule()
    texto = (
        f"{confirmacao}\n\n"
        f"⚙️ *CONFIGURAÇÕES*\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"📅 Dias: {_dias_label(cfg.get('dias', []))}\n"
        f"⏰ Horário: {cfg.get('hora_inicio')} às {cfg.get('hora_fim')}\n"
        f"⏱️ Intervalo: {cfg.get('intervalo_min')} min\n\n"
        f"Escolha outro ajuste ou conclua:"
    )
    return texto, None, _cfg_rows()


def _cmd_menu_acoes():
    texto = "⚡ *AÇÕES RÁPIDAS*"
    buttons = [
        {"id": "cmd_verificar", "title": "🔄 Analisar agora"},
        {"id": "cmd_status", "title": "📊 Ver status"},
        {"id": "cmd_ultimos::5", "title": "📥 Últimos 5"},
    ]
    return texto, buttons, None


def _cmd_menu_comandos():
    texto = "📋 Escolha um comando na lista:"
    list_rows = [
        {"id": "cmd_verificar", "title": "🔄 Verificar", "description": "Analisa a caixa agora"},
        {"id": "cmd_status", "title": "📊 Status", "description": "Resumo das pastas"},
        {"id": "cmd_ultimos::5", "title": "📥 Últimos 5", "description": "Lista os 5 recentes"},
        {"id": "cmd_pesquisar_help", "title": "🔎 Pesquisar e Responder",
         "description": "Acha um email e responde"},
        {"id": "cmd_escrever", "title": "✍️ Escrever Novo",
         "description": "Email novo por texto ou voz"},
        {"id": "menu_lixeira", "title": "🗑️ Lixeira", "description": "Ver / recuperar recentes"},
        {"id": "cmd_naospam", "title": "✅ Não é spam", "description": "Tira do Spam (precisa termo)"},
        {"id": "cmd_mover_help", "title": "📁 Mover", "description": "Move email (termo + pasta)"},
        {"id": "cmd_arquivar_help", "title": "🗃️ Arquivar", "description": "Tira da entrada (precisa termo)"},
        {"id": "cmd_limpar_help", "title": "🧹 Limpar por data", "description": "Lixeira ou permanente"},
    ]
    return texto, None, list_rows


def _cmd_verificar():
    url = (f"https://api.github.com/repos/{GITHUB_REPO}"
           f"/actions/workflows/{GITHUB_WORKFLOW}/dispatches")
    r = requests.post(
        url,
        headers={"Authorization": f"token {GITHUB_PAT}",
                 "Accept": "application/vnd.github+json"},
        json={"ref": "main",
              "inputs": {"dry_run": "false", "origem": "manual"}},
    )
    if r.status_code in (200, 204):
        return "🔄 Análise disparada! Te aviso quando terminar.", None, None
    return f"⚠️ Falha ao disparar ({r.status_code})", None, None


def _cmd_status():
    s = _gmail()
    pastas = _descobrir_pastas(s)

    if not pastas:
        return "📊 *Status*\n━━━━━━━━━━━━━━━━━━\nNenhuma pasta encontrada.", None, None

    linhas = []
    total = 0
    for nome_pasta, nome_label_completo in pastas:
        q = f'label:"{nome_label_completo}" -in:sent -in:chat'
        resp = s.users().messages().list(userId="me", q=q, maxResults=500).execute()
        count = len(resp.get("messages", []))
        linhas.append(f"• {nome_pasta}: {count}")
        total += count

    texto = f"📊 *Status* (total: {total})\n━━━━━━━━━━━━━━━━━━\n" + "\n".join(linhas)
    return texto, None, None


def _cmd_pesquisar(termo):
    if not termo:
        return "✍️ Digite: pesquisar <termo>\nEx: pesquisar orçamento", None, None
    s = _gmail()
    q = f"{termo} -in:trash -in:sent -in:chat"
    resp = s.users().messages().list(userId="me", q=q, maxResults=10).execute()
    items = resp.get("messages", [])
    if not items:
        return f"🤷 Não achei nada com \"{termo}\".", None, None
    list_rows = []
    for m in items:
        full = s.users().messages().get(
            userId="me", id=m["id"], format="metadata",
            metadataHeaders=["From", "Subject", "Date"]).execute()
        hdr = {h["name"]: h["value"]
               for h in full.get("payload", {}).get("headers", [])}
        assunto = (hdr.get("Subject") or "(sem assunto)")[:24]
        remetente = (hdr.get("From") or "?")[:28]
        data = _fmt_data(hdr.get("Date", ""))
        list_rows.append({
            "id": f"pesq_resp::{m['id']}",
            "title": assunto,
            "description": f"{remetente} · {data}",
        })
    texto = (f"🔎 Achei {len(items)} email(s) com \"{termo}\".\n"
             f"Toque no que quiser responder:")
    return texto, None, list_rows


def _cmd_nao_spam(termo):
    s = _gmail()
    q = "in:spam"
    if termo:
        q += f" {termo}"
    mid = _latest(s, q)
    if not mid:
        return "🤷 Não achei no Spam com esse termo.", None, None
    spam_nativo = _label_id(s, "SPAM")
    spam_automail = _label_id(s, f"{LABEL}/Spam")
    aten_id = _label_id(s, f"{LABEL}/Atencao", create=True)
    remover = [lid for lid in (spam_nativo, spam_automail) if lid]
    _modify(s, mid, add=[aten_id, "INBOX"], remove=remover)
    return "✅ Tirado do Spam, devolvido pra entrada (AutoMail/Atencao).", None, None


def _cmd_mover(termo, pasta):
    s = _gmail()
    base = "-in:trash -in:sent -in:chat -in:spam"
    q = f"{termo} {base}" if termo else base
    mid = _latest(s, q)
    if not mid:
        return "🤷 Não achei com esse termo.", None, None
    pai = _label_id(s, LABEL, create=True)
    alvo = _label_id(s, f"{LABEL}/{pasta}", create=True)
    remove = []
    for nome in SUBPASTAS:
        lid = _label_id(s, f"{LABEL}/{nome}")
        if lid and lid != alvo:
            remove.append(lid)
    _modify(s, mid, add=[alvo, pai], remove=remove)
    _sync_spam_nativo(s, mid, pasta.lower() == "spam")
    return f"✅ Movido para {LABEL}/{pasta}.", None, None


def _cmd_arquivar(termo):
    s = _gmail()
    base = "-in:trash -in:sent -in:chat -in:spam"
    q = f"{termo} {base}" if termo else base
    mid = _latest(s, q)
    if not mid:
        return "🤷 Não achei com esse termo.", None, None
    _modify(s, mid, remove=["INBOX"])
    return "✅ Arquivado.", None, None


def _cmd_ultimos(n, wa_id):
    s = _gmail()
    labels_resp = s.users().labels().list(userId="me").execute()
    id2name = {lb["id"]: lb["name"] for lb in labels_resp.get("labels", [])}
    pai = _label_id(s, LABEL)
    if not pai:
        return "🤷 Nenhuma pasta AutoMail encontrada ainda.", None, None
    resp = s.users().messages().list(userId="me", labelIds=[pai],
                                     maxResults=int(n)).execute()
    items = resp.get("messages", [])
    if not items:
        return "🤷 Nenhum e-mail recente.", None, None
    for m in items:
        full = s.users().messages().get(
            userId="me", id=m["id"], format="metadata",
            metadataHeaders=["From", "Subject", "Date"]).execute()
        hdr = {h["name"]: h["value"]
               for h in full.get("payload", {}).get("headers", [])}
        de = hdr.get("From", "?")
        assunto = hdr.get("Subject", "?")
        if len(assunto) > 80:
            assunto = assunto[:77] + "..."
        data = _fmt_data(hdr.get("Date", ""))
        pasta_nome = "AutoMail"
        for lid in full.get("labelIds", []):
            nome = id2name.get(lid, "")
            if nome.lower().startswith("automail/") and "/" in nome:
                pasta_nome = nome.split("/", 1)[1]
                break
        emoji = _EMOJI_PASTA.get(pasta_nome, "📁")
        texto = (
            f"{emoji} *{pasta_nome.upper()}*\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"*De:* {de}\n"
            f"*Assunto:* {assunto}\n"
            f"*Data:* {data}"
        )
        buttons = [
            {"id": f"seguro::{de}", "title": "✅ Marcar Seguro"},
            {"id": f"spam_remetente::{de}", "title": "🚫 Bloquear Remetente"},
            {"id": f"responder::{m['id']}", "title": "✉️ Responder"},
        ]
        send_wa(wa_id, texto, buttons=buttons)
    return None, None, None


def _cmd_limpar(data_str):
    try:
        from datetime import datetime
        datetime.strptime(data_str.strip(), "%d/%m/%Y")
    except ValueError:
        return "❌ Data inválida. Use dd/mm/aaaa. Ex: limpar 01/01/2024", None, None
    s = _gmail()
    q = _query_limpeza(data_str)
    resp = s.users().messages().list(userId="me", q=q, maxResults=500).execute()
    ids = resp.get("messages", [])
    if not ids:
        return f"🤷 Nenhum email na caixa de entrada antes de {data_str}.", None, None
    confirm_texto = (
        f"⚠️ *ATENÇÃO*\n"
        f"Encontrei {len(ids)} emails DA CAIXA DE ENTRADA anteriores a {data_str}.\n"
        f"(Inclui emails NÃO classificados — o backlog antigo.)\n\n"
        f"Como deseja excluir?"
    )
    buttons = [
        {"id": f"limpar_trash::{data_str}", "title": "♻️ Ir pra Lixeira"},
        {"id": f"limpar_perm::{data_str}", "title": "💀 Exclusão Permanente"},
        {"id": "cancelar", "title": "❌ Cancelar"},
    ]
    return confirm_texto, buttons, None


def _executar_limpar(data_str, modo):
    s = _gmail()
    q = _query_limpeza(data_str)
    total = 0
    page = None
    while True:
        kwargs = {"pageToken": page} if page else {}
        resp = s.users().messages().list(
            userId="me", q=q, maxResults=500, **kwargs).execute()
        total += len(resp.get("messages", []))
        page = resp.get("nextPageToken")
        if not page:
            break
    if total == 0:
        return f"🤷 Nenhum email na caixa de entrada antes de {data_str}.", None, None
    r = requests.post(
        f"https://api.github.com/repos/{GITHUB_REPO}"
        f"/actions/workflows/cleanup.yml/dispatches",
        headers={"Authorization": f"token {GITHUB_PAT}",
                 "Accept": "application/vnd.github+json"},
        json={"ref": "main", "inputs": {"date": data_str, "mode": modo}},
    )
    if r.status_code in (200, 204):
        emoji = "♻️" if modo == "trash" else "💀"
        modo_txt = "Lixeira" if modo == "trash" else "Permanente"
        return (
            f"🔄 *Exclusão agendada*\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"{total} emails anteriores a {data_str}\n"
            f"Modo: {modo_txt} {emoji}\n\n"
            f"Vou te avisar aqui quando concluir."
        ), None, None
    return f"⚠️ Falha ao agendar ({r.status_code})", None, None


def _cmd_lixeira(termo=""):
    s = _gmail()
    q = "in:trash"
    if termo:
        q += f" {termo}"
    resp = s.users().messages().list(userId="me", q=q, maxResults=10).execute()
    items = resp.get("messages", [])
    if not items:
        return "🗑️ Lixeira vazia (ou sem resultados pro termo).", None, None
    list_rows = []
    for i, m in enumerate(items[:10]):
        full = s.users().messages().get(
            userId="me", id=m["id"], format="metadata",
            metadataHeaders=["From", "Subject", "Date"]).execute()
        hdr = {h["name"]: h["value"]
               for h in full.get("payload", {}).get("headers", [])}
        assunto = hdr.get("Subject", "?")[:24]
        remetente = hdr.get("From", "?")[:20]
        list_rows.append({
            "id": f"lixeira_item::{m['id']}",
            "title": f"{i+1}. {assunto}",
            "description": remetente,
        })
    texto = ("🗑️ Os 10 mais recentes da lixeira.\n"
             "Lista completa e exclusão definitiva: abra o Gmail.")
    return texto, None, list_rows


def _cmd_lixeira_item(msg_id):
    s = _gmail()
    full = s.users().messages().get(
        userId="me", id=msg_id, format="metadata",
        metadataHeaders=["From", "Subject", "Date"]).execute()
    hdr = {h["name"]: h["value"]
           for h in full.get("payload", {}).get("headers", [])}
    texto = (
        f"🗑️ *Item selecionado*\n"
        f"*De:* {hdr.get('From', '?')}\n"
        f"*Assunto:* {hdr.get('Subject', '?')[:60]}"
    )
    buttons = [
        {"id": f"lixeira_recuperar::{msg_id}", "title": "♻️ Recuperar"},
        {"id": "cmd_lixeira", "title": "↩️ Voltar"},
    ]
    return texto, buttons, None


def handle_button_click(button_id: str, wa_id: str):
    parts = button_id.split("::")
    tipo = parts[0]
    valor = "::".join(parts[1:]) if len(parts) > 1 else ""

    if tipo == "menu_acoes":
        return _cmd_menu_acoes()
    if tipo == "menu_lixeira":
        return _cmd_lixeira()
    if tipo == "menu_comandos":
        return _cmd_menu_comandos()
    if tipo == "menu_config":
        return _cmd_menu_config()
    if tipo == "cancelar":
        return "ℹ️ Ação cancelada.", None, None

    # ---- Configurações: sub-listas, gravação e menu reaberto ----
    if tipo == "cfg_sair":
        return ("👍 Configurações salvas. Para mudar de novo: ajuda → Configurações.",
                None, None)
    if tipo == "cfg_menu_dias":
        rows = [
            {"id": "cfg_dias::1,2,3,4,5", "title": "Seg a Sex", "description": "Dias úteis"},
            {"id": "cfg_dias::1,2,3,4,5,6", "title": "Seg a Sáb", "description": "Inclui sábado"},
            {"id": "cfg_dias::1,2,3,4,5,6,7", "title": "Todos os dias", "description": "Inclui domingo"},
        ]
        return "📅 Quais dias verificar?", None, rows
    if tipo == "cfg_menu_ini":
        rows = [{"id": f"cfg_ini::{h:02d}:00", "title": f"{h:02d}:00",
                 "description": "Início das verificações"} for h in range(6, 13)]
        return "⏰ A que horas começar?", None, rows
    if tipo == "cfg_menu_fim":
        horas = ["12:00", "14:00", "16:00", "17:00", "18:00",
                 "18:30", "19:00", "20:00", "21:00", "22:00"]
        rows = [{"id": f"cfg_fim::{h}", "title": h,
                 "description": "Fim das verificações"} for h in horas]
        return "⏰ A que horas parar?", None, rows
    if tipo == "cfg_menu_int":
        rows = [{"id": f"cfg_int::{m}", "title": f"{m} min",
                 "description": "Intervalo entre verificações"}
                for m in (15, 30, 45, 60, 90, 120, 180, 240)]
        return "⏱️ De quanto em quanto tempo?", None, rows
    if tipo == "cfg_dias":
        try:
            dias = sorted({int(x) for x in valor.split(",") if x.strip()})
        except Exception:
            return _menu_config_continuar("⚠️ Valor inválido.")
        if not dias or any(d < 1 or d > 7 for d in dias):
            return _menu_config_continuar("⚠️ Dias inválidos.")
        cfg = load_schedule()
        cfg["dias"] = dias
        cfg["ultimo_disparo"] = ""
        save_schedule(cfg)
        return _menu_config_continuar(f"✅ Dias: {_dias_label(dias)}.")
    if tipo in ("cfg_ini", "cfg_fim"):
        if not re.match(r"^\d{2}:\d{2}$", valor):
            return _menu_config_continuar("⚠️ Hora inválida.")
        cfg = load_schedule()
        if tipo == "cfg_ini":
            cfg["hora_inicio"] = valor
        else:
            cfg["hora_fim"] = valor
        if cfg["hora_inicio"] >= cfg["hora_fim"]:
            return _menu_config_continuar(
                "⚠️ O início precisa ser antes do fim. Ajuste o outro campo.")
        cfg["ultimo_disparo"] = ""
        save_schedule(cfg)
        return _menu_config_continuar(
            f"✅ Horário: {cfg['hora_inicio']} às {cfg['hora_fim']}.")
    if tipo == "cfg_int":
        try:
            m = int(valor)
        except Exception:
            return _menu_config_continuar("⚠️ Valor inválido.")
        if m < 15:
            return _menu_config_continuar("⚠️ Mínimo de 15 min (limite da Vercel).")
        cfg = load_schedule()
        cfg["intervalo_min"] = m
        cfg["ultimo_disparo"] = ""
        save_schedule(cfg)
        return _menu_config_continuar(f"✅ Intervalo: {m} min.")
    if tipo == "cfg_status":
        cfg = load_schedule()
        return (
            f"ℹ️ *Configuração vigente*\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"📅 {_dias_label(cfg.get('dias', []))}\n"
            f"⏰ {cfg.get('hora_inicio')} às {cfg.get('hora_fim')}\n"
            f"⏱️ a cada {cfg.get('intervalo_min')} min\n"
            f"🤖 verificar manual: sempre disponível"
        ), None, None

    if tipo == "cmd_verificar":
        return _cmd_verificar()
    if tipo == "cmd_status":
        return _cmd_status()
    if tipo.startswith("cmd_ultimos"):
        n = valor or "5"
        return _cmd_ultimos(n, wa_id)
    if tipo == "cmd_lixeira":
        return _cmd_lixeira()
    if tipo == "cmd_escrever":
        return _cmd_escrever_inicio(wa_id)

    if tipo == "cmd_naospam":
        return "✍️ Digite: nao e spam <termo>\nEx: nao e spam nubank", None, None
    if tipo == "cmd_mover_help":
        return "✍️ Digite: mover <termo> para <pasta>\nEx: mover nubank para Bancos", None, None
    if tipo == "cmd_arquivar_help":
        return "✍️ Digite: arquivar <termo>\nEx: arquivar promo", None, None
    if tipo == "cmd_limpar_help":
        return "✍️ Digite: limpar <dd/mm/aaaa>\nEx: limpar 31/12/2020", None, None
    if tipo == "cmd_pesquisar_help":
        return "✍️ Digite: pesquisar <termo>\nEx: pesquisar orçamento", None, None

    if tipo == "limpar_trash":
        return _executar_limpar(valor, "trash")
    if tipo == "limpar_perm":
        return _executar_limpar(valor, "perm")

    if tipo.startswith("lixeira_item"):
        return _cmd_lixeira_item(valor)
    if tipo.startswith("lixeira_recuperar"):
        msg_id = valor
        s = _gmail()
        try:
            _modify(s, msg_id, add=["INBOX"], remove=["TRASH"])
            return "✅ Email recuperado da lixeira!", None, None
        except Exception as e:
            return f"❌ Erro: {str(e)[:50]}", None, None

    if tipo == "pesq_resp":
        return _cmd_responder_inicio(valor, wa_id)
    if tipo == "responder":
        return _cmd_responder_inicio(valor, wa_id)

    if tipo == "contato_ok":
        pend = _pending_get(wa_id)
        if not pend:
            return "⚠️ Nada pendente. Comece de novo com Escrever Novo.", None, None
        pend["para"] = valor
        return _pos_para(wa_id, pend)

    if tipo == "conf_enviar":
        pend = _pending_get(wa_id)
        if not pend:
            return "⚠️ Nada pendente para enviar. Comece de novo.", None, None
        _pending_clear(wa_id)
        try:
            if pend.get("modo") == "reply":
                de, assunto = _enviar_resposta(pend["msg_id"], pend.get("texto", ""))
                return (f"✅ *Resposta enviada*\n"
                        f"━━━━━━━━━━━━━━━━━━\n"
                        f"*Para:* {de}\n"
                        f"*Assunto:* {assunto[:60]}"), None, None
            de, assunto = _enviar_novo(pend.get("para", ""),
                                       pend.get("assunto", ""),
                                       pend.get("texto", ""))
            return (f"✅ *E-mail enviado*\n"
                    f"━━━━━━━━━━━━━━━━━━\n"
                    f"*Para:* {de}\n"
                    f"*Assunto:* {assunto[:60]}"), None, None
        except Exception as e:
            return f"⚠️ Falha ao enviar: {str(e)[:80]}", None, None

    if tipo == "conf_cancelar":
        _pending_clear(wa_id)
        return "ℹ️ Cancelado. Nada foi enviado.", None, None

    if tipo == "conf_editar":
        pend = _pending_get(wa_id)
        if not pend:
            return "⚠️ Nada pendente para editar.", None, None
        if pend.get("modo") == "reply":
            pend["etapa"] = "reply_editar"
            _pending_set(wa_id, pend)
            return ("✏️ Mande o novo texto da resposta (texto ou voz).\n"
                    "Depois você confere de novo antes de enviar."), None, None
        buttons = [
            {"id": "edit_para", "title": "👤 Para"},
            {"id": "edit_assunto", "title": "📝 Assunto"},
            {"id": "edit_msg", "title": "💬 Mensagem"},
        ]
        return "✏️ O que quer corrigir?", buttons, None

    if tipo in ("edit_para", "edit_assunto", "edit_msg"):
        pend = _pending_get(wa_id)
        if not pend:
            return "⚠️ Nada pendente para editar.", None, None
        mapa = {"edit_para": ("editar_para", "*Para quem?* (e-mail ou nome, texto ou voz)"),
                "edit_assunto": ("editar_assunto", "*Qual o novo assunto?* (texto ou voz)"),
                "edit_msg": ("editar_msg", "*Mande a nova mensagem.* (texto ou voz)")}
        etapa, pergunta = mapa[tipo]
        pend["etapa"] = etapa
        _pending_set(wa_id, pend)
        return f"✏️ {pergunta}", None, None

    if tipo == "seguro":
        sender = valor
        rules = load_rules()
        if sender not in rules.get("trusted_senders", []):
            rules.setdefault("trusted_senders", []).append(sender)
            save_rules(rules)
        return f"✅ {sender} marcado como CONFIÁVEL.", None, None

    if tipo == "spam_remetente":
        sender = valor
        confirm_texto = (
            f"🚫 Bloquear TODOS os futuros emails de:\n*{sender}*?\n\n"
            f"Cria regra permanente e economiza créditos de IA."
        )
        confirm_buttons = [
            {"id": f"confirmar_spam::{sender}", "title": "✅ Sim, Bloquear"},
            {"id": "cancelar", "title": "❌ Cancelar"},
        ]
        return confirm_texto, confirm_buttons, None

    if tipo == "confirmar_spam":
        sender = valor
        rules = load_rules()
        if sender not in rules.get("blocked_senders", []):
            rules.setdefault("blocked_senders", []).append(sender)
            save_rules(rules)
        return f"🚫 {sender} BLOQUEADO permanentemente.", None, None

    if tipo == "mover_pasta":
        msg_id = valor
        s = _gmail()
        pastas = _descobrir_pastas(s)
        emoji_map = {
            "Atencao": "🙋", "Seguranca": "🔒", "Financeiro": "💰",
            "Bancos": "🏦", "Pessoal": "👤", "Trabalho": "🛠️",
            "Outros": "📁", "Respostas": "✉️", "Contas": "🧾", "Vagas": "💼",
        }
        list_rows = []
        for nome_pasta, _ in pastas:
            if nome_pasta.lower() == "spam":
                continue
            emoji = emoji_map.get(nome_pasta, "📁")
            list_rows.append({
                "id": f"exec_move::{msg_id}::{nome_pasta}",
                "title": f"{emoji} {nome_pasta}",
                "description": f"Mover para {nome_pasta}",
            })
        return "📁 Para qual pasta?", None, list_rows

    if tipo == "exec_move":
        subparts = valor.split("::")
        msg_id = subparts[0]
        pasta = subparts[1] if len(subparts) > 1 else "Atencao"
        s = _gmail()
        pai = _label_id(s, LABEL)
        alvo = _label_id(s, f"{LABEL}/{pasta}", create=True)
        remove = []
        for nome in SUBPASTAS:
            lid = _label_id(s, f"{LABEL}/{nome}")
            if lid and lid != alvo:
                remove.append(lid)
        _modify(s, msg_id, add=[alvo], remove=remove)
        _sync_spam_nativo(s, msg_id, pasta.lower() == "spam")
        return f"✅ Movido para {LABEL}/{pasta}.", None, None

    return None


class handler(BaseHTTPRequestHandler):
    def _resp(self, code, body=""):
        self.send_response(code)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(body.encode() if isinstance(body, str) else body)

    def do_GET(self):
        qs = parse_qs(urlparse(self.path).query)
        mode = qs.get("hub.mode", [""])[0]
        token = qs.get("hub.verify_token", [""])[0]
        challenge = qs.get("hub.challenge", [""])[0]
        if mode == "subscribe" and token == VERIFY_TOKEN:
            self._resp(200, challenge)
        else:
            self._resp(403, "forbidden")

    def do_POST(self):
        print("🔔 POST recebido!")
        try:
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length)
            data = json.loads(body)
            print("📦 Dados recebidos:", json.dumps(data))
        except Exception as e:
            print("❌ Erro ao ler body:", e)
            self._resp(200, "ok")
            return

        try:
            entry = data["entry"][0]["changes"][0]["value"]
            print("📝 Entry:", json.dumps(entry))
        except Exception as e:
            print("❌ Erro ao extrair entry:", e)
            self._resp(200, "ok")
            return

        if "messages" not in entry:
            print("⚠️ Sem 'messages' no entry")
            self._resp(200, "ok")
            return

        msg = entry["messages"][0]
        wa_id = msg.get("from")
        msg_type = msg.get("type", "text")

        if msg_type == "interactive":
            interactive = msg.get("interactive", {})
            button_reply = interactive.get("button_reply", {})
            list_reply = interactive.get("list_reply", {})
            clicked_id = button_reply.get("id") or list_reply.get("id") or ""
            print(f"👆 Clique: {clicked_id}")
            result = handle_button_click(clicked_id, wa_id)
            if result:
                reply_text, reply_buttons, reply_list = result
                if reply_text:
                    success = send_wa(wa_id, reply_text,
                                      buttons=reply_buttons,
                                      list_items=reply_list)
                    print(f"✅ Envio realizado? {success}")
            self._resp(200, "ok")
            return

        voz = False
        if msg_type == "audio":
            media_id = (msg.get("audio") or {}).get("id", "")
            if not media_id:
                self._resp(200, "ok")
                return
            try:
                conteudo, mime = _baixar_audio_wa(media_id)
                texto = _transcrever_audio(conteudo, mime)
            except Exception as e:
                send_wa(wa_id,
                        f"⚠️ Não consegui entender o áudio: {str(e)[:120]}\n"
                        f"Tente de novo ou digite o comando.")
                self._resp(200, "ok")
                return
            if not texto:
                send_wa(wa_id, "🎙️ Não entendi nada no áudio. Tente de novo.")
                self._resp(200, "ok")
                return
            send_wa(wa_id, f"🎙️ Ouvi: \"{texto}\"")
            voz = True
        elif msg_type == "text":
            texto = (msg.get("text") or {}).get("body", "").strip()
        else:
            print(f"⚠️ Tipo de mensagem não suportado: {msg_type}")
            self._resp(200, "ok")
            return

        print(f"👤 wa_id: {wa_id} | 💬 text: '{texto}' | voz: {voz}")

        if not texto:
            print("⚠️ Texto vazio, ignorando")
            self._resp(200, "ok")
            return

        if _processar_entrada(wa_id, texto, voz):
            self._resp(200, "ok")
            return

        stripped = texto.strip()
        t = stripped.lower()
        tn = _norm_cmd(t)
        reply_result = None

        if tn in ("ajuda", "help", "?"):
            reply_result = _cmd_ajuda()
        elif tn.startswith("verificar"):
            reply_result = _cmd_verificar()
        elif tn.startswith("status"):
            reply_result = _cmd_status()
        elif tn.startswith(("nao e spam", "nao eh spam")):
            prefix_len = len("nao e spam") if tn.startswith("nao e spam") else len("nao eh spam")
            termo = stripped[prefix_len:].strip()
            reply_result = _cmd_nao_spam(termo)
        elif re.match(r"^mover (.+?) para ([\w\- ]+)$", t):
            m = re.match(r"mover (.+?) para ([\w\- ]+)", t)
            pasta = _sem_acento(m.group(2).strip()).title().replace(" ", "")
            reply_result = _cmd_mover(m.group(1).strip(), pasta)
        elif tn.startswith("arquivar"):
            reply_result = _cmd_arquivar(stripped[len("arquivar"):].strip())
        elif re.match(r"^ultimos (\d+)$", tn):
            m = re.match(r"ultimos (\d+)", tn)
            reply_result = _cmd_ultimos(m.group(1), wa_id)
        elif tn.startswith(("pesquisar", "buscar")):
            prefix_len = len("pesquisar") if tn.startswith("pesquisar") else len("buscar")
            termo = stripped[prefix_len:].strip()
            reply_result = _cmd_pesquisar(termo)
        elif _parse_compose_nl(tn):
            nome, assunto, mensagem = _parse_compose_nl(tn)
            reply_result = _cmd_escrever_inicio(wa_id, nome, assunto, mensagem)
        elif tn.startswith("escrever"):
            reply_result = _cmd_escrever_inicio(wa_id)
        elif tn.startswith(("configuracoes", "config")):
            reply_result = _cmd_menu_config()
        elif tn.startswith("limpar"):
            data_arg = stripped[len("limpar"):].strip()
            reply_result = _cmd_limpar(data_arg)
        elif tn == "lixeira":
            reply_result = _cmd_lixeira()
        elif tn.startswith("lixeira ") and len(tn) > 8:
            termo = stripped[len("lixeira"):].strip()
            reply_result = _cmd_lixeira(termo)
        else:
            reply_result = _cmd_ajuda()

        if reply_result:
            reply_text, reply_buttons, reply_list = reply_result
            print(f"🤖 Reply gerado: {(reply_text or '')[:50]}...")
            if reply_text:
                success = send_wa(wa_id, reply_text,
                                  buttons=reply_buttons,
                                  list_items=reply_list)
                print(f"✅ Envio realizado? {success}")

        self._resp(200, "ok")
