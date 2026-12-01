import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from core import checker, installer_update, mods_manager


def make_jar(path, mod_id, name, version="1.0.0", deps=(), logo=None, extra_ids=()):
    toml = ['modLoader="javafml"', 'loaderVersion="[47,)"', 'license="MIT"', ""]
    for mid in (mod_id,) + tuple(extra_ids):
        toml += ["[[mods]]", f'modId="{mid}"', f'version="{version}"',
                 f'displayName="{name}"', 'description="""Un mod de prueba"""']
        if logo:
            toml.append(f'logoFile="{logo}"')
    for dep in deps:
        toml += [f"[[dependencies.{mod_id}]]", f'modId="{dep}"', "mandatory=true",
                 'versionRange="[1,)"', 'ordering="NONE"', 'side="BOTH"']
    toml += [f"[[dependencies.{mod_id}]]", 'modId="forge"', "mandatory=true",
             'versionRange="[47,)"', 'ordering="NONE"', 'side="BOTH"']
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("META-INF/mods.toml", "\n".join(toml))
        z.writestr("META-INF/MANIFEST.MF", "Manifest-Version: 1.0\nImplementation-Version: 9.9.9\n")
        if logo:
            z.writestr(logo, b"\x89PNG fake")


class ModsManagerTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.mc = root / ".minecraft"
        self.mods = self.mc / "mods"
        self.mods.mkdir(parents=True)
        self.patches = [
            mock.patch.object(mods_manager, "CACHE_FILE", str(root / "cache.json")),
            mock.patch.object(mods_manager, "REGISTRY_FILE", str(root / "registry.json")),
        ]
        for p in self.patches:
            p.start()
        make_jar(self.mods / "geckolib-1.20.1-4.4.jar", "geckolib", "GeckoLib", logo="geckolib.png")
        make_jar(self.mods / "mowziesmobs-1.6.jar", "mowziesmobs", "Mowzie's Mobs", deps=("geckolib",))
        make_jar(self.mods / "jei-1.20.1-15.jar", "jei", "Just Enough Items", version="${file.jarVersion}")
        (self.mods / "folder").mkdir()
        (self.mods / "notes.txt").write_text("x")

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self._tmp.cleanup()

    def scan(self):
        return {m["ids"][0]: m for m in mods_manager.scan_mods(str(self.mc))}

    def test_scan_reads_metadata_and_ignores_non_mods(self):
        mods = self.scan()
        self.assertEqual(set(mods), {"geckolib", "mowziesmobs", "jei"})
        self.assertEqual(mods["mowziesmobs"]["name"], "Mowzie's Mobs")
        self.assertEqual(mods["mowziesmobs"]["deps"], ["geckolib"])   # forge se ignora
        self.assertEqual(mods["jei"]["version"], "9.9.9")             # ${file.jarVersion}
        self.assertEqual(mods["geckolib"]["logo"], "geckolib.png")
        self.assertTrue(all(m["enabled"] for m in mods.values()))

    def test_toggle_renames_and_keeps_cache_key(self):
        before = self.scan()["jei"]
        new = mods_manager.set_enabled(before["file"], False, mc_dir=str(self.mc), ids=before["ids"])
        self.assertEqual(new, "jei-1.20.1-15.jar.disabled")
        self.assertTrue((self.mods / new).exists())
        after = self.scan()["jei"]
        self.assertFalse(after["enabled"])
        self.assertEqual(after["key"], before["key"])
        mods_manager.set_enabled(new, True, mc_dir=str(self.mc), ids=after["ids"])
        self.assertTrue(self.scan()["jei"]["enabled"])
        self.assertEqual(mods_manager.disabled_registry(str(self.mc))["ids"], set())

    def test_dependency_analysis(self):
        mods = list(mods_manager.scan_mods(str(self.mc)))
        gecko = next(m for m in mods if m["ids"] == ["geckolib"])
        mowzie = next(m for m in mods if m["ids"] == ["mowziesmobs"])
        self.assertEqual([m["ids"][0] for m in mods_manager.dependents(mods, gecko)], ["mowziesmobs"])
        gecko["enabled"] = False
        self.assertEqual([m["ids"][0] for m in mods_manager.missing_requirements(mods, mowzie)], ["geckolib"])

    def test_disabled_choice_survives_overlay_update(self):
        jei = self.scan()["jei"]
        mods_manager.set_enabled(jei["file"], False, mc_dir=str(self.mc), ids=jei["ids"])
        # La actualización trae una versión nueva con OTRO nombre de archivo.
        make_jar(self.mods / "jei-1.20.1-16.jar", "jei", "Just Enough Items", version="16")
        changed = mods_manager.reapply_disabled(mc_dir=str(self.mc))
        self.assertEqual(changed, 1)
        names = sorted(os.listdir(self.mods))
        self.assertIn("jei-1.20.1-16.jar.disabled", names)
        self.assertNotIn("jei-1.20.1-16.jar", names)

    def test_same_file_restored_by_overlay_replaces_stale_disabled_copy(self):
        jei = self.scan()["jei"]
        mods_manager.set_enabled(jei["file"], False, mc_dir=str(self.mc), ids=jei["ids"])
        make_jar(self.mods / "jei-1.20.1-15.jar", "jei", "Just Enough Items", version="15b")
        mods_manager.reapply_disabled(mc_dir=str(self.mc))
        names = [n for n in os.listdir(self.mods) if n.startswith("jei")]
        self.assertEqual(names, ["jei-1.20.1-15.jar.disabled"])

    def test_checker_counts_disabled_as_installed(self):
        jei = self.scan()["jei"]
        mods_manager.set_enabled(jei["file"], False, mc_dir=str(self.mc), ids=jei["ids"])
        pack = Path(self._tmp.name) / "pack.txt"
        pack.write_text("geckolib-1.20.1-4.4.jar\nmowziesmobs-1.6.jar\njei-1.20.1-15.jar\n", encoding="utf-8")
        with mock.patch.object(checker, "PACK_FILE", str(pack)):
            h = checker.install_health(str(self.mc))
        self.assertEqual(h["missing_count"], 0)
        self.assertEqual(h["disabled_count"], 1)
        self.assertEqual(h["enabled_count"], 2)

    def test_delete_manifest_also_removes_disabled_copy(self):
        jei = self.scan()["jei"]
        mods_manager.set_enabled(jei["file"], False, mc_dir=str(self.mc), ids=jei["ids"])
        src = Path(self._tmp.name) / "overlay"
        src.mkdir()
        (src / "delete.txt").write_text("mods/jei-*.jar\n", encoding="utf-8")
        installer_update.process_deletions(str(src), str(self.mc), lambda _m: None)
        self.assertFalse(any(n.startswith("jei") for n in os.listdir(self.mods)))

    def test_locked_file_gives_friendly_error(self):
        jei = self.scan()["jei"]
        err = PermissionError(13, "denied")
        with mock.patch.object(mods_manager.os, "rename", side_effect=err):
            with self.assertRaises(mods_manager.ModToggleError) as ctx:
                mods_manager.set_enabled(jei["file"], False, mc_dir=str(self.mc), ids=jei["ids"])
        self.assertIn("Cierra Minecraft", str(ctx.exception))

    def test_broken_jar_falls_back_to_file_name(self):
        (self.mods / "weird_mod-1.20.1-2.0.jar").write_bytes(b"not a zip")
        mods = mods_manager.scan_mods(str(self.mc))
        weird = next(m for m in mods if m["file"].startswith("weird"))
        self.assertEqual(weird["name"], "Weird mod")
        self.assertEqual(weird["ids"], [])


if __name__ == "__main__":
    unittest.main()
