"""Automated regression & verification suite for MarTgDonwloader."""
import asyncio
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import archive_helper
import network_probe
import swarm_downloader
import updater


class TestNetworkProbe(unittest.TestCase):
    def test_bot_recommendations_bounds_and_scaling(self):
        slow = network_probe.compute_bot_recommendations(25.0, 22.0, cpu_count=4, ram_gb=8.0)
        fast = network_probe.compute_bot_recommendations(600.0, 500.0, cpu_count=12, ram_gb=32.0)

        for res in (slow, fast):
            self.assertGreaterEqual(res["recommended_bots"], 2)
            self.assertGreater(res["max_bots"], res["recommended_bots"])

        self.assertLessEqual(slow["recommended_bots"], fast["recommended_bots"])
        self.assertLessEqual(slow["max_bots"], fast["max_bots"])
        self.assertAlmostEqual(fast["chan_mbs"], 75.0, places=1)


class TestSwarmScheduler(unittest.TestCase):
    def test_natural_sort_order(self):
        names = ["archive.z10", "archive.z02", "archive.z01", "archive.zip"]
        ordered = sorted(names, key=swarm_downloader.natural_sort_key)
        self.assertEqual(ordered, ["archive.z01", "archive.z02", "archive.z10", "archive.zip"])

    def _make_coord(self, mode: str) -> swarm_downloader.BotSwarmCoordinator:
        with tempfile.TemporaryDirectory() as tmp:
            targets = [
                swarm_downloader.SwarmTarget(
                    task_idx=0,
                    task_key="t0",
                    msg_id=101,
                    filename="part1.bin",
                    dest_path=Path(tmp) / "part1.bin",
                    total_bytes=8 * 1024 * 1024,
                ),
                swarm_downloader.SwarmTarget(
                    task_idx=1,
                    task_key="t1",
                    msg_id=102,
                    filename="part2.bin",
                    dest_path=Path(tmp) / "part2.bin",
                    total_bytes=8 * 1024 * 1024,
                ),
            ]
        coord = swarm_downloader.BotSwarmCoordinator(
            tokens=["111:AAA", "222:BBB"],
            group_id="-100123456",
            targets=targets,
            distribution_mode=mode,
        )
        coord._queue_lock = asyncio.Lock()
        for f_idx, tgt in enumerate(coord.targets):
            fw = swarm_downloader.FileWorkState(target=tgt, part_path=tgt.dest_path.with_suffix(".part"))
            fw.msg_cache = {1: object(), 2: object()}
            fw.slices = [
                swarm_downloader.WorkSlice(file_idx=f_idx, slice_idx=0, start=0, end=4 * 1024 * 1024),
                swarm_downloader.WorkSlice(file_idx=f_idx, slice_idx=1, start=4 * 1024 * 1024, end=8 * 1024 * 1024),
            ]
            coord.file_works.append(fw)
        return coord

    def test_focus_mode_and_one_file_per_bot_lock(self):
        async def _run():
            coord = self._make_coord("focus")
            sl1, wait1 = await coord._claim_slice(1)
            sl2, wait2 = await coord._claim_slice(2)
            self.assertFalse(wait1)
            self.assertFalse(wait2)
            self.assertEqual(sl1.file_idx, 0)
            self.assertEqual(sl2.file_idx, 0)

            # Bot 1 is still finishing slice 0 of file 0 -> must wait instead of jumping to file 1
            sl1_next, wait1_next = await coord._claim_slice(1)
            self.assertIsNone(sl1_next)
            self.assertTrue(wait1_next)

            # Mark bot 1's slice done; now bot 1 can help on file 1
            sl1.status = "done"
            sl1_help, wait1_help = await coord._claim_slice(1)
            self.assertFalse(wait1_help)
            self.assertEqual(sl1_help.file_idx, 1)
            self.assertTrue(coord.bot_states[1].helping)

        asyncio.run(_run())

    def test_spread_mode_distributes_across_files(self):
        async def _run():
            coord = self._make_coord("spread")
            sl1, _ = await coord._claim_slice(1)
            sl2, _ = await coord._claim_slice(2)
            self.assertNotEqual(sl1.file_idx, sl2.file_idx)

        asyncio.run(_run())


class TestArchiveHelper(unittest.TestCase):
    def test_bundled_7z_prioritized(self):
        tools = archive_helper.find_extractors()
        bundled = str(ROOT / "7z.exe")
        self.assertTrue(Path(bundled).exists(), "7z.exe missing in workspace root")
        self.assertTrue((ROOT / "7z.dll").exists(), "7z.dll missing in workspace root")
        self.assertEqual(tools.get("7z"), bundled)

    def test_split_zip_completeness_and_unpack(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            # Plain single zip with CP866-like filename inside + inspect completeness
            zpath = p / "sample.zip"
            with zipfile.ZipFile(zpath, "w") as zf:
                zf.writestr("hello.txt", "world-7z")
            self.assertFalse(archive_helper._is_zip_encrypted(zpath))

            # Missing .z02 detection when .z01 & .zip exist
            z01 = p / "multi.z01"
            mzip = p / "multi.zip"
            z01.write_bytes(b"PK\x07\x08stub")
            with zipfile.ZipFile(mzip, "w") as zf:
                zf.writestr("a.txt", "abc")
            staged = [
                (z01, archive_helper.classify_archive_file("multi.z01")),
                (mzip, archive_helper.classify_archive_file("multi.zip")),
            ]
            # Without z02 but with max_z=1, only z01 is required -> complete
            self.assertIsNone(archive_helper._check_archive_group_completeness(staged, mzip, "multi", "ru"))
            # Add z03 while skipping z02 -> error caught
            z03 = p / "multi.z03"
            z03.write_bytes(b"stub")
            staged.append((z03, archive_helper.classify_archive_file("multi.z03")))
            err = archive_helper._check_archive_group_completeness(staged, mzip, "multi", "ru")
            self.assertIsNotNone(err)
            self.assertIn("multi.z02", err)

            # Password-protected AES zip created via bundled 7z.exe + unpacked cleanly
            src_txt = p / "secret_payload.txt"
            src_txt.write_text("top-secret-42", encoding="utf-8")
            enc_zip = p / "encrypted.zip"
            subprocess.run(
                [str(ROOT / "7z.exe"), "a", "-tzip", "-mem=AES256", "-pPass123!", str(enc_zip), str(src_txt)],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            self.assertTrue(archive_helper._is_zip_encrypted(enc_zip))

            out_dir = p / "unpacked"
            res = archive_helper.unpack_archives_in_dir(
                target_dir=p,
                expected_filenames=["encrypted.zip"],
                delete_sources=False,
                lang="ru",
                unpack_dir=out_dir,
                password="Pass123!",
            )
            self.assertTrue(res["ok"], res)
            extracted = out_dir / "encrypted" / "secret_payload.txt"
            self.assertTrue(extracted.exists())
            self.assertEqual(extracted.read_text(encoding="utf-8"), "top-secret-42")


class TestUiAndI18nIntegrity(unittest.TestCase):
    def test_languages_parity_and_clean_strings(self):
        ru = json.loads((ROOT / "languages" / "ru.json").read_text(encoding="utf-8"))
        en = json.loads((ROOT / "languages" / "en.json").read_text(encoding="utf-8"))
        self.assertEqual(set(ru.keys()), set(en.keys()))

        joined = json.dumps(ru, ensure_ascii=False) + json.dumps(en, ensure_ascii=False)
        self.assertNotIn("раскладке", joined.lower())
        self.assertNotIn("layouts", joined.lower())

    def test_html_js_selectors_and_removed_blocks(self):
        html = (ROOT / "ui" / "index.html").read_text(encoding="utf-8")
        js = (ROOT / "ui" / "app.js").read_text(encoding="utf-8")

        for removed_id in (
            'id="app-splash"',
            'id="sec-speed"',
            'id="pulse-card"',
            'id="btn-font-refresh"',
            'id="btn-lang-refresh"',
            'id="btn-desktop-login"',
            "раскладке",
        ):
            self.assertNotIn(removed_id, html)

        self.assertIn('id="btn-check-account"', html)
        self.assertIn('id="btn-qr-login"', html)

        css = (ROOT / "ui" / "styles.css").read_text(encoding="utf-8")
        self.assertNotIn("--accent-rgb", css)
        self.assertNotIn("var(--text-1)", css)
        self.assertNotIn("var(--text-2)", css)

        html_ids = set(re.findall(r'id="([^"]+)"', html))
        # Dynamic IDs generated at runtime in JS are exempted; all static DOM queries must exist in index.html
        dynamic_ids = {"cselect-floating-portal"}
        js_ids = set(re.findall(r'\$\(\s*["\']#([A-Za-z0-9_-]+)["\']\s*\)', js))
        missing = sorted(i for i in js_ids if i not in html_ids and i not in dynamic_ids)
        self.assertEqual(missing, [], f"Missing DOM IDs referenced in app.js: {missing}")


class TestUpdater(unittest.TestCase):
    def test_version_parsing_and_comparison(self):
        self.assertEqual(updater.APP_VERSION, "1.1.2")
        self.assertEqual(updater.parse_version("v1.2.3"), (1, 2, 3))
        self.assertTrue(updater.is_newer_version("v1.0.1", "1.0.0"))
        self.assertTrue(updater.is_newer_version("1.1.2", "1.1.0"))
        self.assertFalse(updater.is_newer_version("1.0.0", "1.0.0"))
        self.assertFalse(updater.is_newer_version("0.9.9", "1.0.0"))

    def test_github_403_never_leaks_and_falls_back(self):
        from unittest import mock
        with mock.patch.object(updater, "_check_github_web_release", return_value={"ok": False}), \
             mock.patch.object(updater, "_http_get_json", return_value=(403, None)):
            res = updater.check_github_update(lang="ru")
        self.assertFalse(res["ok"])
        self.assertNotIn("403", res["message"])

        with mock.patch.object(updater, "_check_github_web_release", return_value={
            "ok": True,
            "latest_version": "1.2.0",
            "release_url": "https://github.com/izumimiamuragod-dev/MarTgDonwloader/releases/tag/v1.2.0",
            "download_url": "https://github.com/izumimiamuragod-dev/MarTgDonwloader/releases/download/v1.2.0/MarTgDonwloader.exe",
            "asset_name": "MarTgDonwloader.exe",
        }):
            res_web = updater.check_github_update(lang="ru")
        self.assertTrue(res_web["ok"])
        self.assertTrue(res_web["has_update"])
        self.assertEqual(res_web["latest_version"], "1.2.0")


class TestSessionHelpers(unittest.TestCase):
    def test_session_auth_error_detection(self):
        import tdl_backend
        self.assertTrue(tdl_backend.Api._is_session_auth_error("not authorized. please login first"))
        self.assertTrue(tdl_backend.Api._is_session_auth_error("AUTH_KEY_UNREGISTERED"))
        self.assertTrue(tdl_backend.Api._is_session_auth_error("SESSION_REVOKED"))
        self.assertFalse(tdl_backend.Api._is_session_auth_error("all ok"))


class TestStoragePaths(unittest.TestCase):
    def test_frozen_appdata_marlanlan_path(self):
        import storage
        self.assertEqual(storage.LOCAL_APPDATA_DIR.name.lower(), "local")
        expected_frozen = storage.LOCAL_APPDATA_DIR / "MarLanLan" / "MarTgDonwloader"
        self.assertEqual(expected_frozen.parent.name, "MarLanLan")
        self.assertEqual(expected_frozen.name, "MarTgDonwloader")


if __name__ == "__main__":
    unittest.main(verbosity=2)
