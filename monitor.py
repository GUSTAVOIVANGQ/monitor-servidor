#!/usr/bin/env python3
"""Monitor local de HTTP, TCP, servicios y ejecuciones de systemd."""

import argparse
import concurrent.futures
import datetime as dt
import hmac
import json
import logging
import os
from pathlib import Path
import re
import socket
import subprocess
import time
import urllib.error
import urllib.request


ROOT = Path(__file__).resolve().parent
CONFIG = ROOT / "config.json"
STATE = ROOT / "state.json"
TOKEN = ROOT / "token"
PAIRING = ROOT / "pairing"
CHAT = ROOT / "chat_id"
LOG = logging.getLogger("monitor")
TITLE = "Monitor del servidor"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def atomic_write(path, value):
    temporary = path.with_suffix(".tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as output:
        output.write(value)
    temporary.replace(path)


def load_state():
    if STATE.exists():
        return json.loads(STATE.read_text(encoding="utf-8"))
    return {"notified": {}, "success": {}, "offset": 0}


def systemd_show(scope, unit, properties):
    command = ["systemctl"]
    if scope == "user":
        command.append("--user")
    command.extend(["show", "--timestamp=unix", unit])
    for name in properties:
        command.extend(["-p", name])
    result = subprocess.run(command, capture_output=True, text=True, timeout=8, env={**os.environ, "LC_ALL": "C"})
    if result.returncode:
        raise RuntimeError("systemctl no pudo consultar la unidad")
    return dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)


def timestamp(value):
    if not value or value in ("0", "n/a"):
        return 0
    if value.startswith("@"):
        return float(value[1:])
    # systemctl 252 conserva el formato local en LastTriggerUSec.
    return dt.datetime.strptime(value.rsplit(" ", 1)[0], "%a %Y-%m-%d %H:%M:%S").timestamp()


def local_date(value):
    return dt.datetime.fromtimestamp(value).strftime("%d/%m %H:%M:%S") if value else "sin registro"


def check_port(port, protocol, config):
    label = f"Puerto {port} ({protocol.upper()})"
    try:
        if protocol == "tcp":
            with socket.create_connection(("127.0.0.1", port), timeout=4):
                return label, None
        options = config["http_overrides"].get(str(port), {})
        url = f"http://127.0.0.1:{port}{options.get('path', '/')}"
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
            with opener.open(url, timeout=4) as response:
                status = response.status
                if options.get("json_ok") and json.loads(response.read(65536)).get("ok") is not True:
                    return label, "el endpoint de salud reporta un fallo"
        except urllib.error.HTTPError as error:
            status = error.code
            if options.get("json_ok"):
                return label, f"endpoint de salud HTTP {status}"
        if not 200 <= status < 400 and status not in options.get("allowed_status", []):
            return label, f"respuesta HTTP {status}"
        return label, None
    except (OSError, ValueError, urllib.error.URLError):
        return label, "sin respuesta válida"


def check_service(scope, unit):
    label = f"Servicio {unit} ({scope})"
    try:
        props = systemd_show(scope, unit, ["LoadState", "ActiveState", "SubState"])
        if props.get("LoadState") != "loaded" or props.get("ActiveState") != "active" or props.get("SubState") != "running":
            return label, f"estado {props.get('ActiveState', 'desconocido')} / {props.get('SubState', 'desconocido')}"
        return label, None
    except (RuntimeError, subprocess.TimeoutExpired):
        return label, "no fue posible consultar el estado"


def expected_trigger(spec, now):
    if "hours" not in spec:
        return now - spec["max_gap_minutes"] * 60
    local = dt.datetime.fromtimestamp(now - spec["grace_minutes"] * 60)
    slots = [local.replace(hour=hour, minute=0, second=0, microsecond=0) for hour in spec["hours"]]
    return max(slot if slot <= local else slot - dt.timedelta(days=1) for slot in slots).timestamp()


def run_summary(scope, unit, started):
    if not started:
        return None
    command = ["journalctl", "--user", "--user-unit", unit] if scope == "user" else ["journalctl", "--unit", unit]
    command.extend(["--since", f"@{int(started)}", "--grep=CORRIDA.*FIN.*errores=", "-n", "1", "-o", "cat", "--no-pager"])
    try:
        result = subprocess.run(
            command,
            capture_output=True, text=True, timeout=8, check=True,
        )
        match = re.search(r"errores=(\d+)\s+advertencias=(\d+)", result.stdout)
        return tuple(map(int, match.groups())) if match else None
    except (OSError, subprocess.SubprocessError):
        return None


def check_timer(spec, successes, now, awaiting_recovery=False):
    unit, scope = spec["unit"], spec["scope"]
    label = f"Timer {unit} ({scope})"
    try:
        timer = systemd_show(scope, unit, ["LoadState", "ActiveState", "UnitFileState", "Unit", "LastTriggerUSec", "ActiveEnterTimestamp"])
        if timer.get("LoadState") != "loaded" or timer.get("ActiveState") != "active":
            return label, f"timer {timer.get('ActiveState', 'desconocido')} / {timer.get('UnitFileState', 'desconocido')}"
        if timer.get("UnitFileState") in ("disabled", "masked", "masked-runtime"):
            return label, f"inicio automático {timer['UnitFileState']}"
        last = timestamp(timer.get("LastTriggerUSec"))
        activated = timestamp(timer.get("ActiveEnterTimestamp"))
        if spec.get("once_after_activation"):
            if now - activated < spec["grace_minutes"] * 60 and not last:
                return label, None
            deadline = activated - 1
        else:
            deadline = expected_trigger(spec, now)
            if not last and spec.get("new_timer_grace_minutes") and now - activated < spec["new_timer_grace_minutes"] * 60:
                return label, None
        service = systemd_show(scope, timer["Unit"], ["ActiveState", "SubState", "Result", "ExecMainCode", "ExecMainStatus", "ExecMainStartTimestamp", "ExecMainExitTimestamp"])
        started = timestamp(service.get("ExecMainStartTimestamp"))
        ended = timestamp(service.get("ExecMainExitTimestamp"))
        result = service.get("Result", "desconocido")
        active = service.get("ActiveState")
        if result == "success" and started and ended >= started and active not in ("activating", "deactivating"):
            successes[label] = max(successes.get(label, 0), started)
        if not last or last < deadline:
            return label, f"ejecución programada omitida; último disparo {local_date(last)}"
        if active == "failed" or result not in ("success", ""):
            if service.get("ExecMainStatus") == "2":
                counts = run_summary(scope, timer["Unit"], started)
                if counts is not None:
                    errors, warnings = counts
                    description = "ejecución parcial" if errors == 0 and warnings else "ejecución fallida"
                    return label, f"{description} {local_date(started or last)}: {errors} errores, {warnings} advertencias, código 2"
            return label, f"ejecución fallida {local_date(started or last)}: {result}, código {service.get('ExecMainStatus', '?')}"
        # Un disparo del timer no garantiza que el proceso haya arrancado.
        if now - last > 120 and max(started, successes.get(label, 0)) < last - 2:
            return label, f"disparo {local_date(last)} sin ejecución comprobada del servicio"
        if active in ("activating", "deactivating", "active") and started and ended < started:
            if now - started > spec["run_limit_minutes"] * 60:
                return label, f"ejecución sin terminar desde {local_date(started)}"
        elif started and ended >= started and result == "success" and service.get("ExecMainStatus") not in ("0", ""):
            return label, f"resultado de ejecución inesperado: código {service.get('ExecMainStatus')}"
        if awaiting_recovery and (
            active in ("activating", "deactivating")
            or not started
            or ended < started
            or result != "success"
            or service.get("ExecMainStatus") != "0"
        ):
            return label, "recuperación pendiente de una ejecución completada correctamente"
        return label, None
    except (KeyError, ValueError, RuntimeError, subprocess.TimeoutExpired):
        return label, "no fue posible verificar el timer y su ejecución"


def check_podman_healthchecks(scope, now, awaiting_recovery=False):
    label = f"Timers de salud de Podman ({scope})"
    command = ["systemctl"]
    if scope == "user":
        command.append("--user")
    command.extend(["list-units", "--all", "--type=timer", "--no-legend", "--no-pager", "--plain"])
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=8, check=True)
        units = [line.split()[0] for line in result.stdout.splitlines() if "podman healthcheck run " in line]
        if not units:
            return label, "no hay timers de salud de los contenedores esperados"
        failures = []
        for unit in units:
            spec = {"scope": scope, "unit": unit, "max_gap_minutes": 3, "run_limit_minutes": 3, "new_timer_grace_minutes": 3}
            _, reason = check_timer(spec, {}, now, awaiting_recovery)
            if reason:
                failures.append(f"contenedor {unit[:12]}: {reason}")
        return label, "; ".join(failures) or None
    except (OSError, subprocess.SubprocessError):
        return label, "no fue posible descubrir los timers de salud"


def scan(config, successes, notified=None):
    notified = notified or {}
    checks = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
        for protocol in ("http", "tcp"):
            for port in config[f"{protocol}_ports"]:
                checks.append(pool.submit(check_port, port, protocol, config))
        for scope, units in config["services"].items():
            for unit in units:
                checks.append(pool.submit(check_service, scope, unit))
        now = time.time()
        for spec in config["timers"]:
            label = f"Timer {spec['unit']} ({spec['scope']})"
            checks.append(pool.submit(check_timer, spec, successes, now, label in notified))
        for scope in config.get("podman_healthcheck_scopes", []):
            label = f"Timers de salud de Podman ({scope})"
            checks.append(pool.submit(check_podman_healthchecks, scope, now, label in notified))
        return dict(check.result() for check in checks)


class Telegram:
    def __init__(self, token):
        self.token = token.strip()

    def request(self, method, payload):
        request = urllib.request.Request(
            f"https://api.telegram.org/bot{self.token}/{method}",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=18) as response:
                data = json.load(response)
            if not data.get("ok"):
                raise RuntimeError("Telegram rechazó la solicitud")
            return data["result"]
        except (OSError, ValueError, urllib.error.URLError) as error:
            # No registrar la URL: contiene el token del bot.
            raise RuntimeError(f"Telegram no disponible ({type(error).__name__})") from None

    def send(self, chat, message):
        chunk = ""
        for line in message.splitlines():
            if len(chunk) + len(line) > 3500:
                self.request("sendMessage", {"chat_id": chat, "text": chunk})
                chunk = ""
            chunk += ("\n" if chunk else "") + line
        if chunk:
            self.request("sendMessage", {"chat_id": chat, "text": chunk})


def summary(results):
    failures = {name: reason for name, reason in results.items() if reason}
    lines = [f"📊 {TITLE}", f"{local_date(time.time())} | {len(results) - len(failures)}/{len(results)} comprobaciones correctas."]
    lines.extend(f"⚠️ {name}: {reason}" for name, reason in failures.items())
    return "\n".join(lines)


def deliver_changes(telegram, chat, results, state, streaks):
    notified = state["notified"]
    current = {name: reason for name, reason in results.items() if reason}
    for name in results:
        streaks[name] = streaks.get(name, 0) + 1 if name in current else 0
    new = {name: reason for name, reason in current.items() if (streaks[name] >= 2 or name.startswith("Timer")) and name not in notified}
    updated = {
        name: reason for name, reason in current.items()
        if name in notified and not reason.startswith("recuperación pendiente")
        and re.sub(r"\d{2}/\d{2} \d{2}:\d{2}:\d{2}", "", reason) != re.sub(r"\d{2}/\d{2} \d{2}:\d{2}:\d{2}", "", notified[name])
    }
    recovered = [name for name in notified if name in results and name not in current]
    if not new and not updated and not recovered:
        return
    lines = [f"🔔 {TITLE} — {local_date(time.time())}"]
    lines.extend(f"🔴 {name}: {reason}" for name, reason in new.items())
    lines.extend(f"🟠 Actualización: {name}: {reason}" for name, reason in updated.items())
    lines.extend(f"🟢 Recuperado: {name}" for name in recovered)
    telegram.send(chat, "\n".join(lines))
    notified.update(new)
    notified.update(updated)
    for name in recovered:
        notified.pop(name)
    atomic_write(STATE, json.dumps(state))


def handle_updates(telegram, results, state):
    chat = CHAT.read_text().strip() if CHAT.exists() else None
    updates = telegram.request("getUpdates", {"offset": state["offset"], "timeout": 5, "allowed_updates": ["message"]})
    for update in updates:
        message = update.get("message", {})
        user_chat = str(message.get("chat", {}).get("id", ""))
        command = message.get("text", "").strip()
        if not chat and PAIRING.exists() and message.get("chat", {}).get("type") == "private":
            secret = PAIRING.read_text().strip()
            if hmac.compare_digest(command, f"/vincular {secret}"):
                atomic_write(CHAT, user_chat)
                PAIRING.unlink()
                chat = user_chat
                telegram.send(chat, "✅ Bot vinculado. Recibirás alertas de fallos y recuperaciones. Usa /estado para consultar el servidor.\n\n" + summary(results))
        elif chat and user_chat == chat and message.get("chat", {}).get("type") == "private":
            if command in ("/estado", "/status"):
                telegram.send(chat, summary(results))
            elif command in ("/start", "/ayuda"):
                telegram.send(chat, "Monitor automático. /estado muestra las comprobaciones y fallos actuales.")
        state["offset"] = update["update_id"] + 1
        atomic_write(STATE, json.dumps(state))
    return chat


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true", help="Comprueba localmente sin Telegram")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    config = json.loads(CONFIG.read_text(encoding="utf-8"))
    state = load_state()
    if args.check:
        print(summary(scan(config, state["success"], state["notified"])))
        return
    telegram = Telegram(TOKEN.read_text())
    streaks = {}
    results = {}
    next_scan = 0
    while True:
        if time.monotonic() >= next_scan:
            results = scan(config, state["success"], state["notified"])
            LOG.info("%s/%s comprobaciones correctas", sum(not reason for reason in results.values()), len(results))
            for name, reason in results.items():
                if reason:
                    LOG.warning("%s: %s", name, reason)
            atomic_write(STATE, json.dumps(state))
            next_scan = time.monotonic() + config["interval_seconds"]
            try:
                if CHAT.exists():
                    deliver_changes(telegram, CHAT.read_text().strip(), results, state, streaks)
            except RuntimeError as error:
                LOG.warning("%s", error)
        try:
            chat = handle_updates(telegram, results, state)
            if chat and not streaks:
                deliver_changes(telegram, chat, results, state, streaks)
        except RuntimeError as error:
            LOG.warning("%s", error)
            time.sleep(10)


if __name__ == "__main__":
    main()
