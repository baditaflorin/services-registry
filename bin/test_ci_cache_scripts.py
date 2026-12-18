"""Tests for scripts/ci-cache/*.sh and the agent compose override.

They run the real scripts against throw-away directories; nothing touches Docker
(a stub `docker` binary stands in where a script only checks for it).
"""

import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "scripts" / "ci-cache"
OVERRIDE = REPO / "templates" / "woodpecker-agent-ci-cache.override.yml"
PIPE_PRUNE = SCRIPTS / "variants" / "0pipe-prune.sh"
DAY = 86400

BASH = shutil.which("bash")


def bash(script, *args, env=None, cwd=None):
    full_env = dict(os.environ)
    if env:
        full_env.update(env)
    return subprocess.run(
        [BASH, str(script), *args], capture_output=True, text=True, env=full_env, cwd=cwd, timeout=60
    )


def put(path, kb, age_days=0):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * 1024 * kb)
    stamp = time.time() - age_days * DAY
    os.utime(path, (stamp, stamp))


@unittest.skipUnless(BASH, "bash is required")
class PruneTests(unittest.TestCase):
    prune_script = SCRIPTS / "prune.sh"

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ci-cache-test-"))
        self.root = self.tmp / "woodpecker-ci"
        for name in ("go-build", "go-mod", "npm"):
            (self.root / name).mkdir(parents=True)

    def tearDown(self):
        for path in self.tmp.rglob("*"):
            try:
                path.chmod(path.stat().st_mode | stat.S_IWUSR)
            except OSError:
                pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_under_the_cap_nothing_is_deleted(self):
        put(self.root / "go-build" / "aa" / "old", 100, age_days=60)
        result = bash(self.prune_script, "--root", str(self.root), "--go-build-max-mb", "50")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.root / "go-build" / "aa" / "old").exists())

    def test_over_the_cap_deletes_oldest_first_and_stops_when_under(self):
        put(self.root / "go-build" / "aa" / "old", 1100, age_days=40)
        put(self.root / "go-build" / "bb" / "mid", 1100, age_days=10)
        put(self.root / "go-build" / "cc" / "new", 1100, age_days=0)
        # 2 MB cap: deleting old and mid reaches it, so the newest entry must survive and the run succeeds
        result = bash(self.prune_script, "--root", str(self.root), "--go-build-max-mb", "2")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse((self.root / "go-build" / "aa" / "old").exists())
        self.assertFalse((self.root / "go-build" / "bb" / "mid").exists())
        self.assertTrue((self.root / "go-build" / "cc" / "new").exists(), "the newest entry must survive")

    def test_dry_run_deletes_nothing(self):
        put(self.root / "npm" / "a", 1100, age_days=40)
        put(self.root / "npm" / "b", 1100, age_days=40)
        result = bash(self.prune_script, "--root", str(self.root), "--npm-max-mb", "1", "--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("dry run", result.stdout)
        self.assertTrue((self.root / "npm" / "a").exists() and (self.root / "npm" / "b").exists())

    def test_same_day_entries_are_trimmed_by_size(self):
        entry = self.root / "go-build" / "aa" / "entry"
        put(entry, 1500)
        stamp = time.time() - 3600
        os.utime(entry, (stamp, stamp))
        result = bash(PIPE_PRUNE, "--root", str(self.root), "--go-build-max-mb", "1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(entry.exists())
        self.assertIn("low-water", result.stdout)

    def test_temporary_and_recent_entries_are_not_pruned(self):
        for name in ("tmp-cache", "entry.partial", "fresh"):
            put(self.root / "go-build" / name, 600)
        result = bash(PIPE_PRUNE, "--root", str(self.root), "--go-build-max-mb", "1")
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        for name in ("tmp-cache", "entry.partial", "fresh"):
            self.assertTrue((self.root / "go-build" / name).exists())

    def test_modcache_prunes_old_read_only_modules_but_keeps_recent_ones(self):
        old_mod = self.root / "go-mod" / "github.com" / "x" / "y@v1.0.0"
        new_mod = self.root / "go-mod" / "github.com" / "x" / "z@v2.0.0"
        put(old_mod / "big.go", 1500, age_days=60)
        put(new_mod / "big.go", 10, age_days=1)
        for target in (old_mod / "big.go", old_mod):  # Go leaves the module cache read-only
            target.chmod(0o444 if target.is_file() else 0o555)
        os.utime(old_mod, (time.time() - 60 * DAY,) * 2)
        result = bash(self.prune_script, "--root", str(self.root), "--go-mod-max-mb", "1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(old_mod.exists(), "old read-only module directory should be removed")
        self.assertTrue(new_mod.exists(), "a recently written module must be kept")

    def test_modcache_never_goes_below_the_minimum_age(self):
        recent = self.root / "go-mod" / "github.com" / "x" / "y@v1.0.0"
        put(recent / "big.go", 1500, age_days=2)
        result = bash(
            self.prune_script, "--root", str(self.root), "--go-mod-max-mb", "1", "--mod-min-age-days", "14"
        )
        self.assertEqual(result.returncode, 3, "the cap cannot be reached, and the run says so: " + result.stderr)
        self.assertTrue(recent.exists(), "in-use-looking modules are never pruned even over the cap")

    def test_characterizes_unsafe_deletion_of_module_with_live_reader(self):
        # Characterization of the current bug, not desired behavior or a safety test.
        # Replace this assertion with an exclusion test when a shared barrier exists.
        module = self.root / "go-mod" / "github.com" / "x" / "y@v1.0.0"
        source = module / "big.go"
        put(source, 1500, age_days=60)
        os.utime(module, (time.time() - 60 * DAY,) * 2)
        with source.open("rb") as reader:
            result = bash(self.prune_script, "--root", str(self.root), "--go-mod-max-mb", "1")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertFalse(source.exists(), "a live reader is not an exclusion barrier")
            self.assertEqual(reader.read(1), b"x")
            with self.assertRaises(FileNotFoundError):
                source.open("rb")

    def test_a_symlinked_cache_directory_is_never_followed(self):
        outside = self.tmp / "outside"
        outside.mkdir()
        victim = outside / "precious"
        put(victim, 1100, age_days=90)
        shutil.rmtree(self.root / "go-build")
        os.symlink(outside, self.root / "go-build")
        result = bash(self.prune_script, "--root", str(self.root), "--go-build-max-mb", "1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("refusing symlinked", result.stdout)
        self.assertTrue(victim.exists(), "a file behind a symlinked cache directory must never be deleted")

    def test_symlinks_inside_the_cache_are_not_followed_either(self):
        outside = self.tmp / "outside2"
        put(outside / "precious", 1100, age_days=90)
        planted = self.root / "go-mod" / "github.com" / "x"
        planted.mkdir(parents=True)
        os.symlink(outside, planted / "evil@v1.0.0")
        big = self.root / "go-mod" / "github.com" / "x" / "big@v1.0.0"
        put(big / "f.go", 3000, age_days=60)
        os.utime(big, (time.time() - 60 * DAY,) * 2)  # the module directory itself must look old too
        result = bash(self.prune_script, "--root", str(self.root), "--go-mod-max-mb", "1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(big.exists(), "the old module is pruned, so the cap is reached")
        self.assertTrue((outside / "precious").exists(), "must not reach through a planted symlink")

    def test_a_cache_that_stays_over_its_cap_is_a_failure_with_an_alert_line(self):
        # the newest file can never be deleted, so a 1 MB cap is unreachable: that must not look like success
        put(self.root / "go-build" / "cc" / "new", 1100, age_days=0)
        result = bash(self.prune_script, "--root", str(self.root), "--go-build-max-mb", "1")
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertIn("ALERT", result.stderr)
        self.assertIn("go-build", result.stderr)
        self.assertIn("still", result.stdout, "the existing 'still N MB' log line is read by the journal check")
        self.assertTrue((self.root / "go-build" / "cc" / "new").exists())

    def test_an_unreachable_module_cache_cap_is_a_failure_too(self):
        put(self.root / "go-mod" / "github.com" / "x" / "y@v1.0.0" / "big.go", 1500, age_days=2)
        result = bash(self.prune_script, "--root", str(self.root), "--go-mod-max-mb", "1")
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertIn("go-mod", result.stderr)

    def test_dry_run_never_fails_on_a_cap_it_has_not_tried_to_reach(self):
        put(self.root / "npm" / "a", 1100, age_days=0)
        result = bash(self.prune_script, "--root", str(self.root), "--npm-max-mb", "1", "--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("ALERT", result.stderr)

    def prom_values(self, path):
        values = {}
        for line in Path(path).read_text().splitlines():
            if line and not line.startswith("#"):
                name, value = line.rsplit(" ", 1)
                values[name] = float(value)
        return values

    def test_prom_file_reports_size_cap_and_over_cap_per_cache(self):
        put(self.root / "go-build" / "aa" / "f", 2048, age_days=0)  # 2 MB, cap 1 MB: unreachable
        put(self.root / "npm" / "a", 100, age_days=0)  # 1 MB rounded up, cap 5 MB: fine
        prom = self.tmp / "textfile" / "ci-cache-prune.prom"
        prom.parent.mkdir()
        before = time.time()
        result = bash(
            self.prune_script, "--root", str(self.root), "--go-build-max-mb", "1", "--npm-max-mb", "5",
            "--prom", str(prom),
        )
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        values = self.prom_values(prom)
        mb = 1024 * 1024
        # du counts directory blocks on ext4/overlayfs (4 KB each, CI) and not on APFS, so a 2 MB file
        # measures 2 or 3 MB depending on the filesystem: the size is a whole number of MB in that range
        size = values['ci_cache_prune_size_bytes{cache="go-build"}']
        self.assertEqual(size % mb, 0, "sizes are rounded up to whole MB, then converted to bytes")
        self.assertTrue(2 * mb <= size <= 3 * mb, size)
        self.assertEqual(values['ci_cache_prune_cap_bytes{cache="go-build"}'], 1 * mb)
        self.assertEqual(values['ci_cache_prune_over_cap{cache="go-build"}'], 1)
        self.assertEqual(values['ci_cache_prune_over_cap{cache="npm"}'], 0)
        self.assertEqual(values['ci_cache_prune_over_cap{cache="go-mod"}'], 0)
        self.assertEqual(values['ci_cache_prune_cap_bytes{cache="npm"}'], 5 * mb)
        self.assertGreaterEqual(values["ci_cache_prune_last_run_timestamp_seconds"], int(before))
        self.assertEqual(stat.S_IMODE(prom.stat().st_mode), 0o644)
        self.assertEqual([p.name for p in prom.parent.iterdir()], ["ci-cache-prune.prom"], "no temp file left behind")
        text = prom.read_text()
        for metric in ("last_run_timestamp_seconds", "size_bytes", "cap_bytes", "over_cap"):
            self.assertIn(f"# TYPE ci_cache_prune_{metric} gauge", text)

    def test_prom_file_says_zero_when_every_cache_is_under_its_cap(self):
        put(self.root / "go-build" / "aa" / "f", 100, age_days=0)
        prom = self.tmp / "ci-cache-prune.prom"
        result = bash(self.prune_script, "--root", str(self.root), "--prom", str(prom))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        values = self.prom_values(prom)
        for cache in ("go-build", "go-mod", "npm"):
            self.assertEqual(values[f'ci_cache_prune_over_cap{{cache="{cache}"}}'], 0)

    def test_prom_file_is_not_written_in_a_dry_run(self):
        prom = self.tmp / "ci-cache-prune.prom"
        result = bash(self.prune_script, "--root", str(self.root), "--prom", str(prom), "--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(prom.exists())

    def test_an_unwritable_prom_path_warns_but_does_not_change_the_prune_result(self):
        put(self.root / "go-build" / "aa" / "f", 100, age_days=0)
        result = bash(self.prune_script, "--root", str(self.root), "--prom", str(self.tmp / "nodir" / "x.prom"))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("WARNING", result.stderr)

    def test_a_cache_exactly_at_its_cap_is_not_over_it(self):
        put(self.root / "npm" / "a", 1000, age_days=0)  # about 1 MB on disk, rounded up to exactly 1
        prom = self.tmp / "ci-cache-prune.prom"
        result = bash(self.prune_script, "--root", str(self.root), "--npm-max-mb", "1", "--prom", str(prom))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.prom_values(prom)['ci_cache_prune_over_cap{cache="npm"}'], 0)
        self.assertEqual(self.prom_values(prom)['ci_cache_prune_size_bytes{cache="npm"}'], 1024 * 1024)

    def test_prom_path_must_be_absolute(self):
        result = bash(self.prune_script, "--root", str(self.root), "--prom", "relative.prom", cwd=self.tmp)
        self.assertEqual(result.returncode, 2)
        self.assertIn("--prom must be an absolute path", result.stderr)
        self.assertFalse((self.tmp / "relative.prom").exists())

    def test_refuses_dangerous_or_missing_roots(self):
        for bad in ("/", "/tmp", "/var/cache", "relative/path", str(self.tmp / "missing")):
            with self.subTest(root=bad):
                result = bash(self.prune_script, "--root", bad)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)

    def test_rejects_non_numeric_limits(self):
        result = bash(self.prune_script, "--root", str(self.root), "--npm-max-mb", "lots")
        self.assertEqual(result.returncode, 2)


GO_CACHE_README = (
    "This directory holds cached build artifacts from the Go build system.\n"
    'Run "go clean -cache" if the directory is getting too large.\n'
)


@unittest.skipUnless(BASH, "bash is required")
class PipePruneTests(PruneTests):
    prune_script = PIPE_PRUNE

    def go_cache(self, name="vol", readme=True):
        """A directory shaped like a Go build cache inside a (fake) Docker volume."""
        cache = self.tmp / "volumes" / name / "_data"
        cache.mkdir(parents=True)
        if readme:
            (cache / "README").write_text(GO_CACHE_README)
        return cache

    def run_extra(self, spec, *args):
        return bash(self.prune_script, "--root", str(self.root), "--extra-go-cache", spec, *args)

    def test_an_extra_go_cache_is_trimmed_oldest_first_to_its_low_water_mark(self):
        cache = self.go_cache()
        for index, age in enumerate((5, 4, 3, 2, 1)):
            put(cache / "ab" / f"f{index}", 1000, age_days=age)
        result = self.run_extra(f"vol={cache}:3")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse((cache / "ab" / "f0").exists(), "the oldest entry goes first")
        self.assertFalse((cache / "ab" / "f1").exists())
        self.assertTrue((cache / "ab" / "f4").exists(), "the newest entry survives")
        self.assertTrue((cache / "README").exists(), "the README that marks the cache is never deleted")
        self.assertIn("trimmed by size", result.stdout)
        self.assertIn("extra-vol", result.stdout)

    def test_an_extra_go_cache_under_its_cap_is_left_alone(self):
        cache = self.go_cache()
        put(cache / "ab" / "old", 500, age_days=40)
        result = self.run_extra(f"vol={cache}:5")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue((cache / "ab" / "old").exists())
        self.assertIn("nothing to do", result.stdout)

    def test_a_directory_without_the_go_readme_is_refused_and_never_touched(self):
        notes = self.go_cache(name="notes", readme=False)
        for index in range(3):
            put(notes / "docs" / f"f{index}", 1000, age_days=60)
        result = self.run_extra(f"notes={notes}:1")
        self.assertEqual(result.returncode, 3, "still over its cap, so the unit must show as failed")
        self.assertIn("no Go build cache README", result.stderr)
        self.assertIn("extra-notes", result.stderr)
        for index in range(3):
            self.assertTrue((notes / "docs" / f"f{index}").exists(), "a directory that is not a Go cache is never emptied")

    def test_a_refused_directory_under_its_cap_only_warns(self):
        notes = self.go_cache(name="notes", readme=False)
        put(notes / "docs" / "f", 100, age_days=60)
        result = self.run_extra(f"notes={notes}:50")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("refusing to touch", result.stderr)
        self.assertTrue((notes / "docs" / "f").exists())

    def test_a_readme_that_is_not_the_go_readme_does_not_count(self):
        notes = self.go_cache(name="notes", readme=False)
        (notes / "README").write_text("my notes, please do not delete anything here\n")
        put(notes / "docs" / "f", 3000, age_days=60)
        result = self.run_extra(f"notes={notes}:1")
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertTrue((notes / "docs" / "f").exists())

    def test_a_missing_extra_directory_is_skipped(self):
        result = self.run_extra(f"gone={self.tmp / 'nowhere' / '_data'}:5")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("does not exist, skipping", result.stdout)

    def test_a_symlinked_extra_directory_is_never_followed(self):
        real = self.go_cache(name="real")
        victim = real / "ab" / "precious"
        put(victim, 3000, age_days=90)
        link = self.tmp / "volumes" / "link"
        os.symlink(real, link)
        result = self.run_extra(f"link={link}:1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("refusing symlinked", result.stdout)
        self.assertTrue(victim.exists())

    def test_extra_go_cache_arguments_are_validated(self):
        cache = self.go_cache()
        for spec in (
            "",
            "novalue",
            f"UPPER={cache}:5",
            f"vol=relative/dir:5",
            f"vol={cache}/../x:5",
            f"vol={cache}//x:5",
            f"vol={cache}:five",
            f"vol={cache}",
            f"-bad={cache}:5",
        ):
            with self.subTest(spec=spec):
                result = self.run_extra(spec)
                self.assertEqual(result.returncode, 2, f"{spec!r}: {result.stdout}{result.stderr}")
        twice = bash(
            self.prune_script, "--root", str(self.root),
            "--extra-go-cache", f"vol={cache}:5", "--extra-go-cache", f"vol={cache}:6",
        )
        self.assertEqual(twice.returncode, 2, twice.stdout + twice.stderr)
        self.assertIn("used twice", twice.stderr)

    def test_a_dry_run_deletes_nothing_in_an_extra_go_cache(self):
        cache = self.go_cache()
        put(cache / "ab" / "old", 3000, age_days=30)
        result = self.run_extra(f"vol={cache}:1", "--dry-run")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue((cache / "ab" / "old").exists())
        self.assertIn("would delete", result.stdout)

    def test_an_extra_go_cache_that_cannot_reach_its_cap_is_an_alert(self):
        cache = self.go_cache()
        put(cache / "ab" / "new", 3000, age_days=0)  # written just now: never deleted
        result = self.run_extra(f"vol={cache}:1")
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertIn("ALERT", result.stderr)
        self.assertIn("extra-vol", result.stderr)

    def test_extra_go_caches_are_reported_in_the_prom_file(self):
        cache = self.go_cache()
        put(cache / "ab" / "old", 2000, age_days=30)
        put(cache / "cd" / "old", 2000, age_days=29)
        prom = self.tmp / "textfile" / "ci-cache-prune.prom"
        prom.parent.mkdir()
        result = self.run_extra(f"vol={cache}:3", "--prom", str(prom))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        values = self.prom_values(prom)
        self.assertEqual(values['ci_cache_prune_cap_bytes{cache="extra-vol"}'], 3 * 1024 * 1024)
        self.assertEqual(values['ci_cache_prune_over_cap{cache="extra-vol"}'], 0)
        self.assertLessEqual(values['ci_cache_prune_size_bytes{cache="extra-vol"}'], 3 * 1024 * 1024)

    def test_two_extra_go_caches_are_trimmed_independently(self):
        first, second = self.go_cache(name="one"), self.go_cache(name="two")
        put(first / "ab" / "old", 3000, age_days=9)
        put(second / "ab" / "old", 3000, age_days=9)
        result = bash(
            self.prune_script, "--root", str(self.root),
            "--extra-go-cache", f"one={first}:1", "--extra-go-cache", f"two={second}:50",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse((first / "ab" / "old").exists())
        self.assertTrue((second / "ab" / "old").exists(), "the second cache is under its own cap")

    def test_the_shard_directories_of_a_go_cache_survive_a_full_trim(self):
        # a build that is already running does not create the 00..ff directories again, so a trim
        # that removed an emptied one would fail its next write
        cache = self.go_cache()
        put(cache / "ab" / "old", 2000, age_days=9)
        put(self.root / "go-build" / "cd" / "old", 2000, age_days=9)
        result = self.run_extra(f"vol={cache}:1", "--go-build-max-mb", "1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse((cache / "ab" / "old").exists())
        self.assertTrue((cache / "ab").is_dir(), "the emptied shard directory stays")
        self.assertFalse((self.root / "go-build" / "cd" / "old").exists())
        self.assertTrue((self.root / "go-build" / "cd").is_dir(), "the same holds for --root's go-build")

    def test_help_lists_the_extra_go_cache_option(self):
        result = bash(self.prune_script, "--help")
        self.assertEqual(result.returncode, 0)
        self.assertIn("--extra-go-cache", result.stdout)
        self.assertNotIn("set -euo pipefail", result.stdout)


@unittest.skipUnless(BASH, "bash is required")
class InstallHostTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ci-cache-install-"))
        stub_dir = self.tmp / "bin"
        stub_dir.mkdir()
        docker = stub_dir / "docker"
        docker.write_text("#!/bin/sh\nexit 0\n")
        docker.chmod(0o755)
        self.env = {"PATH": f"{stub_dir}:{os.environ['PATH']}"}

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_dry_run_creates_nothing_and_prints_the_next_steps(self):
        root = self.tmp / "cache"
        result = bash(SCRIPTS / "install-host.sh", "--root", str(root), "--min-free-gb", "0", env=self.env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(root.exists())
        self.assertIn("woodpecker-agent-ci-cache.override.yml", result.stdout)
        self.assertIn("docker inspect", result.stdout)
        self.assertIn("HOLD the agent", result.stdout)

    def test_apply_creates_the_three_directories(self):
        root = self.tmp / "cache"
        result = bash(SCRIPTS / "install-host.sh", "--root", str(root), "--min-free-gb", "0", "--apply", env=self.env)
        self.assertEqual(result.returncode, 0, result.stderr)
        for name in ("go-build", "go-mod", "npm"):
            self.assertTrue((root / name).is_dir(), name)

    def test_refuses_when_there_is_not_enough_free_disk(self):
        root = self.tmp / "cache"
        result = bash(
            SCRIPTS / "install-host.sh", "--root", str(root), "--min-free-gb", "99999999", "--apply", env=self.env
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("not enough free disk", result.stderr)
        self.assertFalse(root.exists())

    def compose_dir(self, service="woodpecker-agent", filename="compose.yml"):
        d = self.tmp / "agent"
        d.mkdir(exist_ok=True)
        (d / filename).write_text(
            f"services:\n  {service}:\n    image: example/agent:1\n    restart: always\n"
        )
        return d

    def host_args(self, d, **extra):
        args = ["--root", str(self.tmp / "cache"), "--min-free-gb", "0", "--compose-dir", str(d),
                "--compose-file", "compose.yml", "--service", "woodpecker-agent", "--project", "own-agent"]
        for key, value in extra.items():
            args += [f"--{key}", value]
        return args

    def test_host_aware_dry_run_uses_the_hosts_real_names_and_writes_nothing(self):
        d = self.compose_dir()
        result = bash(SCRIPTS / "install-host.sh", *self.host_args(d), env=self.env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((d / "woodpecker-agent-ci-cache.override.yml").exists())
        self.assertIn("-p own-agent -f compose.yml -f woodpecker-agent-ci-cache.override.yml config", result.stdout)
        self.assertIn(f"apply-agent.sh --compose-dir {d} --compose-file compose.yml --service woodpecker-agent --project own-agent", result.stdout)
        self.assertIn("label wp_uuid", result.stdout)
        self.assertNotIn("com.woodpecker-ci.step", result.stdout)
        self.assertNotIn("woodpecker-cross-host-agent", result.stdout)

    def test_apply_writes_an_override_for_the_hosts_service_with_tight_permissions(self):
        d = self.compose_dir()
        result = bash(SCRIPTS / "install-host.sh", *self.host_args(d), "--apply", env=self.env)
        self.assertEqual(result.returncode, 0, result.stderr)
        target = d / "woodpecker-agent-ci-cache.override.yml"
        text = target.read_text()
        self.assertIn("\n  woodpecker-agent:\n", text)
        self.assertNotIn("woodpecker-cross-host-agent:", text)
        self.assertIn("WOODPECKER_BACKEND_DOCKER_VOLUMES", text)
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
        again = bash(SCRIPTS / "install-host.sh", *self.host_args(d), "--apply", env=self.env)
        self.assertEqual(again.returncode, 0, "re-applying the same override is idempotent")

    def test_refuses_to_overwrite_a_different_existing_override(self):
        d = self.compose_dir()
        (d / "woodpecker-agent-ci-cache.override.yml").write_text("services: {}\n")
        result = bash(SCRIPTS / "install-host.sh", *self.host_args(d), "--apply", env=self.env)
        self.assertEqual(result.returncode, 2)
        self.assertIn("refusing to overwrite", result.stderr)
        self.assertEqual((d / "woodpecker-agent-ci-cache.override.yml").read_text(), "services: {}\n")

    def test_a_service_that_is_not_in_the_compose_file_is_refused(self):
        d = self.compose_dir(service="something-else")
        result = bash(SCRIPTS / "install-host.sh", *self.host_args(d), "--apply", env=self.env)
        self.assertEqual(result.returncode, 2)
        self.assertIn("bogus service", result.stderr)
        self.assertFalse((d / "woodpecker-agent-ci-cache.override.yml").exists())

    def test_service_and_project_names_are_validated(self):
        d = self.compose_dir()
        for flag, value in (("service", "a;rm -rf /"), ("project", "x y"), ("compose-file", "../x.yml")):
            with self.subTest(flag=flag):
                args = self.host_args(d)
                args += [f"--{flag}", value]
                result = bash(SCRIPTS / "install-host.sh", *args, env=self.env)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)

    def test_refuses_without_docker(self):
        empty = self.tmp / "nodocker"
        empty.mkdir()
        for tool in ("bash", "dirname", "df", "awk", "install", "mkdir", "sed", "cat"):
            found = shutil.which(tool)
            if found:
                os.symlink(found, empty / tool)
        result = subprocess.run(
            [BASH, str(SCRIPTS / "install-host.sh"), "--root", str(self.tmp / "c")],
            capture_output=True,
            text=True,
            env={"PATH": str(empty)},
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("docker is not installed", result.stderr)



STUB_DOCKER = r"""#!/bin/sh
# Stub docker for apply-agent.sh tests. State lives in files under $STUB_DIR.
echo "$*" >> "$STUB_DIR/calls.log"
pop() { # pop the first line of a sequence file; echo the default when it is empty
  f="$STUB_DIR/$1"
  if [ -s "$f" ]; then head -n1 "$f"; tail -n +2 "$f" > "$f.new"; mv "$f.new" "$f"; else echo "$2"; fi
}
case "$1" in
  ps)
    n="$(pop ps-seq 0)"; i=0
    while [ "$i" -lt "$n" ]; do echo "step$i"; i=$((i+1)); done ;;
  inspect) pop health-seq "${STUB_HEALTH:-healthy}" ;;
  compose)
    case " $* " in
      *" config --services "*) printf '%s\n' "${STUB_SERVICES:-woodpecker-agent}" ;;
      *" config "*)
        echo "services:"; echo "  woodpecker-agent:"; echo "    environment:"
        [ "${STUB_HAS_VOLUMES:-1}" = "1" ] && echo "      WOODPECKER_BACKEND_DOCKER_VOLUMES: /x:/root/.npm" ;;
      *" ps -q "*) echo cid123 ;;
      *) : ;;
    esac ;;
esac
exit 0
"""


@unittest.skipUnless(BASH, "bash is required")
class ApplyAgentTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ci-cache-apply-"))
        self.stub_dir = self.tmp / "stub"
        self.stub_dir.mkdir()
        docker = self.stub_dir / "docker"
        docker.write_text(STUB_DOCKER)
        docker.chmod(0o755)
        self.agent = self.tmp / "agent"
        self.agent.mkdir()
        (self.agent / "compose.yml").write_text("services:\n  woodpecker-agent:\n    image: x\n")
        (self.agent / "woodpecker-agent-ci-cache.override.yml").write_text("services: {}\n")
        self.env = {
            "PATH": f"{self.stub_dir}:{os.environ['PATH']}",
            "STUB_DIR": str(self.stub_dir),
            "CI_CACHE_POLL_SECONDS": "0",
            "CI_CACHE_HEALTH_WAIT_SECONDS": "0",
        }

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_apply(self, *extra, env=None):
        args = ["--compose-dir", str(self.agent), "--compose-file", "compose.yml",
                "--service", "woodpecker-agent", "--project", "own-agent", "--stable", "0", *extra]
        return bash(SCRIPTS / "apply-agent.sh", *args, env={**self.env, **(env or {})})

    def calls(self):
        path = self.stub_dir / "calls.log"
        return path.read_text().splitlines() if path.exists() else []

    def ups(self):
        return [c for c in self.calls() if " up -d " in c]

    def test_dry_run_changes_nothing(self):
        result = self.run_apply("--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.ups(), [])
        self.assertIn("would wait", result.stdout)

    def test_waits_for_the_host_to_be_idle_then_recreates_only_the_agent_with_the_override(self):
        (self.stub_dir / "ps-seq").write_text("3\n2\n1\n0\n")
        result = self.run_apply()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        ups = self.ups()
        self.assertEqual(len(ups), 1, ups)
        self.assertIn("-p own-agent", ups[0])
        self.assertIn("-f woodpecker-agent-ci-cache.override.yml", ups[0])
        self.assertTrue(ups[0].endswith("up -d woodpecker-agent"), ups[0])
        ps_calls = [c for c in self.calls() if c.startswith("ps ")]
        self.assertGreaterEqual(len(ps_calls), 4, "it must keep polling while steps are running")
        self.assertTrue((self.agent / ".ci-cache-cutover").exists())

    def test_idle_detection_uses_the_label_every_step_container_carries(self):
        # regression: an earlier draft filtered on a label step containers do not have, so a busy
        # host looked idle and a running pipeline was killed
        self.run_apply()
        ps_calls = [c for c in self.calls() if c.startswith("ps ")]
        self.assertTrue(ps_calls)
        for call in ps_calls:
            self.assertIn("label=wp_uuid", call)
            self.assertNotIn("com.woodpecker-ci.step", call)

    def test_never_idle_means_nothing_is_changed(self):
        (self.stub_dir / "ps-seq").write_text("1\n" * 5000)
        result = self.run_apply("--max-wait", "0")
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertEqual(self.ups(), [])
        self.assertIn("nothing was changed", result.stderr)

    def test_refuses_when_compose_would_manage_a_second_service(self):
        result = self.run_apply(env={"STUB_SERVICES": "woodpecker-agent\nbogus"})
        self.assertEqual(result.returncode, 2)
        self.assertEqual(self.ups(), [])

    def test_refuses_when_the_override_does_not_set_the_volumes(self):
        result = self.run_apply(env={"STUB_HAS_VOLUMES": "0"})
        self.assertEqual(result.returncode, 2)
        self.assertEqual(self.ups(), [])

    def test_an_unhealthy_agent_is_rolled_back_automatically(self):
        result = self.run_apply(env={"STUB_HEALTH": "unhealthy"})
        self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
        ups = self.ups()
        self.assertEqual(len(ups), 2, ups)
        self.assertIn("-f woodpecker-agent-ci-cache.override.yml", ups[0])
        self.assertNotIn("override", ups[1], "the automatic rollback must use the base compose file alone")

    def test_rollback_mode_uses_the_base_compose_file_and_records_the_time(self):
        result = self.run_apply("--rollback")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        ups = self.ups()
        self.assertEqual(len(ups), 1)
        self.assertNotIn("override", ups[0])
        self.assertTrue((self.agent / ".ci-cache-rollback").exists())

    def test_arguments_are_validated(self):
        for flag, value in (("service", "a b"), ("project", "x;y"), ("compose-file", "../c.yml")):
            with self.subTest(flag=flag):
                args = ["--compose-dir", str(self.agent), "--compose-file", "compose.yml",
                        "--service", "woodpecker-agent", "--project", "own-agent", f"--{flag}", value]
                result = bash(SCRIPTS / "apply-agent.sh", *args, env=self.env)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertEqual(self.ups(), [])

@unittest.skipUnless(BASH, "bash is required")
class BenchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ci-cache-bench-"))
        self.src = self.tmp / "svc"
        self.src.mkdir()
        (self.src / "go.mod").write_text("module example.com/svc\n\ngo 1.25\n")
        self.other = self.tmp / "other"
        self.other.mkdir()
        (self.other / "go.mod").write_text("module example.com/other\n\ngo 1.25\n")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_dry_run_prints_the_four_docker_runs_without_running_docker(self):
        result = bash(
            SCRIPTS / "bench.sh", "--src", str(self.src), "--other-src", str(self.other), "--dry-run",
            env={"TMPDIR": str(self.tmp)},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        runs = [line for line in result.stdout.splitlines() if "docker run" in line]
        self.assertEqual(len(runs), 4, result.stdout)
        self.assertIn("/root/.cache/go-build", runs[0])
        self.assertIn("/go/pkg/mod", runs[0])
        self.assertIn("golang:1.25", runs[0])
        for label in ("cold", "warm", "prime-other", "warm-other"):
            self.assertIn(f"[dry-run] {label}:", result.stdout)

    def test_exit_status_is_not_masked_by_the_cleanup_trap(self):
        result = bash(SCRIPTS / "bench.sh", "--src", str(self.tmp / "does-not-exist"), "--dry-run")
        self.assertEqual(result.returncode, 2)

    def test_requires_a_go_module(self):
        (self.src / "go.mod").unlink()
        result = bash(SCRIPTS / "bench.sh", "--src", str(self.src), "--dry-run")
        self.assertEqual(result.returncode, 2)
        self.assertIn("no go.mod", result.stderr)

    def test_without_docker_it_refuses_unless_dry_run(self):
        empty = self.tmp / "nodocker"
        empty.mkdir()
        for tool in ("bash", "mktemp", "rm", "dirname", "sed", "mkdir"):
            found = shutil.which(tool)
            if found:
                os.symlink(found, empty / tool)
        result = subprocess.run(
            [BASH, str(SCRIPTS / "bench.sh"), "--src", str(self.src)],
            capture_output=True,
            text=True,
            env={"PATH": str(empty)},
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("docker is required", result.stderr)


class OverrideFileTests(unittest.TestCase):
    def setUp(self):
        self.text = OVERRIDE.read_text()

    def test_mounts_exactly_the_three_default_cache_paths(self):
        value = re.search(r"WOODPECKER_BACKEND_DOCKER_VOLUMES: >-\n\s+(\S+)", self.text).group(1)
        pairs = value.split(",")
        self.assertEqual(len(pairs), 3, pairs)
        destinations = sorted(pair.rsplit(":", 1)[1] for pair in pairs)  # the default value itself contains a colon
        self.assertEqual(destinations, ["/go/pkg/mod", "/root/.cache/go-build", "/root/.npm"])
        for pair in pairs:
            self.assertTrue(pair.startswith("${WOODPECKER_CI_CACHE_ROOT:-/var/cache/woodpecker-ci}/"), pair)

    def test_targets_the_agent_service_of_the_base_template(self):
        base = (REPO / "templates" / "woodpecker-cross-host-agent.compose.yml").read_text()
        service = re.search(r"^  (woodpecker-[\w-]+):", self.text, re.M).group(1)
        self.assertIn(f"  {service}:", base)

    def test_base_template_is_left_untouched_so_other_hosts_do_not_change(self):
        base = (REPO / "templates" / "woodpecker-cross-host-agent.compose.yml").read_text()
        self.assertNotIn("WOODPECKER_BACKEND_DOCKER_VOLUMES", base)

    def test_no_secret_looking_values(self):
        self.assertNotRegex(self.text, r"(?i)(token|secret|password)\s*[:=]\s*\S{8,}")


class PruneUnitTests(unittest.TestCase):
    """The systemd units that run prune.sh daily must keep matching the script they call."""

    SERVICE = REPO / "templates" / "woodpecker-ci-cache-prune.service"
    TIMER = REPO / "templates" / "woodpecker-ci-cache-prune.timer"

    def test_service_runs_prune_sh_on_the_cache_root_without_extra_privileges(self):
        text = self.SERVICE.read_text()
        exec_start = re.search(r"^ExecStart=(.+)$", text, re.M)
        self.assertIsNotNone(exec_start)
        self.assertRegex(exec_start.group(1), r"/prune\.sh --root /var/cache/woodpecker-ci --prom /\S+/ci-cache-prune\.prom$")
        self.assertIn("Type=oneshot", text)
        self.assertIn("Nice=19", text)
        self.assertIn("IOSchedulingClass=idle", text)

    def test_timer_is_daily_and_catches_up_after_downtime(self):
        text = self.TIMER.read_text()
        self.assertRegex(text, r"(?m)^OnCalendar=\*-\*-\* \d\d:\d\d:\d\d$", "daily at a fixed time")
        self.assertIn("Persistent=true", text)
        self.assertIn("RandomizedDelaySec=", text)
        self.assertIn("WantedBy=timers.target", text)

    RULES = REPO / "templates" / "prometheus-ci-cache-prune.rules.yml"

    def test_rules_only_use_metrics_that_prune_sh_writes(self):
        written = set(re.findall(r"# TYPE (ci_cache_prune_\w+) gauge", (SCRIPTS / "prune.sh").read_text()))
        used = set(re.findall(r"\bci_cache_prune_\w+", "\n".join(
            line for line in self.RULES.read_text().splitlines() if line.strip().startswith("expr:"))))
        self.assertTrue(used, "the rules must read at least one prune metric")
        self.assertLessEqual(used, written, "a rule reads a metric prune.sh never writes: it would never fire")

    def test_rules_cover_over_cap_and_a_stale_run(self):
        text = self.RULES.read_text()
        self.assertRegex(text, r"(?m)^\s+- alert: CiCacheOverCap$")
        self.assertRegex(text, r"(?m)^\s+- alert: CiCachePruneStale$")
        self.assertRegex(text, r"ci_cache_prune_over_cap\) == 1")
        stale = int(re.search(r"ci_cache_prune_last_run_timestamp_seconds\)\) > (\d+)", text).group(1))
        self.assertGreater(stale, DAY, "a daily timer must be allowed more than one day")
        self.assertLessEqual(stale, 3 * DAY, "a missed run should be noticed within about two days")

    def test_unit_writes_the_textfile_the_rules_expect(self):
        exec_start = re.search(r"^ExecStart=(.+)$", self.SERVICE.read_text(), re.M).group(1)
        self.assertRegex(exec_start, r"--prom /\S+\.prom$", "node_exporter only reads *.prom files")

    def test_units_carry_no_secret_or_address(self):
        for path in (self.SERVICE, self.TIMER, self.RULES):
            text = path.read_text()
            self.assertNotRegex(text, r"\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b", path.name)
            self.assertNotRegex(text, r"(?i)token|secret|password", path.name)


if __name__ == "__main__":
    unittest.main()
