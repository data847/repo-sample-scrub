"""Subversion sampler: oldest N% of the revisions touching one URL, against a real file:// repository."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from sample_scrub import svn_sampler

try:
    svn_sampler.tool("svn"), svn_sampler.tool("svnrdump"), svn_sampler.tool("svndumpfilter")
    HAVE_SVN = True
except svn_sampler.SampleError:
    HAVE_SVN = False


def svn(*args: str, cwd=None) -> str:
    return subprocess.run([svn_sampler.tool("svn"), *args, "--non-interactive"], cwd=cwd, check=True,
                          capture_output=True, text=True).stdout


@unittest.skipUnless(HAVE_SVN, "svn / svnrdump / svndumpfilter not installed")
class SvnSamplerTest(unittest.TestCase):
    def build(self, root: Path, n: int = 23) -> str:
        """proj/trunk gets ``n`` commits; other/ and proj/branches/b (a copy of trunk@5) are noise."""
        repo = root / "srcrepo"
        subprocess.run([svn_sampler.tool("svnadmin"), "create", str(repo)], check=True)
        url = repo.resolve().as_uri()
        svn("mkdir", "--parents", "-m", "layout", f"{url}/proj/trunk", f"{url}/other")
        wc = root / "wc"
        svn("checkout", "-q", url, str(wc))
        for i in range(n):
            (wc / "proj" / "trunk" / "f.txt").write_text(f"v{i}\n")
            if i == 0:
                svn("add", "proj/trunk/f.txt", cwd=wc)
            if i % 7 == 3:
                (wc / "other" / f"o{i}.txt").write_text("noise\n")
                svn("add", f"other/o{i}.txt", cwd=wc)
            svn("commit", "-q", "-m", f"c{i}", "--username", "ana", cwd=wc)
            if i == 4:
                svn("copy", "-m", "branch", f"{url}/proj/trunk", f"{url}/proj/branches-b")
                svn("update", "-q", cwd=wc)
        (wc / "proj" / "trunk" / "dirty.txt").write_text("uncommitted\n")  # must never reach the sample
        return url

    def test_oldest_five_percent_of_a_subfolder(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            url = self.build(root)
            out = root / "out" / "sample"
            m = svn_sampler.sample(svn_sampler.Conn(), f"{url}/proj/trunk", out, pct=25, min_commits=20,
                                   log=lambda *_: None)
            self.assertEqual((m["total_commits"], m["cutoff_commit_index"]), (24, 6))  # the layout commit + 23 edits; ceil(24 * 25%)
            self.assertEqual(m["reachable_commits_in_sample"], 6)
            self.assertTrue(m["verify_clean"])
            self.assertTrue(m["parity"]["ok"], m["parity"])
            sample = (out / "repo").resolve().as_uri()
            self.assertEqual(svn("cat", f"{sample}/proj/trunk/f.txt"), "v4\n")
            self.assertNotIn("other", svn("list", sample))  # other folders never come along
            self.assertNotIn("branches-b", svn("list", f"{sample}/proj"))
            self.assertNotIn("dirty.txt", svn("list", f"{sample}/proj/trunk"))
            log = svn("log", "-q", "-r", "1:HEAD", sample)
            self.assertEqual(log.count("| ana |"), 5)  # six revisions: layout + c0..c4
            self.assertNotEqual(svn("info", "--show-item", "repos-uuid", sample).strip(),
                                svn("info", "--show-item", "repos-uuid", url).strip())
            self.assertTrue((out.parent / "sample.manifest.json").is_file())

    def test_repository_root_needs_no_filter(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            url = self.build(root, n=22)
            m = svn_sampler.sample(svn_sampler.Conn(), url, root / "o" / "s", pct=50, min_commits=5, log=lambda *_: None)
            self.assertTrue(m["parity"]["ok"] and m["verify_clean"])
            self.assertEqual(m["setup_revision"], 0)

    def test_refuses_short_history_and_credentials_in_url(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            url = self.build(Path(d), n=10)
            with self.assertRaises(svn_sampler.SampleError):
                svn_sampler.sample(svn_sampler.Conn(), f"{url}/proj/trunk", Path(d) / "o", log=lambda *_: None)
            self.assertFalse((Path(d) / "o").exists())  # nothing left behind on refusal
        with self.assertRaises(svn_sampler.SampleError):
            svn_sampler.normalize_url("https://bob:pw@example.com/svn/x")

    def test_children_listing(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            url = self.build(Path(d), n=2)
            self.assertEqual(svn_sampler.list_children(svn_sampler.Conn(), url), ["other", "proj"])


if __name__ == "__main__":
    unittest.main()
