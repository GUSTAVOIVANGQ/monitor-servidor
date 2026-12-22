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
import urllib.parse
import urllib.request

import panel


ROOT = Path(__file__).resolve().parent
CONFIG = ROOT / "config.json"
STATE = ROOT / "state.json"
TOKEN = ROOT / "token"
PAIRING = ROOT / "pairing"
CHAT = ROOT / "chat_id"
HEARTBEAT_URL = ROOT / "heartbeat_url"
LOG = logging.getLogger("monitor")
TITLE = "Monitor del servidor"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Heartbeat:
    """Señal saliente opcional hacia un supervisor externo independiente."""

    def __init__(self, path):
        self.path = path
        self.last_ok = None

    def ping(self):
        if not self.path.exists():
            return None
        try:
            target = self.path.read_text(encoding="utf-8").strip()
            url = urllib.parse.urlsplit(target)
            if url.scheme != "https" or not url.netloc or url.username or url.password or url.fragment:
                raise ValueError("Se requiere una URL HTTPS válida")
            request = urllib.request.Request(target, data=b"", method="POST")
            opener = urllib.request.build_opener(NoRedirect())
            with opener.open(request, timeout=8) as response:
                if not 200 <= response.status < 300:
                    raise OSError("Respuesta inesperada")
            ok = True
        except (OSError, ValueError, urllib.error.URLError):
            ok = False
        if ok != self.last_ok:
            if ok:
                LOG.info("Señal de disponibilidad externa confirmada")
            else:
                LOG.warning("No se pudo enviar la señal de disponibilidad externa")
        self.last_ok = ok
        return ok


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
        pending = []
        for unit in units:
            spec = {"scope": scope, "unit": unit, "max_gap_minutes": 3, "run_limit_minutes": 3, "new_timer_grace_minutes": 3}
            _, reason = check_timer(spec, {}, now, awaiting_recovery)
            if reason and reason.startswith("recuperación pendiente"):
                pending.append(unit)
            elif reason:
                failures.append(f"contenedor {unit[:12]}: {reason}")
        if failures:
            return label, "; ".join(failures)
        if pending:
            return label, "recuperación pendiente de una comprobación de salud completada correctamente"
        return label, None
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
        self.username = None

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

    def send(self, chat, message, reply_markup=None, thread_id=None):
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
            if thread_id is not None:
                payload["message_thread_id"] = thread_id
            if reply_markup and index == len(chunks) - 1:
                payload["reply_markup"] = reply_markup
            self.request("sendMessage", payload)

    def show_panel(self, chat, text, keyboard, message_id=None, thread_id=None):
        payload = {"chat_id": chat, "text": text, "parse_mode": "HTML", "reply_markup": keyboard}
        if message_id is not None:
            try:
                return self.request("editMessageText", {**payload, "message_id": message_id})
            except TelegramError as error:
                if error.code == 400 and "message is not modified" in error.description:
                    return None
                if error.code != 400 or not any(fragment in error.description for fragment in ("message to edit not found", "message can't be edited", "message can not be edited")):
                    raise
        if thread_id is not None:
            payload["message_thread_id"] = thread_id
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
        self.username = self.request("getMe", {}).get("username")
        commands = [
            {"command": "estado", "description": "Estado del servidor"},
            {"command": "alertas", "description": "Fallos activos"},
            {"command": "ayuda", "description": "Cómo usar el monitor"},
        ]
        self.request("setMyCommands", {"commands": commands})
        self.request("setMyCommands", {"scope": {"type": "all_group_chats"}, "commands": commands})
        self.request("setMyCommands", {"scope": {"type": "all_private_chats"}, "commands": [*commands[:2], {"command": "grupo", "description": "Cómo activar alertas en un grupo"}, commands[2]]})


def summary(results, checked_at=None):
    failures = {name: reason for name, reason in results.items() if reason}
    lines = [f"📊 {TITLE}", f"{local_date(checked_at or time.time())} | {len(results) - len(failures)}/{len(results)} comprobaciones correctas."]
    lines.extend(f"⚠️ {name}: {reason}" for name, reason in failures.items())
    return "\n".join(lines)


def incident_signature(reason):
    """Ignora fechas y estados transitorios de recuperación de una incidencia."""
    parts = [part for part in reason.split("; ") if "recuperación pendiente" not in part]
    return panel.compact(re.sub(r"\d{2}/\d{2} \d{2}:\d{2}:\d{2}", "", "; ".join(parts)), limit=2000)


def deliver_changes(telegram, chat, results, state, streaks, group=False):
    tracking = state["group"] if group else state
    notified = tracking.setdefault("notified", {})
    current = {name: reason for name, reason in results.items() if reason}
    for name in results:
        streaks[name] = streaks.get(name, 0) + 1 if name in current else 0
    new = {
        name: reason for name, reason in current.items()
        if (streaks[name] >= 2 or name.startswith("Timer")) and name not in notified and incident_signature(reason)
    }
    updated = {}
    for name, reason in current.items():
        if name not in notified:
            continue
        signature = incident_signature(reason)
        if not signature or signature == incident_signature(notified[name]):
            continue
        # En el grupo, una incidencia abierta solo se actualiza si cambia su gravedad.
        if group and panel.icon(reason) == panel.icon(notified[name]):
            continue
        updated[name] = reason
    recovered = [name for name in notified if name in results and name not in current]
    if not new and not updated and not recovered:
        return
    lines = [f"🔔 {TITLE} — {local_date(time.time())}"]
    format_reason = panel.group_reason if group else panel.compact
    lines.extend(f"{panel.icon(reason)} {name} · {format_reason(reason)}" for name, reason in new.items())
    lines.extend(f"🟠 Actualización · {name}: {format_reason(reason)}" for name, reason in updated.items())
    lines.extend(f"🟢 Recuperado · {name}" for name in recovered)
    options = {"reply_markup": panel.alert_keyboard(group)}
    if group and tracking.get("thread_id") is not None:
        options["thread_id"] = tracking["thread_id"]
    telegram.send(chat, "\n".join(lines), **options)
    notified.update(new)
    notified.update(updated)
    for name in recovered:
        notified.pop(name)
    if not group:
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
        self.group_streaks = {}
        self.heartbeat = Heartbeat(HEARTBEAT_URL)
        self.next_scan = 0
        self.last_scan = 0
        self.state.setdefault("history", [])

    def collect(self):
        group = self.state.get("group") or {}
        awaiting = {**self.state["notified"], **group.get("notified", {})}
        self.snapshot = collect_snapshot(self.config, self.state["success"], awaiting)
        self.last_scan = time.monotonic()
        atomic_write(STATE, json.dumps(self.state))
        return self.snapshot

    def notify(self, chat):
        deliver_changes(self.telegram, chat, self.snapshot.results, self.state, self.streaks)

    def notify_group(self):
        group = self.state.get("group")
        if group:
            deliver_changes(self.telegram, group["chat_id"], self.snapshot.results, self.state, self.group_streaks, group=True)

    def scheduled_scan(self):
        snapshot = self.collect()
        self.next_scan = self.last_scan + self.config["interval_seconds"]
        LOG.info("%s/%s comprobaciones correctas", sum(not reason for reason in snapshot.results.values()), len(snapshot.results))
        for name, reason in snapshot.results.items():
            if reason:
                LOG.warning("%s: %s", name, reason)
        self.heartbeat.ping()
        if CHAT.exists():
            try:
                self.notify(CHAT.read_text().strip())
            except RuntimeError as error:
                LOG.warning("No se pudo avisar al chat privado: %s", error)
        try:
            self.notify_group()
        except RuntimeError as error:
            LOG.warning("No se pudo avisar al grupo: %s", error)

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

    def show_group(self, view="home", page=0, message_id=None, force=False):
        group = self.state["group"]
        snapshot = self.refresh(force)
        text, keyboard = panel.render_group(snapshot, view, page)
        return self.telegram.show_panel(group["chat_id"], text, keyboard, message_id, thread_id=group.get("thread_id"))

    def group_help(self, chat):
        username = self.telegram.username
        suffix = f"@{username}" if username else ""
        lines = [
            "👥 Alertas en tu grupo de Telegram",
            "1. Toca Agregar al grupo y elige el destino.",
            f"2. Si no aparece la confirmación, escribe /activar{suffix} en el grupo.",
            "Listo. El grupo recibirá las alertas de fallos y recuperaciones.",
            "",
            f"Cualquier miembro podrá usar /estado{suffix} y /alertas{suffix}.",
            f"Para desconectar el grupo, usa /desactivar{suffix} en el grupo o /desactivargrupo aquí.",
        ]
        group = self.state.get("group")
        if group:
            lines.extend(["", f"Grupo vinculado: {group.get('title', 'sí')}"])
        keyboard = {"inline_keyboard": [[{"text": "➕ Agregar al grupo", "url": f"https://t.me/{username}?startgroup=activar"}]]} if username else None
        self.telegram.send(chat, "\n".join(lines), reply_markup=keyboard)

    def bind_group(self, message):
        chat = message["chat"]
        chat_id = str(chat["id"])
        thread_id = message.get("message_thread_id") if chat.get("is_forum") else None
        existing = self.state.get("group")
        if existing and not group_matches(message, existing):
            self.telegram.send(chat_id, "Ya hay otro destino vinculado. Desactívalo primero desde el chat privado del bot.", thread_id=thread_id)
            return
        if not existing:
            self.state["group"] = {"chat_id": chat_id, "thread_id": thread_id, "title": chat.get("title", "Grupo"), "notified": {}}
            self.group_streaks.clear()
            atomic_write(STATE, json.dumps(self.state))
            snapshot = self.refresh(force=True)
            text, keyboard = panel.render_group(snapshot, "alerts")
            self.telegram.show_panel(chat_id, "✅ <b>Alertas activadas</b>\nAvisaré de nuevos fallos y recuperaciones.\n\n" + text, keyboard, thread_id=thread_id)
            self.state["group"]["notified"] = {name: reason for name, reason in snapshot.results.items() if reason and incident_signature(reason)}
            atomic_write(STATE, json.dumps(self.state))
        else:
            self.telegram.send(chat_id, "✅ Las alertas del servidor ya están activadas aquí.", reply_markup=panel.alert_keyboard(group=True), thread_id=thread_id)

    def unbind_group(self):
        group = self.state.pop("group", None)
        self.group_streaks.clear()
        atomic_write(STATE, json.dumps(self.state))
        return group


COMMAND_VIEWS = {
    "/estado": "home", "/status": "home", "/panel": "home", "/start": "home",
    "/detalles": "details",
    "/puertos": "ports", "/servicios": "services", "/timers": "timers",
    "/alertas": "alerts", "/historial": "history", "/ayuda": "help", "/help": "help",
}


def command_name(text, username):
    if not text:
        return None
    command, _, target = text.split(maxsplit=1)[0].partition("@")
    if target and isinstance(username, str) and target.lower() != username.lower():
        return None
    return command.lower()


def private_chat(message, sender):
    chat = message.get("chat", {})
    chat_id = str(chat.get("id", ""))
    if chat.get("type") == "private" and chat_id and str(sender.get("id", "")) == chat_id:
        return chat_id
    return None


def group_matches(message, group):
    if not group:
        return False
    chat = message.get("chat", {})
    if chat.get("type") not in ("group", "supergroup") or str(chat.get("id")) != group["chat_id"]:
        return False
    return group.get("thread_id") is None or message.get("message_thread_id") == group["thread_id"]


def handle_group_message(runtime, message, linked_chat):
    chat = message.get("chat", {})
    if chat.get("type") not in ("group", "supergroup"):
        return
    group = runtime.state.get("group")
    if group and str(chat.get("id")) == group["chat_id"] and message.get("migrate_to_chat_id"):
        group["chat_id"] = str(message["migrate_to_chat_id"])
        atomic_write(STATE, json.dumps(runtime.state))
        return
    sender = message.get("from", {})
    if not sender.get("id") or sender.get("is_bot"):
        return
    text = message.get("text", "").strip()
    command = command_name(text, runtime.telegram.username)
    owner = linked_chat and str(sender["id"]) == linked_chat
    deep_link_activation = command == "/start" and len(text.split()) == 2 and text.split()[1] == "activar"
    if (command == "/activar" or deep_link_activation) and owner:
        runtime.bind_group(message)
        return
    if not group_matches(message, group):
        return
    if command == "/desactivar" and owner:
        runtime.unbind_group()
        runtime.telegram.send(group["chat_id"], "✅ Alertas desactivadas en este grupo.", thread_id=group.get("thread_id"))
        return
    view = {"/estado": "home", "/alertas": "alerts", "/ayuda": "help"}.get(command)
    if view:
        runtime.show_group(view, force=view != "help")


def handle_callback(runtime, query, linked_chat):
    telegram = runtime.telegram
    message = query.get("message") or {}
    sender_chat = private_chat(message, query.get("from", {}))
    in_private = linked_chat and sender_chat == linked_chat
    in_group = group_matches(message, runtime.state.get("group")) and query.get("from", {}).get("id")
    if not in_private and not in_group:
        telegram.acknowledge(query["id"], "Acceso restringido a este panel.")
        return
    selection = panel.parse_callback(query.get("data"), group=bool(in_group))
    if selection is None:
        telegram.acknowledge(query["id"], "Opción no disponible. Usa /estado.")
        return
    action, view, page = selection
    refresh = action == "refresh"
    telegram.acknowledge(query["id"], "Consultando el servidor…" if refresh else None)
    if in_group:
        runtime.show_group(view, page, message.get("message_id"), force=refresh)
    else:
        runtime.show(linked_chat, view, page, message.get("message_id"), force=refresh)


def handle_message(runtime, message, linked_chat):
    if message.get("chat", {}).get("type") in ("group", "supergroup"):
        handle_group_message(runtime, message, linked_chat)
        return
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
    name = command_name(command, runtime.telegram.username)
    if name == "/grupo":
        runtime.group_help(chat)
        return
    if name == "/desactivargrupo":
        group = runtime.unbind_group()
        runtime.telegram.send(chat, "✅ Grupo desconectado." if group else "No hay un grupo vinculado.")
        return
    view = COMMAND_VIEWS.get(name)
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
