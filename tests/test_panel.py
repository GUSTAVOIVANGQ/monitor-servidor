import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import monitor
import panel


class PanelTests(unittest.TestCase):
    def setUp(self):
        self.snapshot = panel.Snapshot(
            results={
                "Puerto 8080 (HTTP)": None,
                "Puerto 8081 (HTTP)": "sin respuesta válida",
                "Servicio web.service (system)": None,
                "Timer backup.timer (system)": "ejecución parcial <dato>",
            },
            details={
                "Puerto 8080 (HTTP)": {"http_status": 200, "latency_ms": 15},
                "Timer backup.timer (system)": {"last": 1700000000, "next": 1700003600},
            },
            checked_at=1700000000,
            host="host<interno>",
        )

    def test_overview_and_buttons(self):
        text, keyboard = panel.render(self.snapshot, [])
        self.assertIn("1 correctas", text)
        self.assertIn("2 incidencias", text)
        self.assertIn("host&lt;interno&gt;", text)
        self.assertNotIn("<dato>", text)
        actions = [button["callback_data"] for row in keyboard["inline_keyboard"] for button in row]
        self.assertIn("mon:refresh:home:0", actions)
        self.assertIn("mon:view:details:0", actions)
        self.assertNotIn("mon:view:timers:0", actions)
        self.assertLessEqual(len(actions), 3)
        _, detail_keyboard = panel.render(self.snapshot, [], "details")
        self.assertIn("mon:view:timers:0", [button["callback_data"] for row in detail_keyboard["inline_keyboard"] for button in row])

    def test_timer_metadata_and_port_pagination(self):
        text, _ = panel.render(self.snapshot, [], "timers")
        self.assertIn("Último disparo", text)
        self.assertIn("Próximo disparo", text)
        self.assertIn("🟠", text)
        self.snapshot.results = {f"Puerto {port} (HTTP)": None for port in range(8000, 8030)}
        text, keyboard = panel.render(self.snapshot, [], "ports", 200)
        self.assertIn("Página 4 de 4", text)
        self.assertIn("8029", text)
        actions = [button["callback_data"] for row in keyboard["inline_keyboard"] for button in row]
        self.assertIn("mon:view:ports:2", actions)
        self.assertNotIn("mon:view:ports:4", actions)

    def test_callback_parser_rejects_invalid_selection(self):
        self.assertEqual(panel.parse_callback("mon:refresh:home:0"), ("refresh", "home", 0))
        self.assertIsNone(panel.parse_callback("mon:restart:home:0"))
        self.assertIsNone(panel.parse_callback("mon:view:secret:0"))
        self.assertIsNone(panel.parse_callback("mon:view:ports:-1"))

    def test_group_panel_has_same_navigation_and_excludes_hostname(self):
        text, keyboard = panel.render(self.snapshot, [], group=True)
        self.assertNotIn("host&lt;interno&gt;", text)
        self.assertIn("1 correctas", text)
        self.assertEqual(len(keyboard["inline_keyboard"]), 2)
        self.assertEqual(panel.parse_callback("grp:view:timers:0", group=True), ("view", "timers", 0))
        self.assertIsNone(panel.parse_callback("mon:view:timers:0", group=True))
        for view in panel.VIEWS:
            _, private_keyboard = panel.render(self.snapshot, [], view)
            _, group_keyboard = panel.render(self.snapshot, [], view, group=True)
            expected = [[{**button, "callback_data": button["callback_data"].replace("mon:", "grp:")} for button in row] for row in private_keyboard["inline_keyboard"]]
            self.assertEqual(group_keyboard["inline_keyboard"], expected)


class AccessTests(unittest.TestCase):
    def setUp(self):
        self.runtime = Mock()
        self.runtime.state = {}
        self.runtime.telegram.username = "demo_bot"
        self.query = {
            "id": "callback-1",
            "from": {"id": 123},
            "message": {"message_id": 45, "chat": {"type": "private", "id": 123}},
            "data": "mon:refresh:ports:1",
        }

    def test_authorized_callback_edits_panel(self):
        monitor.handle_callback(self.runtime, self.query, "123")
        self.runtime.telegram.acknowledge.assert_called_once_with("callback-1", "Consultando el servidor…")
        self.runtime.show.assert_called_once_with("123", "ports", 1, 45, force=True)

    def test_unauthorized_sender_and_group_cannot_view_panel(self):
        self.query["from"] = {"id": 999}
        monitor.handle_callback(self.runtime, self.query, "123")
        self.runtime.show.assert_not_called()
        self.query["from"] = {"id": 123}
        self.query["message"]["chat"]["type"] = "group"
        monitor.handle_callback(self.runtime, self.query, "123")
        self.runtime.show.assert_not_called()

    def test_estado_requests_a_fresh_scan(self):
        message = {"from": {"id": 123}, "chat": {"type": "private", "id": 123}, "text": "/estado"}
        monitor.handle_message(self.runtime, message, "123")
        self.runtime.show.assert_called_once_with("123", "home", force=True)
        self.runtime.reset_mock()
        monitor.handle_message(self.runtime, message, "999")
        self.runtime.show.assert_not_called()

    def test_only_linked_owner_can_activate_group(self):
        message = {"chat": {"type": "supergroup", "id": -123}, "from": {"id": 999}, "text": "/activar@demo_bot"}
        monitor.handle_message(self.runtime, message, "123")
        self.runtime.bind_group.assert_not_called()
        message["from"]["id"] = 123
        monitor.handle_message(self.runtime, message, "123")
        self.runtime.bind_group.assert_called_once_with(message)

    def test_group_invitation_link_activates_only_for_owner(self):
        message = {"chat": {"type": "supergroup", "id": -123}, "from": {"id": 123}, "text": "/start@demo_bot activar"}
        monitor.handle_message(self.runtime, message, "123")
        self.runtime.bind_group.assert_called_once_with(message)
        self.runtime.reset_mock()
        message["from"]["id"] = 456
        monitor.handle_message(self.runtime, message, "123")
        self.runtime.bind_group.assert_not_called()

    def test_only_linked_group_members_can_query_group_summary(self):
        self.runtime.state["group"] = {"chat_id": "-123", "thread_id": 7}
        message = {"chat": {"type": "supergroup", "id": -123}, "from": {"id": 999}, "text": "/estado@demo_bot", "message_thread_id": 7}
        monitor.handle_message(self.runtime, message, "123")
        self.runtime.show_group.assert_called_once_with("home", force=True)
        self.runtime.reset_mock()
        message["message_thread_id"] = 8
        monitor.handle_message(self.runtime, message, "123")
        self.runtime.show_group.assert_not_called()
        message["message_thread_id"] = 7
        message["chat"]["id"] = -456
        monitor.handle_message(self.runtime, message, "123")
        self.runtime.show_group.assert_not_called()

    def test_group_callback_allows_details_with_group_prefix(self):
        self.runtime.state["group"] = {"chat_id": "-123", "thread_id": None}
        self.query["message"]["chat"] = {"type": "supergroup", "id": -123}
        self.query["data"] = "mon:view:timers:0"
        monitor.handle_callback(self.runtime, self.query, "123")
        self.runtime.show_group.assert_not_called()
        self.query["data"] = "grp:refresh:alerts:0"
        monitor.handle_callback(self.runtime, self.query, "123")
        self.runtime.show_group.assert_called_once_with("alerts", 0, 45, force=True)
        self.runtime.reset_mock()
        self.query["data"] = "grp:view:timers:0"
        monitor.handle_callback(self.runtime, self.query, "123")
        self.runtime.show_group.assert_called_once_with("timers", 0, 45, force=False)
        self.runtime.reset_mock()
        self.query["message"]["chat"]["id"] = -456
        monitor.handle_callback(self.runtime, self.query, "123")
        self.runtime.show_group.assert_not_called()

    def test_linked_group_can_query_all_views_and_group_info(self):
        self.runtime.state["group"] = {"chat_id": "-123", "thread_id": 7}
        message = {"chat": {"type": "supergroup", "id": -123}, "from": {"id": 999}, "message_thread_id": 7}
        for command, view in monitor.COMMAND_VIEWS.items():
            message["text"] = f"{command}@demo_bot"
            monitor.handle_message(self.runtime, message, "123")
            self.runtime.show_group.assert_called_once_with(view, force=view != "help")
            self.runtime.reset_mock()
        message["text"] = "/grupo@demo_bot"
        monitor.handle_message(self.runtime, message, "123")
        self.runtime.telegram.send.assert_called_once()
        self.assertEqual(self.runtime.telegram.send.call_args.args[0], "-123")
        self.assertEqual(self.runtime.telegram.send.call_args.kwargs["thread_id"], 7)
        self.runtime.unbind_group.assert_not_called()


class AlertTests(unittest.TestCase):
    def test_daily_report_excludes_healthy_services_and_pending_recovery(self):
        results = {"Puerto 80 (HTTP)": "sin respuesta", "Puerto 81 (HTTP)": None,
                   "Servicio web.service (system)": "failed", "Timer backup.timer (system)": "ejecución fallida",
                   "Timers de salud de Podman (user)": "recuperación pendiente de una comprobación"}
        text = monitor.daily_report(results, dt.datetime(2026, 12, 22, 9))
        self.assertIn("2 puertos o timers", text)
        self.assertIn("Puerto 80", text)
        self.assertIn("Timer backup.timer", text)
        self.assertNotIn("Puerto 81", text)
        self.assertNotIn("Servicio web", text)
        self.assertNotIn("Podman", text)

    def test_finished_oneshot_is_displayed_as_successful(self):
        now = 1700000000
        spec = {"scope": "system", "unit": "backup.timer", "max_gap_minutes": 60, "run_limit_minutes": 30}
        timer = {"LoadState": "loaded", "ActiveState": "active", "UnitFileState": "enabled", "Unit": "backup.service", "LastTriggerUSec": f"@{now-100}"}
        service = {"ActiveState": "inactive", "SubState": "dead", "Result": "success", "ExecMainStatus": "0", "ExecMainStartTimestamp": f"@{now-100}", "ExecMainExitTimestamp": f"@{now-90}"}
        details = {}
        with patch.object(monitor, "systemd_show", side_effect=[timer, service]):
            name, reason = monitor.check_timer(spec, {}, now, True, details)
        self.assertIsNone(reason)
        self.assertEqual(details[name]["service_state"], "Última ejecución correcta")

    def test_opt_in_partial_journal_run_is_healthy_only_without_errors(self):
        now = 1700000000
        spec = {"scope": "system", "unit": "backup.timer", "max_gap_minutes": 60, "run_limit_minutes": 30, "allow_warnings": True}
        timer = {"LoadState": "loaded", "ActiveState": "active", "UnitFileState": "enabled", "Unit": "backup.service", "LastTriggerUSec": f"@{now-100}"}
        service = {"ActiveState": "failed", "Result": "exit-code", "ExecMainStatus": "2", "ExecMainStartTimestamp": f"@{now-100}", "ExecMainExitTimestamp": f"@{now-90}"}
        details = {}
        with patch.object(monitor, "systemd_show", side_effect=[timer, service]), patch.object(monitor, "run_summary", return_value=(0, 1)):
            name, reason = monitor.check_timer(spec, {}, now, True, details)
        self.assertIsNone(reason)
        self.assertIn("1 advertencia", details[name]["service_state"])
        with patch.object(monitor, "systemd_show", side_effect=[timer, service]), patch.object(monitor, "run_summary", return_value=(1, 1)):
            self.assertIn("ejecución fallida", monitor.check_timer(spec, {}, now)[1])

    def test_daily_report_must_belong_to_current_completed_invocation(self):
        now = 1700000000
        start, end = now - 100, now - 90
        with tempfile.TemporaryDirectory() as folder:
            report = Path(folder) / "report.json"
            spec = {"scope": "system", "unit": "daily.timer", "max_gap_minutes": 60, "run_limit_minutes": 30, "completion_report": str(report)}
            timer = {"LoadState": "loaded", "ActiveState": "active", "UnitFileState": "enabled", "Unit": "daily.service", "LastTriggerUSec": f"@{start}"}
            service = {"ActiveState": "failed", "Result": "exit-code", "ExecMainStatus": "1", "ExecMainStartTimestamp": f"@{start}", "ExecMainExitTimestamp": f"@{end}"}
            payload = {"fecha_ejecucion": dt.datetime.fromtimestamp(start).isoformat(), "fecha_fin": dt.datetime.fromtimestamp(end).isoformat(), "errores": [], "total_fallidos_controlados": 14, "resumen_email_consolidado": {}, "return_code_organizar_trimestres_2026": 124, "ok": False}
            report.write_text(json.dumps(payload), encoding="utf-8")
            details = {}
            with patch.object(monitor, "systemd_show", side_effect=[timer, service]):
                name, reason = monitor.check_timer(spec, {}, now, True, details)
            self.assertIsNone(reason)
            self.assertIn("14 registros con advertencias", details[name]["service_state"])
            self.assertIn("timeout", details[name]["service_state"])
            payload["fecha_ejecucion"] = dt.datetime.fromtimestamp(start - 86400).isoformat()
            report.write_text(json.dumps(payload), encoding="utf-8")
            with patch.object(monitor, "systemd_show", side_effect=[timer, service]):
                self.assertIn("ejecución fallida", monitor.check_timer(spec, {}, now)[1])

    def test_daily_notification_is_once_per_day_even_after_restart(self):
        state = {"notified": {}, "success": {}, "offset": 0, "group": {"chat_id": "-123", "thread_id": 7}}
        telegram = Mock()
        result = {"Timer backup.timer (system)": "ejecución fallida"}
        runtime = monitor.MonitorRuntime({"interval_seconds": 60}, state, telegram)
        runtime.snapshot = panel.Snapshot(result)
        with tempfile.TemporaryDirectory() as folder, patch.object(monitor, "STATE", Path(folder) / "state.json"):
            runtime.notify_daily(dt.datetime(2026, 12, 22, 7))
            runtime.notify_daily(dt.datetime(2026, 12, 22, 8, 59))
            telegram.send.assert_not_called()
            runtime.notify_daily(dt.datetime(2026, 12, 22, 9))
            self.assertEqual(telegram.send.call_count, 1)
            self.assertEqual(telegram.send.call_args.args[0], "-123")
            self.assertEqual(telegram.send.call_args.kwargs["thread_id"], 7)
            restarted = monitor.MonitorRuntime({"interval_seconds": 60}, monitor.load_state(), telegram)
            restarted.snapshot = runtime.snapshot
            restarted.notify_daily(dt.datetime(2026, 12, 22, 9, 1))
            restarted.notify_daily(dt.datetime(2026, 12, 22, 13))
            self.assertEqual(telegram.send.call_count, 1)
            restarted.notify_daily(dt.datetime(2026, 12, 23, 9, 1))
            self.assertEqual(telegram.send.call_count, 2)

    def test_healthy_day_and_recovery_are_silent(self):
        state = {"notified": {}, "success": {}, "offset": 0, "group": {"chat_id": "-123"}}
        telegram = Mock()
        runtime = monitor.MonitorRuntime({"interval_seconds": 60}, state, telegram)
        runtime.snapshot = panel.Snapshot({"Puerto 80 (HTTP)": None})
        with patch.object(monitor, "atomic_write"):
            runtime.notify_daily(dt.datetime(2026, 12, 22, 9))
            runtime.snapshot = panel.Snapshot({"Puerto 80 (HTTP)": "sin respuesta"})
            runtime.notify_daily(dt.datetime(2026, 12, 22, 9, 2))
            runtime.notify_daily(dt.datetime(2026, 12, 22, 10))
            telegram.send.assert_not_called()
            self.assertEqual(state["last_daily_report"], "2026-12-22")

    def test_manual_refresh_does_not_count_as_an_alert_scan(self):
        state = {"notified": {}, "success": {}, "offset": 0}
        runtime = monitor.MonitorRuntime({"interval_seconds": 60}, state, Mock())
        snapshot = panel.Snapshot({"Puerto 80 (HTTP)": "sin respuesta"}, checked_at=1700000000)
        with patch.object(monitor, "collect_snapshot", return_value=snapshot), patch.object(monitor, "atomic_write"):
            self.assertIs(runtime.refresh(force=True), snapshot)
        runtime.telegram.send.assert_not_called()

    def test_private_delivery_when_group_not_linked(self):
        state = {"notified": {}, "success": {}, "offset": 0}
        telegram = Mock()
        runtime = monitor.MonitorRuntime({"interval_seconds": 60}, state, telegram)
        runtime.snapshot = panel.Snapshot({"Timer backup.timer (system)": "ejecución fallida"})
        with tempfile.TemporaryDirectory() as folder, patch.object(monitor, "CHAT", Path(folder) / "chat_id"), patch.object(monitor, "atomic_write"):
            monitor.CHAT.write_text("123")
            runtime.notify_daily(dt.datetime(2026, 12, 22, 9))
            self.assertEqual(telegram.send.call_args.args[0], "123")

    def test_group_activation_confirms_schedule_without_report(self):
        state = {"notified": {}, "success": {}, "offset": 0}
        telegram = Mock()
        runtime = monitor.MonitorRuntime({"interval_seconds": 60}, state, telegram)
        with patch.object(monitor, "atomic_write"):
            runtime.bind_group({"chat": {"id": -123, "title": "Grupo de pruebas"}})
        telegram.show_panel.assert_not_called()
        telegram.send.assert_called_once()
        self.assertIn("09:00", telegram.send.call_args.args[1])


class HeartbeatTests(unittest.TestCase):
    def test_optional_heartbeat_posts_empty_body(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "heartbeat_url"
            heartbeat = monitor.Heartbeat(path)
            self.assertIsNone(heartbeat.ping())
            path.write_text("https://heartbeat.example/check", encoding="utf-8")
            opener = Mock()
            opener.open.return_value.__enter__ = Mock(return_value=Mock(status=200))
            opener.open.return_value.__exit__ = Mock(return_value=False)
            with patch.object(monitor.urllib.request, "build_opener", return_value=opener):
                self.assertTrue(heartbeat.ping())
                request = opener.open.call_args.args[0]
                self.assertEqual(request.get_method(), "POST")
                self.assertEqual(request.data, b"")

    def test_heartbeat_failure_does_not_raise_or_expose_url(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "heartbeat_url"
            path.write_text("https://heartbeat.example/secret", encoding="utf-8")
            heartbeat = monitor.Heartbeat(path)
            with patch.object(monitor.urllib.request, "build_opener") as build, self.assertLogs(monitor.LOG, level="WARNING") as logged:
                build.return_value.open.side_effect = OSError("secret URL")
                self.assertFalse(heartbeat.ping())
            self.assertNotIn("secret", " ".join(logged.output))


class TelegramTests(unittest.TestCase):
    def test_private_and_group_command_menus_match(self):
        telegram = monitor.Telegram("dummy")
        with patch.object(telegram, "request", return_value={"username": "demo_bot"}) as request:
            telegram.register_commands()
        menus = [call.args[1]["commands"] for call in request.call_args_list if call.args[0] == "setMyCommands"]
        self.assertEqual(len(menus), 3)
        self.assertEqual(menus[0], menus[1])
        self.assertEqual(menus[1], menus[2])
        self.assertEqual([item["command"] for item in menus[0]], ["estado", "alertas", "grupo", "ayuda"])

    def test_edit_uses_same_message_and_tolerates_unchanged_text(self):
        telegram = monitor.Telegram("dummy")
        with patch.object(telegram, "request") as request:
            telegram.show_panel("123", "hola", {"inline_keyboard": []}, message_id=7)
            self.assertEqual(request.call_args.args[0], "editMessageText")
            self.assertEqual(request.call_args.args[1]["message_id"], 7)
        with patch.object(telegram, "request", side_effect=monitor.TelegramError(400, "message is not modified")) as request:
            self.assertIsNone(telegram.show_panel("123", "hola", {"inline_keyboard": []}, message_id=7))
            request.assert_called_once()


if __name__ == "__main__":
    unittest.main()
