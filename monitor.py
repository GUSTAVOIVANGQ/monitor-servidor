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

import panel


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


def check_port(port, protocol, config, details=None):
    label = f"Puerto {port} ({protocol.upper()})"
    started_at = time.monotonic()
    status = None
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
    finally:
        if details is not None:
            details[label] = {"http_status": status, "latency_ms": round((time.monotonic() - started_at) * 1000)}


def check_service(scope, unit, details=None):
    label = f"Servicio {unit} ({scope})"
    try:
        props = systemd_show(scope, unit, ["LoadState", "ActiveState", "SubState"])
        if details is not None:
            state = f"{props.get('ActiveState', '?')} / {props.get('SubState', '?')}"
            if props.get("ActiveState") == "active" and props.get("SubState") == "running":
                state = "Activo · en ejecución"
            details[label] = {"state": state}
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


def timer_schedule(spec):
    if "hours" in spec:
        return ", ".join(f"{hour:02d}:00" for hour in spec["hours"])
    if spec.get("once_after_activation"):
        return "Una vez al activarse"
    return f"Intervalo máximo de {spec['max_gap_minutes']} min"


def check_timer(spec, successes, now, awaiting_recovery=False, details=None):
    unit, scope = spec["unit"], spec["scope"]
    label = f"Timer {unit} ({scope})"
    try:
        timer = systemd_show(scope, unit, ["LoadState", "ActiveState", "UnitFileState", "Unit", "LastTriggerUSec", "ActiveEnterTimestamp", "NextElapseUSecRealtime"])
        info = {"schedule": timer_schedule(spec)}
        if details is not None:
            details[label] = info
        if timer.get("LoadState") != "loaded" or timer.get("ActiveState") != "active":
            return label, f"timer {timer.get('ActiveState', 'desconocido')} / {timer.get('UnitFileState', 'desconocido')}"
        if timer.get("UnitFileState") in ("disabled", "masked", "masked-runtime"):
            return label, f"inicio automático {timer['UnitFileState']}"
        last = timestamp(timer.get("LastTriggerUSec"))
        info["last"] = last
        try:
            info["next"] = timestamp(timer.get("NextElapseUSecRealtime"))
        except ValueError:
            info["next"] = 0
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
        if active in ("activating", "deactivating"):
            info["service_state"] = "Ejecución en curso"
        elif active == "failed" or result not in ("success", ""):
            info["service_state"] = "Ejecución fallida o parcial"
        elif started and ended >= started and service.get("ExecMainStatus") == "0" and result == "success":
            info["service_state"] = "Última ejecución correcta"
        else:
            info["service_state"] = f"{active or '?'} / {service.get('SubState', '?')}"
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


def check_podman_healthchecks(scope, now, awaiting_recovery=False, details=None):
    label = f"Timers de salud de Podman ({scope})"
    command = ["systemctl"]
    if scope == "user":
        command.append("--user")
    command.extend(["list-units", "--all", "--type=timer", "--no-legend", "--no-pager", "--plain"])
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=8, check=True)
        units = [line.split()[0] for line in result.stdout.splitlines() if "podman healthcheck run " in line]
        if details is not None:
            details[label] = {"count": len(units)}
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


def scan(config, successes, notified=None, details=None):
    notified = notified or {}
    checks = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
        for protocol in ("http", "tcp"):
            for port in config[f"{protocol}_ports"]:
                checks.append(pool.submit(check_port, port, protocol, config, details))
        for scope, units in config["services"].items():
            for unit in units:
                checks.append(pool.submit(check_service, scope, unit, details))
        now = time.time()
        for spec in config["timers"]:
            label = f"Timer {spec['unit']} ({spec['scope']})"
            checks.append(pool.submit(check_timer, spec, successes, now, label in notified, details))
        for scope in config.get("podman_healthcheck_scopes", []):
            label = f"Timers de salud de Podman ({scope})"
            checks.append(pool.submit(check_podman_healthchecks, scope, now, label in notified, details))
        return dict(check.result() for check in checks)


def collect_snapshot(config, successes, notified):
    details = {}
    results = scan(config, successes, notified, details)
    return panel.Snapshot(results, details, time.time(), socket.gethostname())


class TelegramError(RuntimeError):
    def __init__(self, code, description=""):
        super().__init__(f"Telegram rechazó la solicitud (HTTP {code})")
        self.code = code
        self.description = str(description or "").lower()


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
                raise TelegramError(data.get("error_code", "?"), data.get("description", ""))
            return data["result"]
        except urllib.error.HTTPError as error:
            try:
                response = json.load(error)
                description = response.get("description", "") if isinstance(response, dict) else ""
            except (ValueError, OSError):
                description = ""
            raise TelegramError(error.code, description) from None
        except (OSError, ValueError, urllib.error.URLError) as error:
            # No registrar la URL: contiene el token del bot.
            raise RuntimeError(f"Telegram no disponible ({type(error).__name__})") from None

    def send(self, chat, message, reply_markup=None):
        chunks = []
        chunk = ""
        for line in message.splitlines():
            if chunk and len(chunk) + len(line) + 1 > 3500:
                chunks.append(chunk)
                chunk = ""
            while len(line) > 3500:
                chunks.append(line[:3500])
                line = line[3500:]
            chunk += ("\n" if chunk else "") + line
        if chunk:
            chunks.append(chunk)
        for index, text in enumerate(chunks):
            payload = {"chat_id": chat, "text": text}
            if reply_markup and index == len(chunks) - 1:
                payload["reply_markup"] = reply_markup
            self.request("sendMessage", payload)

    def show_panel(self, chat, text, keyboard, message_id=None):
        payload = {"chat_id": chat, "text": text, "parse_mode": "HTML", "reply_markup": keyboard}
        if message_id is not None:
            try:
                return self.request("editMessageText", {**payload, "message_id": message_id})
            except TelegramError as error:
                if error.code == 400 and "message is not modified" in error.description:
                    return None
                if error.code != 400 or not any(fragment in error.description for fragment in ("message to edit not found", "message can't be edited", "message can not be edited")):
                    raise
        return self.request("sendMessage", payload)

    def acknowledge(self, query_id, text=None):
        payload = {"callback_query_id": query_id}
        if text:
            payload["text"] = text
        try:
            self.request("answerCallbackQuery", payload)
        except TelegramError as error:
            if error.code != 400:
                raise

    def register_commands(self):
        self.request("setMyCommands", {"commands": [
            {"command": "estado", "description": "Ver panel interactivo en vivo"},
            {"command": "puertos", "description": "Ver comprobaciones HTTP y TCP"},
            {"command": "servicios", "description": "Ver estado de los servicios"},
            {"command": "timers", "description": "Ver tareas programadas"},
            {"command": "alertas", "description": "Ver incidencias activas"},
            {"command": "historial", "description": "Ver avisos y recuperaciones"},
            {"command": "ayuda", "description": "Cómo usar el monitor"},
        ]})


def summary(results, checked_at=None):
    failures = {name: reason for name, reason in results.items() if reason}
    lines = [f"📊 {TITLE}", f"{local_date(checked_at or time.time())} | {len(results) - len(failures)}/{len(results)} comprobaciones correctas."]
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
    telegram.send(chat, "\n".join(lines), reply_markup=panel.alert_keyboard())
    notified.update(new)
    notified.update(updated)
    for name in recovered:
        notified.pop(name)
    history = state.setdefault("history", [])
    at = time.time()
    history.extend({"kind": "failure", "name": name, "reason": reason, "at": at} for name, reason in new.items())
    history.extend({"kind": "update", "name": name, "reason": reason, "at": at} for name, reason in updated.items())
    history.extend({"kind": "recovery", "name": name, "at": at} for name in recovered)
    del history[:-100]
    atomic_write(STATE, json.dumps(state))


class MonitorRuntime:
    def __init__(self, config, state, telegram):
        self.config = config
        self.state = state
        self.telegram = telegram
        self.snapshot = panel.Snapshot()
        self.streaks = {}
        self.next_scan = 0
        self.last_scan = 0
        self.state.setdefault("history", [])

    def collect(self):
        self.snapshot = collect_snapshot(self.config, self.state["success"], self.state["notified"])
        self.last_scan = time.monotonic()
        atomic_write(STATE, json.dumps(self.state))
        return self.snapshot

    def notify(self, chat):
        deliver_changes(self.telegram, chat, self.snapshot.results, self.state, self.streaks)

    def scheduled_scan(self):
        snapshot = self.collect()
        self.next_scan = self.last_scan + self.config["interval_seconds"]
        LOG.info("%s/%s comprobaciones correctas", sum(not reason for reason in snapshot.results.values()), len(snapshot.results))
        for name, reason in snapshot.results.items():
            if reason:
                LOG.warning("%s: %s", name, reason)
        if CHAT.exists():
            self.notify(CHAT.read_text().strip())

    def refresh(self, force=False):
        age = time.monotonic() - self.last_scan
        # Los toques consecutivos reutilizan una comprobación recién terminada.
        if not self.snapshot.checked_at or age >= self.config["interval_seconds"] or (force and age >= 2):
            return self.collect()
        return self.snapshot

    def show(self, chat, view="home", page=0, message_id=None, force=False):
        snapshot = self.refresh(force)
        text, keyboard = panel.render(snapshot, self.state["history"], view, page)
        return self.telegram.show_panel(chat, text, keyboard, message_id)


COMMAND_VIEWS = {
    "/estado": "home", "/status": "home", "/panel": "home", "/start": "home",
    "/puertos": "ports", "/servicios": "services", "/timers": "timers",
    "/alertas": "alerts", "/historial": "history", "/ayuda": "help", "/help": "help",
}


def private_chat(message, sender):
    chat = message.get("chat", {})
    chat_id = str(chat.get("id", ""))
    if chat.get("type") == "private" and chat_id and str(sender.get("id", "")) == chat_id:
        return chat_id
    return None


def handle_callback(runtime, query, linked_chat):
    telegram = runtime.telegram
    message = query.get("message") or {}
    sender_chat = private_chat(message, query.get("from", {}))
    if not linked_chat or sender_chat != linked_chat:
        telegram.acknowledge(query["id"], "Acceso restringido a este panel.")
        return
    selection = panel.parse_callback(query.get("data"))
    if selection is None:
        telegram.acknowledge(query["id"], "Opción no disponible. Usa /estado.")
        return
    action, view, page = selection
    refresh = action == "refresh"
    telegram.acknowledge(query["id"], "Consultando el servidor…" if refresh else None)
    runtime.show(linked_chat, view, page, message.get("message_id"), force=refresh)


def handle_message(runtime, message, linked_chat):
    chat = private_chat(message, message.get("from", {}))
    if not chat:
        return
    command = message.get("text", "").strip()
    if not linked_chat and PAIRING.exists():
        secret = PAIRING.read_text().strip()
        if hmac.compare_digest(command, f"/vincular {secret}"):
            atomic_write(CHAT, chat)
            PAIRING.unlink()
            runtime.telegram.send(chat, "✅ Bot vinculado. Recibirás alertas de fallos y recuperaciones.")
            runtime.show(chat, force=True)
            runtime.notify(chat)
        return
    if chat != linked_chat or not command:
        return
    command_name = command.split(maxsplit=1)[0].split("@", 1)[0].lower()
    view = COMMAND_VIEWS.get(command_name)
    if view:
        runtime.show(chat, view, force=view != "help")


def handle_updates(runtime):
    telegram, state = runtime.telegram, runtime.state
    updates = telegram.request("getUpdates", {"offset": state["offset"], "timeout": 5, "allowed_updates": ["message", "callback_query"]})
    for update in updates:
        linked_chat = CHAT.read_text().strip() if CHAT.exists() else None
        if "callback_query" in update:
            handle_callback(runtime, update["callback_query"], linked_chat)
        elif "message" in update:
            handle_message(runtime, update["message"], linked_chat)
        state["offset"] = update["update_id"] + 1
        atomic_write(STATE, json.dumps(state))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true", help="Comprueba localmente sin Telegram")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    config = json.loads(CONFIG.read_text(encoding="utf-8"))
    state = load_state()
    if args.check:
        snapshot = collect_snapshot(config, state["success"], state["notified"])
        print(summary(snapshot.results, snapshot.checked_at))
        return
    telegram = Telegram(TOKEN.read_text())
    runtime = MonitorRuntime(config, state, telegram)
    try:
        telegram.register_commands()
    except RuntimeError as error:
        LOG.warning("No se pudo actualizar el menú de comandos: %s", error)
    while True:
        if time.monotonic() >= runtime.next_scan:
            try:
                runtime.scheduled_scan()
            except RuntimeError as error:
                LOG.warning("%s", error)
        try:
            handle_updates(runtime)
        except RuntimeError as error:
            LOG.warning("%s", error)
            time.sleep(10)


if __name__ == "__main__":
    main()
