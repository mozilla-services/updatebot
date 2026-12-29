#!/usr/bin/env python3

# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.

import os
import sys
import json
import copy
import shutil
import tempfile
import subprocess
import unittest
from unittest import mock

sys.path.append(".")
sys.path.append("..")
from components.scmprovider import SCMProvider, Commit
from components.logging import SimpleLogger, LogLevel, log
from components.commandprovider import CommandProvider
from components.utilities import Struct
import components.utilities

from tests.mock_repository import default_test_repo, test_repo_path_wrapper, COMMITS_MAIN, COMMITS_BRANCH2, COMMITS_BRANCH1

try:
    from localconfig import localconfig
except ImportError:
    log("Unit tests require a local database configuration to be defined.")
    sys.exit(1)

# 0 index is newest, make a reverse copy
COMMITS_MAIN_R = copy.deepcopy(COMMITS_MAIN)
COMMITS_MAIN_R.reverse()


class TestCommandRunner(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        loggingProvider = SimpleLogger(localconfig['Logging'])

        real_command_runner = CommandProvider({})
        real_command_runner.update_config({
            'LoggingProvider': loggingProvider
        })

        cls.scmProvider = SCMProvider({})
        cls.scmProvider.update_config({
            'CommandProvider': real_command_runner,
            'LoggingProvider': loggingProvider
        })

        cls.repo_url = test_repo_path_wrapper(default_test_repo())

        cls.scmProvider.initialize()
        cls.scmProvider._ensure_checkout(cls.repo_url)
        # _ensure_checkout leaves us in the checkout; go back so the rest of the
        # process isn't left in a directory that tearDownClass deletes.
        os.chdir(cls.scmProvider.previous_dir_stack.pop())

    @classmethod
    def tearDownClass(cls):
        cls.scmProvider.reset()

    def testCommitsBetween(self):
        # _commits_between runs git in the current directory, so work inside the checkout.
        self.scmProvider._ensure_checkout(self.repo_url)
        try:
            # Test a full commits between test
            commits = self.scmProvider._commits_between(COMMITS_MAIN[-1], COMMITS_MAIN[0])
            for i in range(len(commits)):
                self.assertEqual(commits[i].revision, COMMITS_MAIN_R[i + 1])

            # Test rev1 == rev2
            commits = self.scmProvider._commits_between(COMMITS_MAIN[0], COMMITS_MAIN[0])
            self.assertEqual(len(commits), 0)

            # Test rev1 = rev2^
            commits = self.scmProvider._commits_between(COMMITS_MAIN[1], COMMITS_MAIN[0])
            self.assertEqual(commits[0].revision, COMMITS_MAIN[0])
        finally:
            os.chdir(self.scmProvider.previous_dir_stack.pop())

    def _get_library(self):
        library = Struct(**{
            'repo_url': self.repo_url,
            'name': 'Test-Library',
            'revision': None,
            'should_show_commit_details': False
        })
        task = Struct(**{
            'branch': None
        })
        return library, task

    def testCheckForUpdates(self):
        library, task = self._get_library()

        new_version = COMMITS_MAIN[0]
        library.revision = COMMITS_MAIN[1]
        all_new_upstream_commits, unseen_new_upstream_commits = self.scmProvider.check_for_update(library, task, new_version, None)
        self.assertEqual(len(all_new_upstream_commits), 1)
        self.assertEqual(all_new_upstream_commits[0].revision, COMMITS_MAIN[0])
        self.assertEqual(len(unseen_new_upstream_commits), 1)
        self.assertEqual(unseen_new_upstream_commits[0].revision, COMMITS_MAIN[0])

        new_version = COMMITS_MAIN[0]
        library.revision = COMMITS_MAIN[-1]
        ignoreme = Struct(**{'version': COMMITS_MAIN[3]})
        all_new_upstream_commits, unseen_new_upstream_commits = self.scmProvider.check_for_update(library, task, new_version, ignoreme.version)
        self.assertEqual(len(all_new_upstream_commits), len(COMMITS_MAIN) - 1)
        for i in range(len(COMMITS_MAIN) - 1):
            self.assertEqual(all_new_upstream_commits[i].revision, COMMITS_MAIN_R[i + 1])
        self.assertEqual(len(unseen_new_upstream_commits), 3)
        for i in range(len(unseen_new_upstream_commits) - 1):
            self.assertEqual(unseen_new_upstream_commits[i].revision, COMMITS_MAIN_R[i + len(COMMITS_MAIN_R) - 3])

    def testCheckForUpdatesOnTag(self):
        library, task = self._get_library()

        new_version = 'v0.0.2'
        library.revision = 'v0.0.1'
        all_new_upstream_commits, unseen_new_upstream_commits = self.scmProvider.check_for_update(library, task, new_version, None)
        self.assertEqual(len(all_new_upstream_commits), 2)
        self.assertEqual(len(unseen_new_upstream_commits), 2)

    def testCheckForUpdatesOnTagSkipOne(self):
        library, task = self._get_library()

        new_version = 'v0.0.2'
        library.revision = 'v0.0.1'
        ignoreme = Struct(**{'version': COMMITS_MAIN[-4]})
        all_new_upstream_commits, unseen_new_upstream_commits = self.scmProvider.check_for_update(library, task, new_version, ignoreme.version)
        self.assertEqual(len(all_new_upstream_commits), 2)
        self.assertEqual(len(unseen_new_upstream_commits), 1)

    def testCheckForUpdatesSwitchBranch(self):
        library, task = self._get_library()

        new_version = COMMITS_BRANCH2[0]
        library.revision = COMMITS_BRANCH1[0]
        all_new_upstream_commits, unseen_new_upstream_commits = self.scmProvider.check_for_update(library, task, new_version, None)
        self.assertEqual(len(all_new_upstream_commits), 1)
        self.assertEqual(all_new_upstream_commits[0].revision, COMMITS_BRANCH2[0])
        self.assertEqual(len(unseen_new_upstream_commits), 1)
        self.assertEqual(unseen_new_upstream_commits[0].revision, COMMITS_BRANCH2[0])


class TestMergeCommits(unittest.TestCase):
    r"""
    History where upstream revisions are merge commits, as with PDF.js:

      A (in-tree) -- M1 ---------- c3 -- M2 (new version)
       |\-- s1a -- s1b --/              /
        \-- s2 (dated before M1) ------/

    M1 is the most recent job. All new commits are s1a, s1b, s2, c3; the unseen
    ones are s2 and c3. s2 is older than M1, so git lists it last.

    Separately, Z is a merge of A with its own parent R that adds no commits,
    followed by c4.

    Then P, on a branch that forked at R (before A), is merged after M2 (M3),
    followed by c5. A commit-alert job can be for a commit like P.

    And X is a merge of M1 with s1b (already in M1), so it adds no commits.
    """

    @classmethod
    def _git(cls, *args, date=None):
        env = dict(os.environ, GIT_AUTHOR_NAME="Test", GIT_AUTHOR_EMAIL="test@example.com",
                   GIT_COMMITTER_NAME="Test", GIT_COMMITTER_EMAIL="test@example.com")
        if date:
            env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = "%s +0000" % (1700000000 + date)
        return subprocess.run(["git", "-C", cls.upstream] + list(args), check=True, capture_output=True, env=env).stdout.decode().strip()

    @classmethod
    def _commit(cls, name, date):
        with open(os.path.join(cls.upstream, name), "w") as f:
            f.write(name)
        cls._git("add", name)
        cls._git("commit", "-q", "-m", name, date=date)
        return cls._git("rev-parse", "HEAD")

    @classmethod
    def setUpClass(cls):
        cls.upstream = tempfile.mkdtemp()
        cls._git("init", "-q", "-b", "main")
        c = cls.commits = {}
        c['R'] = cls._commit("R", 900)
        c['A'] = cls._commit("A", 1000)
        cls._git("checkout", "-q", "-b", "side1")
        c['s1a'] = cls._commit("s1a", 2000)
        c['s1b'] = cls._commit("s1b", 2100)
        cls._git("checkout", "-q", "-b", "side2", c['A'])
        c['s2'] = cls._commit("s2", 1500)
        cls._git("checkout", "-q", "main")
        cls._git("merge", "-q", "--no-ff", "-m", "M1", "side1", date=2200)
        c['M1'] = cls._git("rev-parse", "HEAD")
        c['c3'] = cls._commit("c3", 3000)
        cls._git("merge", "-q", "--no-ff", "-m", "M2", "side2", date=3100)
        c['M2'] = cls._git("rev-parse", "HEAD")
        tree = cls._git("rev-parse", c['A'] + "^{tree}")
        c['Z'] = cls._git("commit-tree", "-p", c['A'], "-p", c['R'], "-m", "Z", tree, date=1100)
        cls._git("branch", "emptymerge", c['Z'])
        cls._git("checkout", "-q", "emptymerge")
        c['c4'] = cls._commit("c4", 1200)
        cls._git("checkout", "-q", "-b", "side3", c['R'])
        c['P'] = cls._commit("P", 1050)
        cls._git("checkout", "-q", "main")
        cls._git("merge", "-q", "--no-ff", "-m", "M3", "side3", date=3200)
        c['M3'] = cls._git("rev-parse", "HEAD")
        c['c5'] = cls._commit("c5", 3300)
        c['X'] = cls._git("commit-tree", "-p", c['M1'], "-p", c['s1b'], "-m", "X", c['M1'] + "^{tree}", date=2300)

        loggingProvider = SimpleLogger(localconfig['Logging'])
        command_runner = CommandProvider({})
        command_runner.update_config({'LoggingProvider': loggingProvider})
        cls.scmProvider = SCMProvider({})
        cls.scmProvider.update_config({'CommandProvider': command_runner, 'LoggingProvider': loggingProvider})
        cls.scmProvider.initialize()

    @classmethod
    def tearDownClass(cls):
        cls.scmProvider.reset()
        shutil.rmtree(cls.upstream, ignore_errors=True)

    def setUp(self):
        SCMProvider.check_for_update.cache_clear()

    def _check(self, in_tree, new_version, most_recent_job_version, show_details=False):
        library = Struct(**{'repo_url': self.upstream, 'name': 'Merge-Library', 'revision': self.commits[in_tree],
                            'should_show_commit_details': show_details})
        task = Struct(**{'branch': None})
        all_commits, unseen = self.scmProvider.check_for_update(library, task, self.commits[new_version], most_recent_job_version)
        return all_commits, unseen

    def _names(self, commits):
        by_hash = {v: k for k, v in self.commits.items()}
        return sorted(by_hash[c.revision] for c in commits)

    def testPreviousJobIsAMergeCommit(self):
        all_commits, unseen = self._check('A', 'M2', self.commits['M1'])
        self.assertEqual(self._names(all_commits), ['c3', 's1a', 's1b', 's2'])
        self.assertEqual(self._names(unseen), ['c3', 's2'])

    def testPreviousJobOlderThanInTree(self):
        # The library has since been updated past the most recent job.
        all_commits, unseen = self._check('M1', 'M2', self.commits['s1a'])
        self.assertEqual(self._names(all_commits), ['c3', 's2'])
        self.assertEqual(self._names(unseen), ['c3', 's2'])

    def testPreviousJobNotUpstream(self):
        all_commits, unseen = self._check('A', 'M2', "0" * 40)
        self.assertEqual(self._names(unseen), self._names(all_commits))

    def testPreviousJobIsTheNewVersion(self):
        all_commits, unseen = self._check('A', 'M2', self.commits['M2'])
        self.assertEqual(len(all_commits), 4)
        self.assertEqual(unseen, [])

    def testPreviousJobIsAMergeWithoutCommits(self):
        all_commits, unseen = self._check('A', 'c4', self.commits['Z'])
        self.assertEqual(self._names(all_commits), ['c4'])
        self.assertEqual(self._names(unseen), ['c4'])

    def testPreviousJobOnBranchForkedBeforeInTree(self):
        # P isn't a descendant of A, but it is one of the new commits and has
        # already been seen, so it mustn't be reported again.
        all_commits, unseen = self._check('A', 'c5', self.commits['P'])
        self.assertEqual(self._names(all_commits), ['P', 'c3', 'c5', 's1a', 's1b', 's2'])
        self.assertEqual(self._names(unseen), ['c3', 'c5', 's1a', 's1b', 's2'])

    def testNewVersionOnlyAddsMerges(self):
        # No new commits, but the update still has commits to describe.
        all_commits, unseen = self._check('A', 'X', self.commits['M1'], show_details=True)
        self.assertEqual(self._names(all_commits), ['s1a', 's1b'])
        self.assertEqual(unseen, [])
        self.assertTrue(all(c.populated for c in all_commits))
        description = self.scmProvider.build_bug_description(all_commits, 65534, new_commits=unseen)[0]
        self.assertIn(self.commits['s1a'], description)

    def testNewCommitsListedFirst(self):
        all_commits, unseen = self._check('A', 'M2', self.commits['M1'], show_details=True)

        def order(text):
            return sorted(['c3', 's1a', 's1b', 's2'], key=lambda n: text.index(self.commits[n]))
        # git's (date) order puts the new commit s2 below the commits from the previous update...
        self.assertEqual(order(self.scmProvider.build_bug_description(all_commits, 65534)[0]), ['c3', 's1b', 's1a', 's2'])
        # ...so the new commits are moved to the top.
        self.assertEqual(order(self.scmProvider.build_bug_description(all_commits, 65534, new_commits=unseen)[0]), ['c3', 's2', 's1b', 's1a'])
        self.assertEqual(order(self.scmProvider.build_bug_description(all_commits, 65534, options={'verbose-diff': True}, new_commits=unseen)[0]), ['c3', 's2', 's1b', 's1a'])


class TestClone(unittest.TestCase):
    def testCloneRetriesAfterAPartialClone(self):
        scm = SCMProvider({})
        scm.update_config({'CommandProvider': Struct(run=None), 'LoggingProvider': SimpleLogger({'local': True})})
        scm.initialize()
        attempts = []

        def run(args, **kwargs):
            attempts.append(sorted(os.listdir(".")))
            if len(attempts) == 1:
                # Fail part way through, leaving a partial checkout behind
                os.makedirs(".git/objects")
                raise subprocess.CalledProcessError(128, args, stderr="error: RPC failed; HTTP 502\nfatal: the remote end hung up unexpectedly")
            open("README", "w").close()
        scm.run = run

        original_sleep = components.utilities.time.sleep
        components.utilities.time.sleep = lambda s: None
        try:
            scm._ensure_checkout("https://example.invalid/repo")
        finally:
            components.utilities.time.sleep = original_sleep
            os.chdir(scm.previous_dir_stack.pop())
            scm.reset()

        self.assertEqual(attempts, [[], []], "The retry should start from an empty directory")


class TestPartialClone(unittest.TestCase):
    def testWorksWithoutFileContents(self):
        # Local clones ignore --filter, so serve the test repo over file:// with filtering on
        runner = CommandProvider({})
        runner.update_config({'LoggingProvider': SimpleLogger({'local': True})})
        scm = SCMProvider({})
        scm.update_config({'CommandProvider': runner, 'LoggingProvider': SimpleLogger({'local': True})})
        with tempfile.TemporaryDirectory() as d:
            upstream = os.path.join(d, "upstream")
            subprocess.run(["git", "clone", "-q", "--bare", test_repo_path_wrapper(default_test_repo()), upstream], check=True)
            subprocess.run(["git", "-C", upstream, "config", "uploadpack.allowFilter", "true"], check=True)
            subprocess.run(["git", "-C", upstream, "config", "uploadpack.allowAnySHA1InWant", "true"], check=True)

            scm.initialize()
            try:
                library = Struct(repo_url="file://" + upstream, name='Partial-Library', revision=COMMITS_MAIN[2], should_show_commit_details=True)
                all_commits, unseen_commits = scm.check_for_update(library, Struct(branch=None), COMMITS_MAIN[0], None)

                filter_config = subprocess.run(["git", "-C", scm.tmpdirname, "config", "remote.origin.partialclonefilter"],
                                               capture_output=True).stdout.decode().strip()
                self.assertEqual(filter_config, "blob:none", "The clone should have been partial")
                self.assertEqual([c.revision for c in all_commits], [COMMITS_MAIN[1], COMMITS_MAIN[0]])
                for c in all_commits:
                    self.assertTrue(c.author.strip())
                    self.assertTrue(c.files_modified + c.files_added + c.files_deleted + c.files_other)
                    self.assertFalse(c.signed)
            finally:
                scm.reset()


class TestPreExistingRepos(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.upstream = os.path.join(self.dir.name, "upstream")
        subprocess.run(["git", "clone", "-q", "--bare", test_repo_path_wrapper(default_test_repo()), self.upstream], check=True)
        subprocess.run(["git", "-C", self.upstream, "config", "uploadpack.allowFilter", "true"], check=True)
        subprocess.run(["git", "-C", self.upstream, "config", "uploadpack.allowAnySHA1InWant", "true"], check=True)
        self.seed = os.path.join(self.dir.name, "seed")
        subprocess.run(["git", "clone", "-q", self.upstream, self.seed], check=True)
        self.mapping = os.path.join(self.dir.name, "pre-existing-repos.json")
        with open(self.mapping, "w") as f:
            json.dump({"Seeded-Library": self.seed}, f)
        self.warnings = []
        self.errors = []
        self.exceptions = []

    def tearDown(self):
        self.dir.cleanup()

    def _check_for_update(self, library_name, pre_existing_repos):
        runner = CommandProvider({})
        runner.update_config({'LoggingProvider': SimpleLogger({'local': True})})
        scm = SCMProvider({'pre-existing-repos': pre_existing_repos})
        logger = SimpleLogger({'local': True})
        logger.log = lambda msg, level=None, **kwargs: self.warnings.append(msg) if level == LogLevel.Warning else self.errors.append(msg) if level == LogLevel.Error else None
        logger.log_exception = self.exceptions.append
        scm.update_config({'CommandProvider': runner, 'LoggingProvider': logger})
        scm.initialize()
        try:
            library = Struct(repo_url="file://" + self.upstream, name=library_name, revision=COMMITS_MAIN[2], should_show_commit_details=True)
            all_commits, _ = scm.check_for_update(library, Struct(branch=None), COMMITS_MAIN[0], None)
            self.assertEqual([c.revision for c in all_commits], [COMMITS_MAIN[1], COMMITS_MAIN[0]])
            for c in all_commits:
                self.assertTrue(c.author.strip())
                self.assertTrue(c.files_modified + c.files_added + c.files_deleted + c.files_other)
            alternates = os.path.join(scm.tmpdirname, ".git", "objects", "info", "alternates")
            return open(alternates).read().strip() if os.path.exists(alternates) else None
        finally:
            scm.reset()

    def testBorrowsFromTheListedCopy(self):
        self.assertEqual(self._check_for_update("Seeded-Library", self.mapping), os.path.join(self.seed, ".git", "objects"))
        self.assertEqual(self.warnings, [])

    def testUnlistedLibraryClonesNormally(self):
        self.assertIsNone(self._check_for_update("Other-Library", self.mapping))
        self.assertEqual(self.warnings, [])

    def testMissingCopyClonesNormally(self):
        shutil.rmtree(self.seed)
        self.assertIsNone(self._check_for_update("Seeded-Library", self.mapping))

    def testRelativeFileIsIgnored(self):
        previous_dir = os.getcwd()
        os.chdir(self.dir.name)
        try:
            self.assertIsNone(self._check_for_update("Seeded-Library", "pre-existing-repos.json"))
        finally:
            os.chdir(previous_dir)
        self.assertEqual(len(self.errors), 1)
        self.assertIn("is not an absolute path", self.errors[0])
        self.assertEqual([type(e).__name__ for e in self.exceptions], ["RelativePreExistingRepoPath"])

    def testRelativeRepoIsIgnored(self):
        with open(self.mapping, "w") as f:
            json.dump({"Seeded-Library": "seed", "Other-Library": self.seed}, f)
        self.assertIsNone(self._check_for_update("Seeded-Library", self.mapping))
        self.assertEqual(len(self.errors), 1)
        self.assertIn("seed for Seeded-Library", self.errors[0])
        self.assertEqual([type(e).__name__ for e in self.exceptions], ["RelativePreExistingRepoPath"])
        # The absolute entry is still used
        self.assertEqual(self._check_for_update("Other-Library", self.mapping), os.path.join(self.seed, ".git", "objects"))

    def testMalformedMappingClonesNormally(self):
        # A different library each time, because check_for_update is memoized
        for i, contents in enumerate(([], {"Malformed-1": None}, {"Malformed-2": ["/a"]})):
            self.warnings = []
            with open(self.mapping, "w") as f:
                json.dump(contents, f)
            self.assertIsNone(self._check_for_update("Malformed-%d" % i, self.mapping))
            self.assertEqual(len(self.warnings), 1, contents)

    def testWithoutTheSetting(self):
        self.assertIsNone(self._check_for_update("Seeded-Library", None))
        self.assertEqual(self.warnings, [])

    def testUnreadableMappingClonesNormally(self):
        self.assertIsNone(self._check_for_update("Seeded-Library", os.path.join(self.dir.name, "missing.json")))
        self.assertEqual(len(self.warnings), 1)
        self.assertIn("Could not read the pre-existing repositories", self.warnings[0])


class TestNonUTF8Commit(unittest.TestCase):
    def testISO88591Commit(self):
        # git cat-file prints a commit as stored, so one in another encoding isn't UTF-8
        runner = CommandProvider({})
        runner.update_config({'LoggingProvider': SimpleLogger({'local': True})})
        previous_dir = os.getcwd()
        with tempfile.TemporaryDirectory() as repo:
            os.chdir(repo)
            try:
                git = ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", "-c", "commit.gpgsign=false"]
                subprocess.run(["git", "init", "-q"], check=True)
                subprocess.run(git + ["commit", "-q", "--allow-empty", "-m", "First"], check=True)
                with open("message", "wb") as f:
                    f.write("Ajout d'une fonctionnalit\u00e9 \u00e0 la biblioth\u00e8que".encode("iso-8859-1"))
                subprocess.run(git + ["-c", "i18n.commitEncoding=ISO-8859-1", "commit", "-q", "--allow-empty", "-F", "message"], check=True)
                head = subprocess.run(["git", "rev-parse", "HEAD"], check=True, capture_output=True).stdout.decode().strip()
                stored = subprocess.run(["git", "cat-file", "commit", head], check=True, capture_output=True).stdout
                with self.assertRaises(UnicodeDecodeError, msg="The commit should be stored in ISO-8859-1"):
                    stored.decode()

                commit = Commit(head + "|2020-01-01 00:00:00 +0000|2020-01-02 00:00:00 +0000")
                commit.populate_details("https://github.com/org/repo", runner.run)
                self.assertFalse(commit.signed)
            finally:
                os.chdir(previous_dir)


class TestPopulateCommits(unittest.TestCase):
    """The details of a range of commits, fetched with two git commands for the whole
    range, are those populate_details fetches with several for each commit."""

    def setUp(self):
        self.runner = CommandProvider({})
        self.runner.update_config({'LoggingProvider': SimpleLogger({'local': True})})
        self.scm = SCMProvider({})
        self.scm.update_config({'LoggingProvider': SimpleLogger({'local': True}), 'CommandProvider': self.runner})
        self.previous_dir = os.getcwd()
        self.repo = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.repo)
        os.chdir(self.repo)
        self.addCleanup(os.chdir, self.previous_dir)
        self.git = ["git", "-c", "user.name=Test Person", "-c", "user.email=test@example.com", "-c", "commit.gpgsign=false"]

        subprocess.run(["git", "init", "-q"], check=True)
        self._write({"keep.c": "int keep;\n", "old.c": "int old;\n", "gone.c": "int gone;\n"})
        self.base = self._commit("Base")
        self._write({"keep.c": "int keep = 1;\n", "new.c": "int added;\n"})
        os.remove("gone.c")
        os.rename("old.c", "renamed.c")
        self._commit("Change some files\n\nA longer description,\nin two paragraphs.\n\nThe second one.")
        self._signed_commit("A signed commit")
        with open("message", "wb") as f:
            f.write("Ajout d'une fonctionnalit\u00e9".encode("iso-8859-1"))
        subprocess.run(self.git + ["-c", "i18n.commitEncoding=ISO-8859-1", "commit", "-q", "--allow-empty", "-F", "message"], check=True)
        self.head = self._rev("HEAD")

    def _write(self, files):
        for name, contents in files.items():
            with open(name, "w") as f:
                f.write(contents)

    def _rev(self, rev):
        return subprocess.run(["git", "rev-parse", rev], check=True, capture_output=True, text=True).stdout.strip()

    def _commit(self, message):
        subprocess.run(["git", "add", "-A", "."], check=True)
        subprocess.run(self.git + ["commit", "-q", "--allow-empty", "-m", message], check=True)
        return self._rev("HEAD")

    def _signed_commit(self, message):
        # A commit with a gpgsig header, which can't be made without a key otherwise
        tree, parent = self._rev("HEAD^{tree}"), self._rev("HEAD")
        raw = ("tree %s\nparent %s\nauthor Signer <signer@example.com> 1700000000 +0000\n"
               "committer Signer <signer@example.com> 1700000000 +0000\n"
               "gpgsig -----BEGIN PGP SIGNATURE-----\n \n wsBc\n -----END PGP SIGNATURE-----\n\n%s\n") % (tree, parent, message)
        sha = subprocess.run(["git", "hash-object", "-t", "commit", "-w", "--stdin"], input=raw, check=True,
                             capture_output=True, text=True).stdout.strip()
        subprocess.run(["git", "reset", "-q", "--hard", sha], check=True)

    def _commits(self):
        return self.scm._commits_between(self.base, self.head)

    def _fields(self, c):
        return (c.parent_revision, c.author, c.signed, c.revision_link, c.summary, c.description,
                c.files_added, c.files_deleted, c.files_modified, c.files_other)

    def testSameDetailsAsOneCommitAtATime(self):
        one_at_a_time = self._commits()
        for c in one_at_a_time:
            c.populate_details("https://github.com/org/repo", self.runner.run)
        together = self._commits()
        self.scm._populate_commits(together, "https://github.com/org/repo", self.base, self.head, detailed=True)

        self.assertEqual(len(together), 3)
        for a, b in zip(one_at_a_time, together):
            self.assertTrue(b.populated and b.detailed)
            self.assertEqual(self._fields(a), self._fields(b), b.revision)
        self.assertEqual([c.signed for c in together], [False, True, False])
        self.assertEqual(together[0].files_added, ["new.c"])
        self.assertEqual(together[0].files_deleted, ["gone.c"])
        self.assertEqual(together[0].files_modified, ["keep.c"])
        self.assertEqual(together[0].description, "A longer description,\nin two paragraphs.\n\nThe second one.\n\n")

    def testWithoutDetailsOnlyAuthorsAndSignatures(self):
        commits = self._commits()
        self.scm._populate_commits(commits, "https://github.com/org/repo", self.base, self.head, detailed=False)

        self.assertTrue(all(c.populated and not c.detailed for c in commits))
        self.assertEqual([c.author for c in commits], ["Test Person <test@example.com>\n", "Signer <signer@example.com>\n",
                                                       "Test Person <test@example.com>\n"])
        self.assertIn("1  Signer <signer@example.com> (signed but unverified)", SCMProvider.build_author_summary(commits))
        # Only one-line entries, so a description too long for those is elided
        one_line = self.scm.build_bug_description(commits, 100000)[0]
        self.assertIn("by Signer <signer@example.com>", one_line)
        self.assertNotIn("Files Added", one_line)
        self.assertIn("3 commits elided", self.scm.build_bug_description(commits, 50)[0])

    def testCheckForUpdateSkipsTheDetailsOfTooManyCommits(self):
        library = Struct(repo_url="file://" + self.repo, name="Many-Commits", revision=self.base, should_show_commit_details=True)
        self.scm.initialize()
        self.addCleanup(self.scm.reset)
        with mock.patch("components.scmprovider.MAX_COMMITS_TO_DESCRIBE", 2):
            all_commits, _ = self.scm.check_for_update(library, Struct(branch=None), self.head, None)
        self.assertEqual(len(all_commits), 3)
        self.assertTrue(all(c.populated and not c.detailed for c in all_commits))


if __name__ == '__main__':
    unittest.main(verbosity=0)
