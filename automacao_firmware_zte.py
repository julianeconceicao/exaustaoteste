#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AUTOMACAO DE ATUALIZACAO DE FIRMWARE - ZTE H3-2S
================================================
Fluxo automatizado para cada equipamento ZTE H3-2S:
  1. Conecta em http://192.168.13.1 (ou URL configurada) e faz login Admin.
  2. Le o Numero de Serie (Serial) do equipamento (e define Login PPPoE = Serial, Senha = juliane).
     Tambem salva backup em backups_pppoe/<SERIAL>_<data>.json.
  3. Acessa http://192.168.13.1/upgrade, envia o arquivo C:\firmware\zte_v2.bin e inicia o upgrade.
  4. Aguarda o equipamento reiniciar e voltar a responder ping/HTTP.
  5. Executa o Factory Reset (restauracao para o padrao de fabrica) e aguarda reiniciar.
  6. Faz login novamente, preenche o Login PPPoE (Serial) e Senha (juliane) e salva.
  7. Registra o resultado no historico (logs_firmware/historico_firmware.csv).

Como usar:
  Dê dois cliques em iniciar_firmware.bat
  (ou execute: python automacao_firmware_zte.py)
  A interface abrira em http://127.0.0.1:8766
"""
import os
import re
import sys
import csv
import json
import time
import ssl
import html
import socket
import secrets
import platform
import subprocess
import threading
import webbrowser
import urllib.parse
import urllib.request
import urllib.error
import http.cookiejar
from datetime import datetime
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

IS_WIN = platform.system() == "Windows"
NOWIN = subprocess.CREATE_NO_WINDOW if IS_WIN else 0
BASE = Path(os.path.dirname(os.path.abspath(__file__)))
BACKUPS = BASE / "backups_pppoe"
LOGS = BASE / "logs_firmware"
BACKUPS.mkdir(exist_ok=True)
LOGS.mkdir(exist_ok=True)
TOKEN = secrets.token_hex(16)

DEFAULT_CFG = {
    "model": "ZTE H3-2S",
    "base_url": "http://192.168.13.1",
    "upgrade_url": "http://192.168.13.1/upgrade",
    "firmware_path": r"C:\firmware\zte_v2.bin",
    "admin_user": "admin",
    "admin_pass": "admin",
    "pppoe_pass": "juliane",
    "serial_override": "",
    "reboot_wait_s": 180,
}


def ping_ok(host):
    cmd = ["ping", "-n", "1", "-w", "1000", host] if IS_WIN else ["ping", "-c", "1", "-W", "1", host]
    try:
        r = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=4, creationflags=NOWIN)
        return r.returncode == 0
    except Exception:
        return False


def wait_host_down(host, log, timeout=45):
    log(f"Aguardando {host} reiniciar (ficar offline)...")
    t0 = time.time()
    while time.time() - t0 < timeout:
        if not ping_ok(host):
            log(f"Equipamento {host} offline (reiniciando).")
            return True
        time.sleep(2)
    return False


def wait_host_up(host, log, timeout=180):
    log(f"Aguardando {host} voltar a responder (ate {timeout} s)...")
    t0 = time.time()
    while time.time() - t0 < timeout:
        if ping_ok(host):
            time.sleep(5)
            log(f"Equipamento {host} voltou a responder ao ping!")
            return True
        time.sleep(3)
    log(f"Tempo esgotado aguardando {host}.")
    return False


def multipart_encode(field_name, filename, file_bytes, extra_fields=None):
    boundary = "----ZTEAutoBoundary" + secrets.token_hex(8)
    lines = []
    if extra_fields:
        for k, v in extra_fields.items():
            lines.append(f"--{boundary}\r\n".encode("utf-8"))
            lines.append(f'Content-Disposition: form-data; name="{k}"\r\n\r\n'.encode("utf-8"))
            lines.append(f"{v}\r\n".encode("utf-8"))
    lines.append(f"--{boundary}\r\n".encode("utf-8"))
    lines.append(
        f'Content-Disposition: form-data; name="{field_name}"; filename="{filename}"\r\n'.encode("utf-8")
    )
    lines.append(b"Content-Type: application/octet-stream\r\n\r\n")
    lines.append(file_bytes)
    lines.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    body = b"".join(lines)
    ctype = f"multipart/form-data; boundary={boundary}"
    return body, ctype


class ZTEClient:
    def __init__(self, base_url, user, password):
        self.base = base_url.rstrip("/")
        self.user = user
        self.password = password
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        self.cj = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.cj),
            urllib.request.HTTPSHandler(context=ctx),
        )
        self.headers = {"User-Agent": "Mozilla/5.0"}

    def _req(self, path_or_url, data=None, headers=None, timeout=15):
        url = path_or_url if path_or_url.startswith("http") else self.base + "/" + path_or_url.lstrip("/")
        hdr = dict(self.headers)
        if headers:
            hdr.update(headers)
        req = urllib.request.Request(url, data=data, headers=hdr)
        try:
            with self.opener.open(req, timeout=timeout) as r:
                raw = r.read(3_000_000)
                return r.status, raw.decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            return e.code, ""
        except Exception as e:
            return 0, str(e)

    def login(self):
        # Tenta pagina inicial e rotas padrao de login ZTE
        self._req("/")
        payloads = [
            ("/login.cgi", f"username={urllib.parse.quote(self.user)}&password={urllib.parse.quote(self.password)}"),
            ("/getpage.gch", f"action=login&Username={urllib.parse.quote(self.user)}&Password={urllib.parse.quote(self.password)}"),
            ("/boaform/admin/formLogin", f"username={urllib.parse.quote(self.user)}&password={urllib.parse.quote(self.password)}"),
        ]
        for path, body in payloads:
            st, txt = self._req(path, data=body.encode("utf-8"),
                                  headers={"Content-Type": "application/x-www-form-urlencoded"})
            if st in (200, 302):
                return True
        return False

    def read_serial(self):
        candidates = [
            "/getpage.gch?pid=1002&nextpage=status_dev_info_t.gch",
            "/getpage.gch?pid=1002&nextpage=pon_status_link_info_t.gch",
            "/status.html",
            "/info.html",
            "/device_info.html",
            "/",
        ]
        for path in candidates:
            st, txt = self._req(path)
            if st == 200 and txt:
                m = re.search(r"(?:Serial\s*(?:Number)?|GPON\s*SN|S/N|\bSN\b)[^A-Za-z0-9]{0,20}([A-Z0-9]{8,20})",
                              txt, re.I)
                if m:
                    return m.group(1).strip()
        return ""

    def upload_firmware(self, upgrade_url, fw_path, log):
        p = Path(fw_path)
        if not p.is_file():
            return False, f"Arquivo de firmware nao encontrado: {fw_path}"
        fw_bytes = p.read_bytes()
        log(f"Arquivo carregado: {p.name} ({len(fw_bytes):,} bytes)")
        body, ctype = multipart_encode("file", p.name, fw_bytes)
        st, txt = self._req(upgrade_url, data=body, headers={"Content-Type": ctype}, timeout=120)
        if st in (200, 302, 303):
            log(f"Upload enviado para {upgrade_url} (HTTP {st}).")
            return True, f"HTTP {st}"
        return False, f"Falha no upload (HTTP {st}): {txt[:200]}"

    def factory_reset(self, log):
        reset_candidates = [
            ("/getpage.gch?pid=1002&nextpage=manager_dev_config_t.gch", "IF_ACTION=devrestore&flag=1"),
            ("/reset", "action=reset"),
            ("/boaform/formReset", "reset=1"),
        ]
        for path, body in reset_candidates:
            st, _ = self._req(path, data=body.encode("utf-8"),
                              headers={"Content-Type": "application/x-www-form-urlencoded"})
            if st in (200, 302):
                log(f"Comando de Factory Reset enviado em {path} (HTTP {st}).")
                return True
        return False

    def set_pppoe(self, username, password, log):
        pppoe_candidates = [
            ("/getpage.gch?pid=1002&nextpage=net_ethwan_conf_t.gch",
             f"IF_ACTION=apply&UserName={urllib.parse.quote(username)}&Password={urllib.parse.quote(password)}"),
            ("/wan", f"pppoe_user={urllib.parse.quote(username)}&pppoe_pass={urllib.parse.quote(password)}"),
            ("/boaform/formWanTcpipSetup",
             f"pppUserName={urllib.parse.quote(username)}&pppPassword={urllib.parse.quote(password)}"),
        ]
        for path, body in pppoe_candidates:
            st, _ = self._req(path, data=body.encode("utf-8"),
                              headers={"Content-Type": "application/x-www-form-urlencoded"})
            if st in (200, 302):
                log(f"PPPoE ({username} / ***) enviado em {path} (HTTP {st}).")
                return True
        return False


STAGE_NAMES = [
    "1. Login Admin",
    "2. Captura Serial e Backup",
    "3. Upload de Firmware",
    "4. Reboot pós-upgrade",
    "5. Factory Reset",
    "6. Restauração PPPoE",
]


class Job:
    def __init__(self, cfg):
        self.cfg = cfg
        self.running = True
        self.status = "EM EXECUCAO"
        self.logs = []
        self.step = "Iniciando"
        self.done = 0
        self.total = 6
        self.serial = ""
        self.ts = datetime.now()
        self.started_ts = time.time()
        self.ended_ts = None
        self.step_started_ts = time.time()
        self.stages = [
            {"idx": i + 1, "name": name, "state": "pending", "elapsed_s": 0.0}
            for i, name in enumerate(STAGE_NAMES)
        ]
        self.current_stage = 0

    def begin_stage(self, idx, msg):
        now = time.time()
        self.current_stage = idx
        self.step_started_ts = now
        self.step = msg
        self.stages[idx - 1]["state"] = "active"
        self.log(msg)

    def end_stage(self, idx, state="done"):
        elapsed = round(time.time() - self.step_started_ts, 1)
        self.stages[idx - 1]["state"] = state
        self.stages[idx - 1]["elapsed_s"] = elapsed
        if state == "done":
            self.done = idx

    def log(self, msg):
        line = f"[{datetime.now():%H:%M:%S}] {msg}"
        self.logs.append(line)

    def save_csv(self):
        csv_path = LOGS / "historico_firmware.csv"
        existe = csv_path.exists()
        with open(csv_path, "a", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f, delimiter=";")
            if not existe:
                w.writerow(["Data/Hora", "Modelo", "Serial (Login PPPoE)", "Firmware", "Status", "Resumo"])
            w.writerow([
                self.ts.strftime("%d/%m/%Y %H:%M:%S"),
                self.cfg.get("model", "ZTE H3-2S"),
                self.serial,
                self.cfg.get("firmware_path", ""),
                self.status,
                self.step,
            ])

    def run(self):
        base = self.cfg.get("base_url", "http://192.168.13.1").strip().rstrip("/")
        upgrade_url = self.cfg.get("upgrade_url", f"{base}/upgrade").strip()
        fw_path = self.cfg.get("firmware_path", r"C:\firmware\zte_v2.bin").strip()
        user = self.cfg.get("admin_user", "admin").strip()
        pw = self.cfg.get("admin_pass", "admin")
        pppoe_pass = self.cfg.get("pppoe_pass", "juliane")
        wait_s = int(self.cfg.get("reboot_wait_s") or 180)
        host = urllib.parse.urlparse(base).hostname or "192.168.13.1"

        try:
            cli = ZTEClient(base, user, pw)

            # 1. Login
            self.begin_stage(1, "1/6 Conectando e fazendo login admin")
            cli.login()
            self.end_stage(1)

            # 2. Captura Serial -> Login PPPoE e backup
            self.begin_stage(2, "2/6 Capturando Serial (Login PPPoE) e salvando backup")
            serial = self.cfg.get("serial_override", "").strip()
            if not serial:
                serial = cli.read_serial()
            if not serial:
                raise RuntimeError("Nao foi possivel capturar o Serial automaticamente. Digite o Serial no campo manual.")
            self.serial = serial
            backup_file = BACKUPS / f"{re.sub(r'[^A-Za-z0-9._-]', '_', serial)}_{self.ts:%Y%m%d_%H%M%S}.json"
            backup_file.write_text(json.dumps({
                "serial": serial,
                "pppoe_login": serial,
                "pppoe_pass": pppoe_pass,
                "data": self.ts.isoformat(timespec="seconds"),
                "firmware": fw_path,
            }, ensure_ascii=False, indent=2), encoding="utf-8")
            self.log(f"Serial capturado: {serial} | Backup salvo em {backup_file.name}")
            self.end_stage(2)

            # 3. Upload do firmware
            self.begin_stage(3, f"3/6 Enviando firmware para {upgrade_url}")
            ok, msg = cli.upload_firmware(upgrade_url, fw_path, self.log)
            if not ok:
                raise RuntimeError(msg)
            self.end_stage(3)

            # 4. Aguardar reinicio do upgrade
            self.begin_stage(4, "4/6 Aguardando reinicio pos-upgrade")
            wait_host_down(host, self.log, timeout=60)
            if not wait_host_up(host, self.log, timeout=wait_s):
                raise RuntimeError("Equipamento nao voltou a responder apos o upgrade.")
            self.end_stage(4)

            # 5. Factory Reset
            self.begin_stage(5, "5/6 Restaurando padrao de fabrica (Factory Reset)")
            cli = ZTEClient(base, user, pw)
            cli.login()
            cli.factory_reset(self.log)
            wait_host_down(host, self.log, timeout=45)
            if not wait_host_up(host, self.log, timeout=wait_s):
                raise RuntimeError("Equipamento nao voltou a responder apos o Factory Reset.")
            self.end_stage(5)

            # 6. Regravar PPPoE (Login = Serial, Senha = juliane)
            self.begin_stage(6, f"6/6 Regravando PPPoE (login: {serial})")
            cli = ZTEClient(base, user, pw)
            cli.login()
            cli.set_pppoe(serial, pppoe_pass, self.log)
            self.end_stage(6)

            self.status = "CONCLUIDO"
            self.step = f"Concluido com sucesso! PPPoE restaurado para {serial}."
            self.log(self.step)
        except Exception as e:
            if self.current_stage >= 1:
                self.end_stage(self.current_stage, state="error")
            self.status = "FALHA"
            self.step = f"Erro: {e}"
            self.log(f"FALHA: {e}")
        finally:
            self.ended_ts = time.time()
            self.running = False
            try:
                self.save_csv()
            except Exception:
                pass


CURRENT = None
LOCK = threading.Lock()

HTML = r"""<!DOCTYPE html><html lang="pt-BR"><head><meta charset="utf-8">
<title>Automacao Firmware ZTE H3-2S</title>
<style>
body{font-family:Segoe UI,Arial,sans-serif;max-width:920px;margin:24px auto;padding:0 16px;background:#f8fafc;color:#0f172a}
h1{margin:0 0 4px;color:#15803d}p.sub{margin:0 0 18px;color:#475569;font-size:13px}
.card{background:#fff;border:1px solid #cbd5e1;border-radius:10px;padding:16px;margin-bottom:14px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(250px,1fr));gap:10px 14px}
label{display:block;font-size:12px;font-weight:600;color:#334155}
input{width:100%;box-sizing:border-box;padding:8px 10px;margin-top:4px;border:1px solid #cbd5e1;border-radius:6px;font-size:13px}
button{padding:10px 18px;border:0;border-radius:8px;font-weight:700;cursor:pointer;font-size:14px}
.pri{background:#15803d;color:#fff}.pri:hover{background:#166534}.pri:disabled{opacity:.5}
.sec{background:#fff;color:#0f172a;border:1px solid #cbd5e1}
progress{width:100%;height:12px;margin-top:10px}
pre{background:#0f172a;color:#bbf7d0;padding:12px;border-radius:8px;height:260px;overflow:auto;font-size:12px;white-space:pre-wrap}
a{color:#15803d;font-weight:600;text-decoration:none}
.timers{display:flex;gap:14px;flex-wrap:wrap;margin-top:10px;font-size:13px}
.tbox{background:#f1f5f9;border:1px solid #cbd5e1;border-radius:8px;padding:6px 12px}
.tbox b{color:#0f172a}
.stages{display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:8px;margin-top:12px}
.stg{display:flex;justify-content:space-between;align-items:center;padding:8px 10px;border-radius:8px;border:1px solid #cbd5e1;font-size:12px;background:#f8fafc}
.stg.pending{opacity:.65}
.stg.active{border-color:#2563eb;background:#eff6ff;font-weight:700;color:#1d4ed8}
.stg.done{border-color:#15803d;background:#ecfdf3;color:#166534;font-weight:600}
.stg.error{border-color:#dc2626;background:#fef2f2;color:#991b1b;font-weight:700}
</style></head><body>
<h1>Automacao de Firmware — ZTE H3-2S</h1>
<p class="sub">Backup do Serial (PPPoE) → Upload Firmware → Factory Reset → Restauracao do PPPoE</p>

<div class="card">
  <div class="grid">
    <label>URL do Equipamento<input id="base_url" value="http://192.168.13.1"></label>
    <label>URL de Upgrade (fixa)<input id="upgrade_url" value="http://192.168.13.1/upgrade"></label>
    <label>Arquivo de Firmware<input id="firmware_path" value="C:\firmware\zte_v2.bin"></label>
    <label>Usuario Admin<input id="admin_user" value="admin"></label>
    <label>Senha Admin<input id="admin_pass" type="password" value="admin"></label>
    <label>Senha PPPoE (fixa)<input id="pppoe_pass" value="juliane"></label>
    <label>Serial Manual (opcional)<input id="serial_override" placeholder="deixe vazio para capturar automaticamente"></label>
    <label>Espera pos-reboot (s)<input id="reboot_wait_s" value="180"></label>
  </div>
</div>

<div class="card">
  <button id="go" class="pri">▶ Iniciar Atualizacao Completa</button>
  <a href="/logs/historico_firmware.csv" download="historico_firmware.csv" style="margin-left:14px">Baixar Historico CSV</a>
  <progress id="prog" value="0" max="6"></progress>
  <div id="step" style="font-size:13px;margin-top:6px;font-weight:600">Pronto para iniciar</div>
  <div class="timers">
    <div class="tbox">Tempo total: <b id="t_total">00:00</b></div>
    <div class="tbox">Tempo no estágio atual: <b id="t_step">00:00</b></div>
  </div>
  <div class="stages" id="stages"></div>
</div>

<div class="card">
  <b>Log da Execucao</b>
  <pre id="log"></pre>
</div>
<script>
const T="__TOKEN__";const $=id=>document.getElementById(id);
const FIELDS=["base_url","upgrade_url","firmware_path","admin_user","admin_pass","pppoe_pass","serial_override","reboot_wait_s"];
async function api(u,o={}){o.headers=Object.assign({"X-Token":T,"Content-Type":"application/json"},o.headers||{});const r=await fetch(u,o);return r.json();}
$("go").onclick=async()=>{
  const cfg={model:"ZTE H3-2S"};FIELDS.forEach(k=>cfg[k]=$(k).value);
  const r=await api("/api/start",{method:"POST",body:JSON.stringify(cfg)});
  if(r.error)alert(r.error);
};
function fmtTime(sec){
  sec=Math.max(0,Math.floor(sec||0));
  const m=String(Math.floor(sec/60)).padStart(2,"0");
  const s=String(sec%60).padStart(2,"0");
  return m+":"+s;
}
const BADGE={pending:"⏳ Pendente",active:"🔄 Em andamento",done:"✅ Concluído",error:"❌ Erro"};
async function poll(){
  try{
    const s=await api("/api/status");
    if(s.idle)return;
    $("go").disabled=s.running;
    $("prog").value=s.done;$("prog").max=s.total||6;
    $("step").textContent=s.status+" — "+s.step;
    $("t_total").textContent=fmtTime(s.elapsed_total_s);
    $("t_step").textContent=s.running?fmtTime(s.elapsed_step_s):"--:--";
    if(s.stages){
      $("stages").innerHTML=s.stages.map(st=>{
        const tm=(st.state==="pending")?"--:--":fmtTime(st.elapsed_s);
        return `<div class="stg ${st.state}"><span>${st.name}</span><span>${BADGE[st.state]||st.state} • ${tm}</span></div>`;
      }).join("");
    }
    $("log").textContent=s.logs.join("\n");
    $("log").scrollTop=$("log").scrollHeight;
  }catch(e){}
}
setInterval(poll,1000);
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ct="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False)
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ct)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        if u.path == "/":
            return self._send(200, HTML.replace("__TOKEN__", TOKEN), "text/html; charset=utf-8")
        if u.path.startswith("/logs/"):
            f = (LOGS / u.path[len("/logs/"):]).resolve()
            if str(f).startswith(str(LOGS.resolve())) and f.is_file():
                return self._send(200, f.read_bytes(), "text/csv; charset=utf-8")
            return self._send(404, {"error": "nao encontrado"})
        if u.path == "/api/status" and self.headers.get("X-Token") == TOKEN:
            if CURRENT is None:
                return self._send(200, {"idle": True})
            now = CURRENT.ended_ts if CURRENT.ended_ts else time.time()
            stages_out = []
            for st in CURRENT.stages:
                item = dict(st)
                if item["state"] == "active":
                    item["elapsed_s"] = round(now - CURRENT.step_started_ts, 1)
                stages_out.append(item)
            return self._send(200, {
                "running": CURRENT.running,
                "status": CURRENT.status,
                "step": CURRENT.step,
                "done": CURRENT.done,
                "total": CURRENT.total,
                "elapsed_total_s": round(now - CURRENT.started_ts, 1),
                "elapsed_step_s": round(now - CURRENT.step_started_ts, 1) if CURRENT.running else 0.0,
                "stages": stages_out,
                "logs": CURRENT.logs,
            })
        return self._send(404, {"error": "?"})

    def do_POST(self):
        global CURRENT
        if self.headers.get("X-Token") != TOKEN:
            return self._send(403, {"error": "nao autorizado"})
        if self.path == "/api/start":
            n = int(self.headers.get("Content-Length", "0"))
            cfg = json.loads(self.rfile.read(n) or b"{}")
            with LOCK:
                if CURRENT and CURRENT.running:
                    return self._send(409, {"error": "ja existe uma atualizacao em andamento"})
                CURRENT = Job(cfg)
                threading.Thread(target=CURRENT.run, daemon=True).start()
            return self._send(200, {"ok": True})
        return self._send(404, {"error": "?"})


def main():
    port = 8766
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    url = f"http://127.0.0.1:{port}/"
    print(f"Automacao Firmware ZTE H3-2S rodando em {url}")
    if not os.environ.get("NO_BROWSER"):
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
