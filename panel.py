"""Panel de lectura para Telegram. No ejecuta acciones sobre los servicios."""

from dataclasses import dataclass, field
from datetime import datetime
from html import escape
import math
import re


PAGE_SIZE = 8
VIEWS = {
    "home": "Resumen",
    "details": "Detalles",
    "ports": "Puertos",
    "services": "Servicios",
    "timers": "Timers",
    "alerts": "Alertas activas",
    "history": "Historial",
    "help": "Ayuda",
}


@dataclass
class Snapshot:
    results: dict = field(default_factory=dict)
    details: dict = field(default_factory=dict)
    checked_at: float = 0
    host: str = ""


def clock(value, include_year=False):
    if not value:
        return "Sin registro"
    fmt = "%d/%m/%Y · %H:%M:%S" if include_year else "%d/%m %H:%M"
    return datetime.fromtimestamp(value).strftime(fmt)


def compact(value, limit=180):
    text = " ".join(str(value).split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def icon(reason):
    if not reason:
        return "🟢"
    if reason.startswith(("ejecución parcial", "recuperación pendiente")):
        return "🟠"
    return "🔴"


def groups(results):
    return {
        "ports": [(name, reason) for name, reason in results.items() if name.startswith("Puerto ")],
        "services": [(name, reason) for name, reason in results.items() if name.startswith("Servicio ")],
        "timers": [(name, reason) for name, reason in results.items() if name.startswith("Timer")],
    }


def button(label, action, view, page=0, group=False):
    prefix = "grp" if group else "mon"
    return {"text": label, "callback_data": f"{prefix}:{action}:{view}:{page}"}


def parse_callback(data, group=False):
    if not isinstance(data, str):
        return None
    prefix = "grp" if group else "mon"
    match = re.fullmatch(rf"{prefix}:(view|refresh):([a-z]+):(\d{{1,4}})", data)
    allowed = ("home", "alerts", "help") if group else VIEWS
    if not match or match[2] not in allowed:
        return None
    return match[1], match[2], int(match[3])


def keyboard(snapshot, view, page=0, pages=1):
    categories = groups(snapshot.results)
    incidents = sum(bool(reason) for reason in snapshot.results.values())
    rows = [[button("🔄 Actualizar", "refresh", view, page)]]
    if pages > 1:
        navigation = []
        if page > 0:
            navigation.append(button("◀ Anterior", "view", view, page - 1))
        if page + 1 < pages:
            navigation.append(button("Siguiente ▶", "view", view, page + 1))
        rows.append(navigation)
    if view == "home":
        rows.append([button(f"🔔 Alertas ({incidents})", "view", "alerts"), button("📋 Detalles", "view", "details")])
    elif view == "details":
        rows.extend([
            [button(f"🔌 Puertos ({len(categories['ports'])})", "view", "ports"), button(f"⚙️ Servicios ({len(categories['services'])})", "view", "services")],
            [button(f"⏱️ Timers ({len(categories['timers'])})", "view", "timers"), button("🕘 Historial", "view", "history")],
            [button("🏠 Inicio", "view", "home"), button("❔ Ayuda", "view", "help")],
        ])
    else:
        rows.append([button("🏠 Inicio", "view", "home"), button("📋 Detalles", "view", "details")])
    return {"inline_keyboard": rows}


def alert_keyboard(group=False):
    return {"inline_keyboard": [[button("Ver estado", "refresh", "home", group=group)]]}


def page_items(items, page):
    pages = max(1, math.ceil(len(items) / PAGE_SIZE))
    page = max(0, min(page, pages - 1))
    return items[page * PAGE_SIZE:(page + 1) * PAGE_SIZE], page, pages


def count_line(label, items):
    total = len(items)
    healthy = sum(not bool(reason) for _, reason in items)
    marker = "🟢" if healthy == total else "⚠️"
    return f"{marker} {label}  <b>{healthy}/{total}</b>"


def group_reason(reason):
    """Resumen breve sin rutas, trazas ni fechas repetidas."""
    reason = re.sub(r"\b\d{2}/\d{2} \d{2}:\d{2}:\d{2}\b", "", reason or "")
    return compact(reason, 100)


def group_keyboard(view, page=0, pages=1):
    rows = [[button("🔄 Actualizar", "refresh", view, page, group=True)]]
    if pages > 1:
        navigation = []
        if page:
            navigation.append(button("◀ Anterior", "view", view, page - 1, group=True))
        if page + 1 < pages:
            navigation.append(button("Siguiente ▶", "view", view, page + 1, group=True))
        rows.append(navigation)
    target = "alerts" if view != "alerts" else "home"
    rows.append([button("🔔 Ver alertas" if target == "alerts" else "🏠 Ver estado", "view", target, group=True)])
    return {"inline_keyboard": rows}


def render_group(snapshot, view="home", page=0):
    categories = groups(snapshot.results)
    incidents = [(name, reason) for name, reason in snapshot.results.items() if reason]
    total = len(snapshot.results)
    lines = ["<b>🖥 Estado del servidor</b>", f"🕒 {clock(snapshot.checked_at)}"]
    pages = 1
    if view == "alerts":
        part, page, pages = page_items(incidents, page)
        lines.extend(["", f"<b>Alertas activas ({len(incidents)})</b>"])
        if pages > 1:
            lines.append(f"Página {page + 1} de {pages}")
        for name, reason in part:
            lines.append(f"{icon(reason)} {escape(compact(name, 80))} · {escape(group_reason(reason))}")
        if not part:
            lines.append("🟢 Todo operativo.")
    elif view == "help":
        lines.extend(["", "/estado — estado general", "/alertas — fallos activos", "Las alertas y las recuperaciones llegan automáticamente a este grupo."])
    else:
        lines.extend([
            "", f"<b>{'⚠️ ' + str(len(incidents)) + ' incidencias' if incidents else '🟢 Operativo' if total else 'Sin datos'}</b> · {total - len(incidents)}/{total} comprobaciones correctas",
            count_line("Puertos", categories["ports"]), count_line("Servicios", categories["services"]), count_line("Timers", categories["timers"]),
        ])
        if incidents:
            lines.append("")
            for name, reason in incidents[:3]:
                lines.append(f"{icon(reason)} {escape(compact(name, 70))} · {escape(group_reason(reason))}")
            if len(incidents) > 3:
                lines.append(f"+ {len(incidents) - 3} más en Ver alertas")
    return "\n".join(lines), group_keyboard(view, page, pages)


def item_lines(name, reason, detail):
    lines = [f"{icon(reason)} <b>{escape(compact(name, 100))}</b>"]
    if reason:
        lines.append(escape(compact(reason)))
    if name.startswith("Puerto "):
        info = []
        if detail.get("http_status") is not None:
            info.append(f"HTTP {detail['http_status']}")
        if detail.get("latency_ms") is not None:
            info.append(f"{detail['latency_ms']} ms")
        if info:
            lines.append("· ".join(info))
    elif name.startswith("Servicio ") and detail.get("state"):
        lines.append(escape(compact(detail["state"], 90)))
    elif name.startswith("Timers de salud de Podman"):
        if detail.get("count") is not None:
            lines.append(f"Contenedores supervisados: {detail['count']}")
    elif name.startswith("Timer "):
        if detail.get("service_state"):
            lines.append(f"Servicio: {escape(compact(detail['service_state'], 80))}")
        if detail.get("last"):
            lines.append(f"Último disparo: {clock(detail['last'])}")
        if detail.get("next"):
            lines.append(f"Próximo disparo: {clock(detail['next'])}")
        elif detail.get("schedule"):
            lines.append(f"Programa: {escape(detail['schedule'])}")
    return lines


def render(snapshot, history, view="home", page=0):
    if view not in VIEWS:
        view = "home"
    results = snapshot.results
    categories = groups(results)
    incidents = [(name, reason) for name, reason in results.items() if reason]
    lines = ["🖥 <b>MONITOR DE SERVICIOS</b>"]
    if snapshot.host:
        lines.append(f"<code>{escape(compact(snapshot.host, 80))}</code>")
    lines.append(f"🕒 {clock(snapshot.checked_at, include_year=True)} · hora del servidor")
    lines.append("")
    pages = 1
    if view == "home":
        total = len(results)
        healthy = total - len(incidents)
        status = "🟢 OPERATIVO" if total and not incidents else "⚠️ REQUIERE ATENCIÓN" if incidents else "⏳ SIN DATOS"
        lines.extend([
            f"<b>{status}</b>",
            f"<b>{healthy} correctas</b> · {len(incidents)} incidencias · {total} comprobaciones",
            "",
            count_line("Puertos", categories["ports"]),
            count_line("Servicios", categories["services"]),
            count_line("Timers", categories["timers"]),
        ])
        if incidents:
            lines.extend(["", "<b>🔔 Incidencias destacadas</b>"])
            for name, reason in incidents[:3]:
                lines.append(f"{icon(reason)} {escape(compact(name, 85))}: {escape(compact(reason, 100))}")
            if len(incidents) > 3:
                lines.append(f"+ {len(incidents) - 3} más en Alertas")
    elif view == "details":
        lines.extend(["<b>DETALLES DEL MONITOR</b>", count_line("Puertos", categories["ports"]), count_line("Servicios", categories["services"]), count_line("Timers", categories["timers"]), "Consulta la lista completa o el historial con los botones."])
    elif view in categories or view == "alerts":
        items = incidents if view == "alerts" else categories[view]
        if view != "alerts":
            items = sorted(items, key=lambda entry: not bool(entry[1]))
        part, page, pages = page_items(items, page)
        lines.append(f"<b>{escape(VIEWS[view].upper())}</b> · {len(items)} elementos")
        if pages > 1:
            lines.append(f"Página {page + 1} de {pages}")
        if not part:
            lines.append("🟢 Sin incidencias activas." if view == "alerts" else "Sin comprobaciones configuradas.")
        for name, reason in part:
            lines.append("")
            lines.extend(item_lines(name, reason, snapshot.details.get(name, {})))
    elif view == "history":
        part, page, pages = page_items(list(reversed(history)), page)
        lines.append(f"<b>HISTORIAL DE AVISOS</b> · {len(history)} eventos")
        if pages > 1:
            lines.append(f"Página {page + 1} de {pages}")
        if not part:
            lines.append("Los nuevos fallos y recuperaciones aparecerán aquí.")
        for event in part:
            kind = event.get("kind")
            marker = {"failure": "🔴 Fallo", "update": "🟠 Actualización", "recovery": "🟢 Recuperado"}.get(kind, "Aviso")
            lines.extend(["", f"<b>{marker}</b> · {clock(event.get('at'))}", escape(compact(event.get("name", ""), 100))])
            if event.get("reason"):
                lines.append(escape(compact(event["reason"], 120)))
    else:
        lines.extend([
            "<b>CÓMO USAR EL PANEL</b>",
            "<b>/estado</b> o <b>/panel</b> · abre el resumen.",
            "<b>/puertos</b>, <b>/servicios</b>, <b>/timers</b> · abre cada categoría.",
            "<b>/alertas</b> y <b>/historial</b> · revisa incidencias y avisos.",
            "<b>/grupo</b> · instrucciones para recibir alertas en un grupo.",
            "<b>Actualizar</b> · solicita una nueva comprobación al servidor.",
            "",
            "🟢 Correcto · 🟠 Parcial o en recuperación · 🔴 Fallo",
            "El panel es de consulta y las alertas automáticas siguen funcionando.",
        ])
    return "\n".join(lines), keyboard(snapshot, view, page, pages)
