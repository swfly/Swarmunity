from __future__ import annotations

import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from zhongling import ui_server
from zhongling.plugins import PluginManager


def _make_plugin_zip(files: dict[str, str | bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, content in files.items():
            raw = content.encode("utf-8") if isinstance(content, str) else content
            zf.writestr(name, raw)
    return buf.getvalue()


class PluginManagerTests(unittest.TestCase):
    def test_import_export_toggle_static_and_uninstall(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pdir = Path(tmp) / "plugins"
            ddir = Path(tmp) / "data"
            mgr = PluginManager(plugins_dir=pdir, data_dir=ddir)
            self.assertEqual(mgr.list_plugins(), [])

            # Nested wrapper folder inside zip (common when zipping a folder)
            zbytes = _make_plugin_zip(
                {
                    "token-receipt/plugin.json": json.dumps(
                        {
                            "id": "token-receipt",
                            "name": "Token 小票",
                            "version": "1.2.0",
                            "author": "daiweixuan",
                            "description": "小票展示",
                            "frontend": {"entry": "frontend/entry.js", "style": "frontend/style.css"},
                            "backend": {"entry": "backend.py"},
                        },
                        ensure_ascii=False,
                    ),
                    "token-receipt/frontend/entry.js": "export const toolbarItems = [];\n",
                    "token-receipt/frontend/style.css": ".receipt { color: red; }\n",
                    "token-receipt/backend.py": (
                        "def register(router, ctx):\n"
                        "    @router.get('/ping')\n"
                        "    async def ping():\n"
                        "        return {'pong': ctx['plugin_id']}\n"
                    ),
                }
            )

            rec = mgr.import_zip(zbytes)
            self.assertEqual(rec["id"], "token-receipt")
            self.assertEqual(rec["name"], "Token 小票")
            self.assertTrue(rec["enabled"])
            self.assertTrue(rec["has_frontend"])
            self.assertTrue(rec["has_style"])
            self.assertTrue(rec["has_backend"])
            self.assertTrue(rec["backend_loaded"])
            self.assertEqual(rec["backend_error"], "")
            self.assertIn("/api/plugins/files/token-receipt/frontend/entry.js?v=", rec["entry_url"])

            # Static file resolution allows JS/CSS and blocks backend .py & traversal
            js_res = mgr.resolve_static_file("token-receipt", "frontend/entry.js")
            self.assertIsNotNone(js_res)
            self.assertIn("javascript", js_res[1])
            self.assertIsNone(mgr.resolve_static_file("token-receipt", "backend.py"))
            self.assertIsNone(mgr.resolve_static_file("token-receipt", "../_state.json"))

            # Toggle disable persists across reload and unloads backend app
            rec_off = mgr.set_enabled("token-receipt", False)
            self.assertFalse(rec_off["enabled"])
            self.assertFalse(rec_off["backend_loaded"])
            self.assertIsNone(mgr.get_backend_app("token-receipt"))

            mgr2 = PluginManager(plugins_dir=pdir, data_dir=ddir)
            listed = mgr2.list_plugins()
            self.assertEqual(len(listed), 1)
            self.assertFalse(listed[0]["enabled"])
            self.assertIsNone(mgr2.get_backend_app("token-receipt"))

            # Export zip round-trip
            exported_bytes, fname = mgr2.export_zip("token-receipt")
            self.assertEqual(fname, "token-receipt-1.2.0.swarmplugin.zip")
            with zipfile.ZipFile(io.BytesIO(exported_bytes), "r") as zf:
                names = set(zf.namelist())
                self.assertIn("plugin.json", names)
                self.assertIn("frontend/entry.js", names)
                self.assertIn("backend.py", names)

            # Uninstall cleans directory and state
            mgr2.uninstall("token-receipt")
            self.assertEqual(mgr2.list_plugins(), [])
            self.assertFalse((pdir / "token-receipt").exists())

    def test_zip_slip_and_bad_manifest_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mgr = PluginManager(plugins_dir=Path(tmp) / "plugins", data_dir=Path(tmp) / "data")

            bad_slip = _make_plugin_zip(
                {
                    "plugin.json": json.dumps({"id": "evil"}),
                    "../escape.txt": "nope",
                }
            )
            with self.assertRaises(ValueError):
                mgr.import_zip(bad_slip)

            bad_id = _make_plugin_zip({"plugin.json": json.dumps({"id": "Bad ID!!"})})
            with self.assertRaises(ValueError):
                mgr.import_zip(bad_id)

            no_manifest = _make_plugin_zip({"entry.js": "export default 1;"})
            with self.assertRaises(ValueError):
                mgr.import_zip(no_manifest)

    def test_broken_backend_is_isolated_and_never_crashes_manager(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mgr = PluginManager(plugins_dir=Path(tmp) / "plugins", data_dir=Path(tmp) / "data")
            zbytes = _make_plugin_zip(
                {
                    "plugin.json": json.dumps({"id": "broken-be", "name": "Broken", "backend": "backend.py"}),
                    "backend.py": "raise RuntimeError('boom on import')\n",
                }
            )
            rec = mgr.import_zip(zbytes)
            self.assertTrue(rec["has_backend"])
            self.assertFalse(rec["backend_loaded"])
            self.assertIn("boom on import", rec["backend_error"])
            self.assertIsNone(mgr.get_backend_app("broken-be"))

    def test_ui_server_plugin_routes_and_live_backend_dispatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mgr = PluginManager(plugins_dir=Path(tmp) / "plugins", data_dir=Path(tmp) / "data")
            zbytes = _make_plugin_zip(
                {
                    "plugin.json": json.dumps(
                        {
                            "id": "demo-receipt",
                            "name": "Demo Receipt",
                            "version": "0.1.0",
                            "frontend": {"entry": "entry.js"},
                            "backend": "backend.py",
                        }
                    ),
                    "entry.js": "export const toolbarItems = [];\n",
                    "backend.py": (
                        "def register(router, ctx):\n"
                        "    @router.get('/hello')\n"
                        "    async def hello(who: str = 'world'):\n"
                        "        return {'msg': f'hi {who}', 'id': ctx['plugin_id']}\n"
                    ),
                }
            )

            with mock.patch.object(ui_server, "plugin_mgr", mgr):
                client = TestClient(ui_server.app, raise_server_exceptions=False)

                r_list0 = client.get("/api/plugins")
                self.assertEqual(r_list0.status_code, 200)
                self.assertEqual(r_list0.json()["plugins"], [])

                r_imp = client.post(
                    "/api/plugins/import",
                    content=zbytes,
                    headers={"Content-Type": "application/zip"},
                )
                self.assertEqual(r_imp.status_code, 200)
                self.assertTrue(r_imp.json()["plugin"]["backend_loaded"])

                # Static JS served with no-store; backend.py blocked (404)
                r_js = client.get("/api/plugins/files/demo-receipt/entry.js")
                self.assertEqual(r_js.status_code, 200)
                self.assertIn("toolbarItems", r_js.text)
                self.assertEqual(client.get("/api/plugins/files/demo-receipt/backend.py").status_code, 404)

                # Live ASGI backend route works immediately without restart
                r_be = client.get("/api/plugin-api/demo-receipt/hello?who=swarm")
                self.assertEqual(r_be.status_code, 200)
                self.assertEqual(r_be.json(), {"msg": "hi swarm", "id": "demo-receipt"})

                # Disabling immediately disables backend dispatch (404)
                r_off = client.post("/api/plugins/demo-receipt/toggle", json={"enabled": False})
                self.assertEqual(r_off.status_code, 200)
                self.assertFalse(r_off.json()["plugin"]["enabled"])
                self.assertEqual(client.get("/api/plugin-api/demo-receipt/hello").status_code, 404)

                # Re-enable brings backend back live
                r_on = client.post("/api/plugins/demo-receipt/toggle", json={"enabled": True})
                self.assertEqual(r_on.status_code, 200)
                self.assertEqual(client.get("/api/plugin-api/demo-receipt/hello").status_code, 200)

                # Export endpoint returns valid zip
                r_exp = client.get("/api/plugins/demo-receipt/export")
                self.assertEqual(r_exp.status_code, 200)
                self.assertIn(".swarmplugin.zip", r_exp.headers.get("content-disposition", ""))

                # Delete uninstalls cleanly
                r_del = client.delete("/api/plugins/demo-receipt")
                self.assertEqual(r_del.status_code, 200)
                self.assertEqual(r_del.json()["plugins"], [])

    def test_plugin_assistant_prompt_and_dynamic_delta(self) -> None:
        from zhongling.assistant_session import AssistantSessionManager

        with tempfile.TemporaryDirectory() as tmp:
            mgr = PluginManager(plugins_dir=Path(tmp) / "plugins", data_dir=Path(tmp) / "data")
            zbytes = _make_plugin_zip(
                {
                    "plugin.json": json.dumps(
                        {
                            "id": "smart-tool",
                            "name": "Smart Tool",
                            "version": "1.0.0",
                            "assistant": {
                                "summary": "执行某个快捷动作",
                                "prompt": "运行 python -m zhongling.ctl plugin-call smart-tool POST /run",
                            },
                        }
                    )
                }
            )
            mgr.import_zip(zbytes)
            block, fp = mgr.build_assistant_plugins_prompt()
            # Progressive disclosure: bootstrap catalog only lists id + summary + plugin-help instruction
            self.assertIn("smart-tool", block)
            self.assertIn("执行某个快捷动作", block)
            self.assertIn("plugin-help <plugin_id>", block)
            self.assertNotIn("plugin-call smart-tool POST /run", block)
            self.assertTrue(len(fp) == 16)

            # Full guide is fetched on demand via get_assistant_guide() / REST endpoint
            guide = mgr.get_assistant_guide("smart-tool")
            self.assertIsNotNone(guide)
            assert guide is not None
            self.assertIn("plugin-call smart-tool POST /run", guide["assistant_prompt"])

            with mock.patch.object(ui_server, "plugin_mgr", mgr):
                client = TestClient(ui_server.app, raise_server_exceptions=False)
                r_guide = client.get("/api/plugins/smart-tool/assistant-guide")
                self.assertEqual(r_guide.status_code, 200)
                self.assertIn("plugin-call smart-tool POST /run", r_guide.json()["assistant_prompt"])
                self.assertEqual(client.get("/api/plugins/missing-plugin/assistant-guide").status_code, 404)

            amgr = AssistantSessionManager(
                daemon_url_fn=lambda: "http://127.0.0.1:3722",
                plugin_mgr=mgr,
                state_file=Path(tmp) / "asst_state.json",
            )
            # First time: delta is injected
            delta1, fp1 = amgr._build_plugins_delta_if_changed("")
            self.assertIn("已启用的社区插件助理能力已更新", delta1)
            self.assertIn("smart-tool", delta1)
            self.assertEqual(fp1, fp)

            # Unchanged fingerprint: zero extra tokens!
            delta2, fp2 = amgr._build_plugins_delta_if_changed(fp1)
            self.assertEqual(delta2, "")
            self.assertEqual(fp2, fp1)

            # Disabling plugin clears prompt & emits revoke notice
            mgr.set_enabled("smart-tool", False)
            delta3, fp3 = amgr._build_plugins_delta_if_changed(fp2)
            self.assertIn("已清空", delta3)
            self.assertEqual(fp3, "")

    def test_plugin_on_unload_lifecycle_hooks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_file = Path(tmp) / "events.log"
            mgr = PluginManager(
                plugins_dir=Path(tmp) / "plugins",
                data_dir=Path(tmp) / "data",
                ui_url_getter=lambda: "http://127.0.0.1:3999",
            )
            zbytes = _make_plugin_zip(
                {
                    "plugin.json": json.dumps(
                        {
                            "id": "bg-worker",
                            "name": "BG Worker",
                            "version": "1.0.0",
                            "backend": "backend.py",
                        }
                    ),
                    "backend.py": (
                        "from pathlib import Path\n"
                        "def register(router, ctx):\n"
                        f"    lf = Path({str(log_file)!r})\n"
                        "    lf.write_text((lf.read_text() if lf.exists() else '') + f'load:{ctx[\"ui_url\"]()}\\n')\n"
                        "    ctx['on_unload'](lambda: lf.write_text((lf.read_text() if lf.exists() else '') + 'unload\\n'))\n"
                        "    @router.get('/ping')\n"
                        "    def ping():\n"
                        "        return {'ok': True}\n"
                    ),
                }
            )
            mgr.import_zip(zbytes)
            lines = log_file.read_text().splitlines()
            self.assertEqual(lines, ["load:http://127.0.0.1:3999"])

            # Disabling calls on_unload
            mgr.set_enabled("bg-worker", False)
            self.assertEqual(log_file.read_text().splitlines(), ["load:http://127.0.0.1:3999", "unload"])

            # Re-enabling loads again, reload unloads old before loading new, shutdown cleans up
            mgr.set_enabled("bg-worker", True)
            mgr.reload()
            mgr.shutdown()
            self.assertEqual(
                log_file.read_text().splitlines(),
                [
                    "load:http://127.0.0.1:3999",
                    "unload",
                    "load:http://127.0.0.1:3999",
                    "unload",
                    "load:http://127.0.0.1:3999",
                    "unload",
                ],
            )

    def test_ui_target_parsing_and_api_exposure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mgr = PluginManager(plugins_dir=Path(tmp) / "plugins", data_dir=Path(tmp) / "data")
            cases = [
                ("p-default", {}, "all"),
                ("p-all", {"ui_target": "all"}, "all"),
                ("p-desk", {"ui_target": "desktop_only"}, "desktop_only"),
                ("p-desk-case", {"ui_target": " Desktop_Only "}, "desktop_only"),
                ("p-invalid", {"ui_target": "mobile_only"}, "all"),
                ("p-non-str", {"ui_target": 123}, "all"),
            ]
            for pid, extra, expected in cases:
                manifest = {"id": pid, "name": pid, **extra}
                zbytes = _make_plugin_zip(
                    {
                        "plugin.json": json.dumps(manifest),
                        "entry.js": "export const toolbarItems = [];\n",
                    }
                )
                rec = mgr.import_zip(zbytes)
                self.assertEqual(rec["ui_target"], expected, f"failed for {pid}")

            with mock.patch.object(ui_server, "plugin_mgr", mgr):
                client = TestClient(ui_server.app, raise_server_exceptions=False)
                r = client.get("/api/plugins")
                self.assertEqual(r.status_code, 200)
                by_id = {p["id"]: p["ui_target"] for p in r.json()["plugins"]}
                for pid, _, expected in cases:
                    self.assertEqual(by_id.get(pid), expected)

    def test_plugin_api_auto_etag_304(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mgr = PluginManager(plugins_dir=Path(tmp) / "plugins", data_dir=Path(tmp) / "data")
            zbytes = _make_plugin_zip(
                {
                    "plugin.json": json.dumps(
                        {"id": "etag-demo", "name": "ETag Demo", "backend": "backend.py"}
                    ),
                    "backend.py": (
                        "def register(router, ctx):\n"
                        "    state = {'v': 1}\n"
                        "    @router.get('/state')\n"
                        "    def get_state():\n"
                        "        return dict(state)\n"
                        "    @router.post('/bump')\n"
                        "    def bump():\n"
                        "        state['v'] += 1\n"
                        "        return dict(state)\n"
                    ),
                }
            )
            mgr.import_zip(zbytes)
            with mock.patch.object(ui_server, "plugin_mgr", mgr):
                client = TestClient(ui_server.app, raise_server_exceptions=False)
                r1 = client.get("/api/plugin-api/etag-demo/state")
                self.assertEqual(r1.status_code, 200)
                self.assertEqual(r1.json(), {"v": 1})
                etag1 = r1.headers.get("etag") or ""
                self.assertTrue(etag1.startswith('W/"'))

                r2 = client.get("/api/plugin-api/etag-demo/state", headers={"If-None-Match": etag1})
                self.assertEqual(r2.status_code, 304)
                self.assertEqual(r2.content, b"")

                r_post = client.post("/api/plugin-api/etag-demo/bump")
                self.assertEqual(r_post.status_code, 200)
                r3 = client.get("/api/plugin-api/etag-demo/state", headers={"If-None-Match": etag1})
                self.assertEqual(r3.status_code, 200)
                self.assertEqual(r3.json(), {"v": 2})
                self.assertNotEqual(r3.headers.get("etag"), etag1)
            mgr.shutdown()


if __name__ == "__main__":
    unittest.main()
