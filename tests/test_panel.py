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
        self.assertIn("2 correctas", text)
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

    def test_group_panel_is_compact_and_excludes_private_details(self):
        text, keyboard = panel.render_group(self.snapshot)
        self.assertNotIn("host&lt;interno&gt;", text)
        self.assertIn("2/4 comprobaciones correctas", text)
        self.assertEqual(len(keyboard["inline_keyboard"]), 2)
        self.assertEqual(panel.parse_callback("grp:refresh:home:0", group=True), ("refresh", "home", 0))
        self.assertIsNone(panel.parse_callback("grp:view:timers:0", group=True))
        self.assertIsNone(panel.parse_callback("mon:view:timers:0", group=True))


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

    def test_group_callback_cannot_request_private_details(self):
        self.runtime.state["group"] = {"chat_id": "-123", "thread_id": None}
        self.query["message"]["chat"] = {"type": "supergroup", "id": -123}
        self.query["data"] = "mon:view:timers:0"
        monitor.handle_callback(self.runtime, self.query, "123")
        self.runtime.show_group.assert_not_called()
        self.query["data"] = "grp:refresh:alerts:0"
        monitor.handle_callback(self.runtime, self.query, "123")
        self.runtime.show_group.assert_called_once_with("alerts", 0, 45, force=True)


class AlertTests(unittest.TestCase):
    def test_podman_pending_does_not_repeat_a_failure_notification(self):
        state = {"notified": {}, "success": {}, "offset": 0}
        telegram = Mock()
        streaks = {}
        name = "Timers de salud de Podman (user)"
        result = {name: "contenedor abc: ejecución fallida 22/12 01:07:48: exit-code, código 1"}
        with tempfile.TemporaryDirectory() as folder, patch.object(monitor, "STATE", Path(folder) / "state.json"):
            monitor.deliver_changes(telegram, "123", result, state, streaks)
            monitor.deliver_changes(telegram, "123", {name: "contenedor def: recuperación pendiente de una ejecución completada correctamente; contenedor abc: ejecución fallida 22/12 01:11:55: exit-code, código 1"}, state, streaks)
            monitor.deliver_changes(telegram, "123", {name: "recuperación pendiente de una comprobación de salud completada correctamente"}, state, streaks)
            monitor.deliver_changes(telegram, "123", result, state, streaks)
            self.assertEqual(telegram.send.call_count, 1)
            monitor.deliver_changes(telegram, "123", {name: None}, state, streaks)
            self.assertEqual(telegram.send.call_count, 2)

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

    def test_history_and_recovery_remain_idempotent(self):
        state = {"notified": {}, "success": {}, "offset": 0}
        streaks = {}
        telegram = Mock()
        name = "Timer backup.timer (system)"
        with tempfile.TemporaryDirectory() as folder, patch.object(monitor, "STATE", Path(folder) / "state.json"):
            monitor.deliver_changes(telegram, "123", {name: "ejecución fallida"}, state, streaks)
            monitor.deliver_changes(telegram, "123", {name: "ejecución fallida"}, state, streaks)
            monitor.deliver_changes(telegram, "123", {name: "recuperación pendiente de una ejecución"}, state, streaks)
            self.assertEqual(telegram.send.call_count, 1)
            monitor.deliver_changes(telegram, "123", {name: "ejecución parcial"}, state, streaks)
            monitor.deliver_changes(telegram, "123", {name: None}, state, streaks)
        self.assertEqual([event["kind"] for event in state["history"]], ["failure", "update", "recovery"])
        self.assertEqual(state["notified"], {})
        self.assertEqual(telegram.send.call_count, 3)

    def test_manual_refresh_does_not_count_as_an_alert_scan(self):
        state = {"notified": {}, "success": {}, "offset": 0}
        runtime = monitor.MonitorRuntime({"interval_seconds": 60}, state, Mock())
        snapshot = panel.Snapshot({"Puerto 80 (HTTP)": "sin respuesta"}, checked_at=1700000000)
        with patch.object(monitor, "collect_snapshot", return_value=snapshot), patch.object(monitor, "atomic_write"):
            self.assertIs(runtime.refresh(force=True), snapshot)
        self.assertEqual(runtime.streaks, {})
        runtime.telegram.send.assert_not_called()

    def test_group_delivery_is_independent_and_uses_thread(self):
        state = {"notified": {}, "success": {}, "offset": 0, "group": {"chat_id": "-123", "thread_id": 7, "notified": {}}}
        name = "Timer backup.timer (system)"
        telegram = Mock()
        streaks = {}
        with tempfile.TemporaryDirectory() as folder, patch.object(monitor, "STATE", Path(folder) / "state.json"):
            monitor.deliver_changes(telegram, "123", {name: "ejecución fallida"}, state, {})
            monitor.deliver_changes(telegram, "-123", {name: "ejecución fallida"}, state, streaks, group=True)
            self.assertEqual(state["notified"], state["group"]["notified"])
            self.assertEqual(telegram.send.call_args.kwargs["thread_id"], 7)
            monitor.deliver_changes(telegram, "-123", {name: None}, state, streaks, group=True)
        self.assertIn(name, state["notified"])
        self.assertEqual(state["group"]["notified"], {})

    def test_group_activation_sends_one_initial_snapshot(self):
        state = {"notified": {}, "success": {}, "offset": 0}
        telegram = Mock()
        runtime = monitor.MonitorRuntime({"interval_seconds": 60}, state, telegram)
        snapshot = panel.Snapshot({"Puerto 8080 (HTTP)": "sin respuesta"}, checked_at=1700000000)
        with patch.object(runtime, "refresh", return_value=snapshot), patch.object(monitor, "atomic_write"):
            runtime.bind_group({"chat": {"id": -123, "title": "Grupo de pruebas"}})
        telegram.show_panel.assert_called_once()
        telegram.send.assert_not_called()
        self.assertEqual(state["group"]["notified"], snapshot.results)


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
