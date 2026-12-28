# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.

import os
import copy
import json
import collections
import shutil
import tempfile
import functools

from components.utilities import Memoize, retry
from components.logging import LogLevel, logEntryExit
from components.providerbase import BaseProvider, INeedsCommandProvider, INeedsLoggingProvider


def repo_and_commit_to_url(repo, commit):
    if any(
        hostname in repo
        for hostname in [
            "https://chromium.googlesource.com",
            "https://aomedia.googlesource.com",
        ]
    ):
        return repo + "/+/" + commit

    # gitlab wants https://domain.com/org/project/-/commit/sha
    # github wants https://domain.com/org/project/commit/sha
    # _But_ github won't redirect from gitlab's format and gitlab will redirect from github's format
    # So we use github's.  Sorry gitlab.
    return repo.replace(".git", "") + "/commit/" + commit


def repo_and_compare_url(repo, old_commit, new_commit):
    if not repo or not any(h in repo for h in ["github.com", "gitlab.com"]):
        return None
    return repo.replace(".git", "") + "/compare/" + old_commit + "..." + new_commit


# Separator line placed between commit blocks in generated bug comments.
COMMENT_SEPARATOR = "----------------------------------------\n"

# Past this many commits, even one line for each is longer than a bug comment, so the
# bug lists only their authors, and their other details aren't fetched
MAX_COMMITS_TO_DESCRIBE = 1000


class Commit:
    def __init__(self, pretty_line):
        parts = pretty_line.split("|")
        self.revision = parts[0]
        self.author_date = parts[1]
        self.commit_date = parts[2]

        self.files_modified = []
        self.files_added = []
        self.files_deleted = []
        self.files_other = []

        # The parent (first-parent) revision, resolved to a concrete hash in
        # populate_details. Used to build a compare URL whose range includes
        # this commit.
        self.parent_revision = None
        self.signed = None
        self.populated = False
        # Whether the summary, description and changed files are known too
        self.detailed = False

    def populate_details(self, repo, run):
        if self.populated:
            return

        rev_range = [self.revision + "^", self.revision]
        self.parent_revision = run(["git", "rev-parse", self.revision + "^"]).stdout.strip()

        self._add_files(run(["git", "diff", "--name-status"] + rev_range).stdout)

        self.summary = run(["git", "log", "--pretty=%s", "-1", self.revision]).stdout
        self.author = run(["git", "log", "--pretty=%an <%ae>", "-1", self.revision]).stdout
        self.description = run(["git", "log", "--pretty=%b", "-1", self.revision]).stdout
        # A signed commit (with GPG or SSH) has a gpgsig header. We can't verify the
        # signature without the signer's key, only tell whether there is one.
        # cat-file prints the commit as stored, which may not be UTF-8 (unlike git log,
        # which converts it), but the header names we look for are ASCII.
        headers = run(["git", "cat-file", "commit", self.revision]).stdout.split("\n\n", 1)[0]
        self.signed = any(line.startswith(("gpgsig ", "gpgsig-sha256 ")) for line in headers.split("\n"))
        self.revision_link = repo_and_commit_to_url(repo, self.revision)
        self.detailed = True
        self.populated = True

    def populate_from(self, repo, parents, author, signed, summary=None, description=None, name_status=None):
        """Fill in the details given, as `git log` prints them. Without summary,
        description and name_status, only the author and signature are known: enough
        for the author summary and a one-line entry, and the commit isn't detailed."""
        self.parent_revision = parents.split()[0] if parents.split() else None
        # Each value ends with a newline, as `git log -1` printed it
        self.author = author + "\n"
        self.signed = signed
        self.revision_link = repo_and_commit_to_url(repo, self.revision)
        self.detailed = summary is not None
        if self.detailed:
            self.summary = summary + "\n"
            self.description = description + "\n"
            self._add_files(name_status)
        self.populated = True

    def _add_files(self, name_status):
        for f in name_status.split("\n"):
            f = f.strip()
            if not f:
                continue

            parts = f.split("\t")
            if parts[0] == 'M':
                self.files_modified.append(parts[1])
            elif parts[0] == 'A':
                self.files_added.append(parts[1])
            elif parts[0] == 'D':
                self.files_deleted.append(parts[1])
            else:
                self.files_other.append(parts[0] + " " + parts[1])

    def __eq__(self, other):
        if isinstance(other, Commit):
            return self.revision == other.revision
        return False

    def __str__(self):
        return "Commit: " + self.revision

    def __hash__(self):
        return int(self.revision, 16)


def _new_commits_first(list_of_commits, new_commits):
    # Move new_commits to the front, otherwise keeping the order. git lists
    # commits by date, so with merges a new commit can be older than (and
    # listed below) commits that were already in a previous update.
    if not new_commits:
        return list_of_commits
    new = set(c.revision for c in new_commits)
    return [c for c in list_of_commits if c.revision in new] + [c for c in list_of_commits if c.revision not in new]


def _contains_commit(list_of_commits, revision):
    for c in list_of_commits:
        if revision == c.revision:
            return True
    return False


class CommitTemplates:
    @staticmethod
    def STAGE_COMMIT_MESSAGE(library, index, revision):
        # The commit message for a vendoring stage, without the bug number, as mach
        # vendor writes it
        s = library.stages[index]
        if s.get('title'):
            return s['title']
        if index == 0:
            return "Update %s to %s" % (library.name, revision)
        if s['patches']:
            if s['name'] == 'patches':
                return "Apply mozilla patches for %s" % library.name
            return "Apply mozilla %s patches for %s" % (s['name'], library.name)
        return "Stage %s for %s" % (s['name'], library.name)

    @staticmethod
    def STAGE_TASK_FOR_BUG_COMMENT(stage):
        # What Updatebot couldn't do when a vendoring stage failed, for the
        # "Updatebot encountered an error while trying to ..." bug comments
        if stage['name'] == 'patches':
            return "apply the mozilla patches"
        return "run the '%s' vendoring stage" % stage['name']

    @staticmethod
    def PHAB_REVISION_PURPOSE(library, commit):
        # The purpose recorded for a commit's Phabricator revision. commit is
        # ('stage', index) for a vendoring stage, or ('ai', index) for the AI's fix
        # to that stage's patches.
        kind, index = commit
        if kind == 'ai':
            return 'patch conflict resolution commit'
        if index == 0:
            return 'vendoring commit'
        if library.stages[index]['patches']:
            return 'patches commit'
        return "'%s' stage commit" % library.stages[index]['name']


class RelativePreExistingRepoPath(Exception):
    pass


class SCMProvider(BaseProvider, INeedsCommandProvider, INeedsLoggingProvider):
    def __init__(self, config):
        # A JSON file mapping library names to local clones of their upstream
        # repositories (e.g. ones baked into the Docker image), which clones can
        # borrow objects from instead of downloading them.
        self.pre_existing_repos_file = config.get('pre-existing-repos')
        self._pre_existing_repos = None

    # We chdir into the clone directory before reading the file or using a path
    # from it, so relative paths would resolve against the wrong directory.
    def _report_relative_path(self, message):
        self.logger.log(message, level=LogLevel.Error)
        try:
            raise RelativePreExistingRepoPath(message)
        except RelativePreExistingRepoPath as e:
            self.logger.log_exception(e)

    def _load_pre_existing_repos(self):
        if not self.pre_existing_repos_file:
            return {}
        if not os.path.isabs(self.pre_existing_repos_file):
            self._report_relative_path("The pre-existing repositories file %s is not an absolute path, so we're ignoring it." % self.pre_existing_repos_file)
            return {}
        try:
            with open(self.pre_existing_repos_file) as f:
                mapping = json.load(f)
            if not isinstance(mapping, dict):
                raise ValueError("it isn't a JSON object")
        except Exception as e:
            self.logger.log("Could not read the pre-existing repositories from %s, so cloning without them: %s" % (self.pre_existing_repos_file, e), level=LogLevel.Warning)
            return {}
        repos = {}
        for name, path in mapping.items():
            if not isinstance(path, str):
                self.logger.log("The pre-existing repository for %s in %s is %r, not a path, so we're ignoring it." % (name, self.pre_existing_repos_file, path), level=LogLevel.Warning)
            elif os.path.isabs(path):
                repos[name] = path
            else:
                self._report_relative_path("The pre-existing repository %s for %s in %s is not an absolute path, so we're ignoring it." % (path, name, self.pre_existing_repos_file))
        return repos

    def _pre_existing_repo(self, library_name):
        if self._pre_existing_repos is None:
            self._pre_existing_repos = self._load_pre_existing_repos()
        return self._pre_existing_repos.get(library_name)

    def _initialize(self):
        self.tmpdirname = tempfile.mkdtemp()
        self.previous_dir_stack = list()  # We use this as a Stack with append/pop
        self._has_checkedout = False

    def _reset(self):
        shutil.rmtree(self.tmpdirname, ignore_errors=True)

    # Remote servers occasionally fail a clone (e.g. 'error: RPC failed; HTTP 502' then
    # 'fatal: the remote end hung up unexpectedly'), so retry it for a few minutes.
    @retry(times=4, sleep_s=30)
    def _clone(self, repo_url, pre_existing_repo=None):
        # A failed clone can leave a partial checkout behind, which would make the next
        # attempt fail because the directory isn't empty.
        for name in os.listdir(self.tmpdirname):
            path = os.path.join(self.tmpdirname, name)
            shutil.rmtree(path) if os.path.isdir(path) and not os.path.islink(path) else os.remove(path)
        # We only read commits and trees, so don't download file contents or check
        # anything out (for V8, 366 MB instead of 1.7 GB). A host that doesn't support
        # partial clones ignores the filter and sends everything.
        # --reference-if-able takes whatever objects it can from the local copy, and
        # falls back to a normal clone if the copy isn't there.
        reference = ["--reference-if-able", pre_existing_repo] if pre_existing_repo else []
        self.run(["git", "clone"] + reference + ["--filter=blob:none", "--no-checkout", repo_url, "."])

    def _ensure_checkout(self, repo_url, specific_revision=None, library_name=None):
        self.previous_dir_stack.append(os.getcwd())

        os.chdir(self.tmpdirname)

        if not self._has_checkedout:
            if not repo_url:
                raise Exception("Wound up in _ensure_checkout but missing a repo_url")

            self._clone(repo_url, self._pre_existing_repo(library_name))

            if specific_revision:
                self.run(["git", "checkout", specific_revision])

            self._has_checkedout = True

    @logEntryExit
    @Memoize
    def check_for_update(self, library, task, new_version, most_recent_job_version):
        # This function uses two tricky variable names:
        #  all_upstream_commits - This means the commits that have occured upstream, on the branch we care about,
        #                         between the library's current revision and the tip of the branch.
        #
        #  unseen_new_upstream_commits - This means the commits that have occured upstream, on the branch we
        #                                care about, that have never been seen in Updatebot before.
        #
        #  The second is always a subset of the first. *However* the only way to figure out the second is by asking
        #  Updatebot 'what jobs (for this library) have you run before'? and examining the result. This is what
        #  Step 5 is about below.
        #
        #  We do return both lists, because while we only need the unseen list for filing a new bug, we need the
        #  all-upstream list to mark any open bugs as (potentially) affecting a new FF version.

        # This try block is used to ensure we clean up and chdir at the end always. It has no except clause,
        # exceptions raised are sent up the stack.
        try:
            # Step 0: Get the repo and update to the correct branch.
            # If no branch is specified, the default branch we clone is assumed to be correct
            self._ensure_checkout(library.repo_url, task.branch, library.name)

            # Step 1: Find the common ancestor between the commit we are and new_version
            common_ancestor = self.run(["git", "merge-base", library.revision, new_version]).stdout.strip()
            self.logger.log("Our common ancestor is %s." % (common_ancestor), level=LogLevel.Debug)

            # Step 2: Get the list of commits between the common ancestor and new_version
            all_new_upstream_commits = self._commits_between(common_ancestor, new_version)
            if not all_new_upstream_commits:
                self.logger.log("Checking for updates to %s but no new upstream commits were found from our current in-tree revision %s." % (library.name, library.revision), level=LogLevel.Info)
                return [], []

            # We do have new upstream commits.
            # Step 4: Check if the most recent job was performed on a revision _after_ the library's current revision or _before_.
            # That is, whether it is one of the commits in common_ancestor..new_version. This is a question about
            # ancestry, not about membership in all_new_upstream_commits: that list excludes merge commits, and
            # for some libraries (e.g. PDF.js) every upstream revision is one.
            # 'After the library's current revision' means:
            #        in m-c we update the library to A
            #        then B was commited upstream
            #        we saw B and then ran a job for it
            #        Resulting in the most recent job being run after the library's current revision
            # 'Before the library's current revision' means:
            #        (the above happens)
            #        in m-c we update the library to B (or maybe even a new rev C with no job)
            #        Resulting in the most recent job (which was for B) occured _before_ the library's current revision
            # We can only do this if we have a most recent job, if we don't we're processing this library for the first time
            if most_recent_job_version:
                # Reachable from new_version but not from common_ancestor. (Not "common_ancestor is an ancestor
                # of it": a commit-alert job can be a commit on a branch that forked before common_ancestor.)
                most_recent_job_newer_than_library_rev = False
                if self._is_ancestor(most_recent_job_version, new_version):
                    most_recent_job_newer_than_library_rev = not self._is_ancestor(most_recent_job_version, common_ancestor)
                if most_recent_job_newer_than_library_rev:
                    self.logger.log("The most recent job we have run is for a revision still upstream and not in the mozilla repo.", level=LogLevel.Debug)
                else:
                    self.logger.log("The most recent job we have run is older than the current revision in the mozilla repo.", level=LogLevel.Debug)
            else:
                self.logger.log("We've never run a job for this library before.", level=LogLevel.Debug)
                most_recent_job_newer_than_library_rev = False

            unseen_new_upstream_commits = []
            if most_recent_job_newer_than_library_rev:
                # Step 5: Get the list of commits between the revision for the most recent job
                # and new_version. (We previously confirmed that most_recent_job_version is in the sequence
                # of commits from common_ancestor..new_version)
                # Restrict to all_new_upstream_commits: if the job is on a branch that forked before
                # common_ancestor, most_recent_job_version..new_version also includes commits already in-tree.
                all_revisions = set(c.revision for c in all_new_upstream_commits)
                unseen_new_upstream_commits = [c for c in self._commits_between(most_recent_job_version, new_version) if c.revision in all_revisions]
                if len(unseen_new_upstream_commits) == 0:
                    # e.g. new_version only adds merge commits. Carry on, so the details of
                    # all_new_upstream_commits are still populated (Step 7) for the bug description.
                    self.logger.log("There are no new commits since revision %s" % (most_recent_job_version), level=LogLevel.Info)

                # Step 6: Ensure that the unseen list of a subset of the 'all-new' list
                # Techinically this is optional; we could have started at Step 3. But this approach is
                # more conservative and will help us identify unexpected situations that may invalidate
                # our assumptions about how things should happen.
                # Indeed, originally we verified that the unseen list was an ordered subset of the all-new list
                # but this assertion triggered because it may not be.  We may have 1 -> 2 -> 3 with a most recent job
                # of 3.  And then we have a commit added that, when sorted by date, goes 1 -> 2 -> 4 -> 3 -> 5
                # where 5 is a merge commit.  This is perfectly legal and it screws up the assumption that
                # we'll have an ordered subset.
                # They can be the same length if the most recent job was for a merge commit that didn't bring in
                # any (non-merge) commits of its own.
                assert len(all_new_upstream_commits) >= len(unseen_new_upstream_commits), "Somehow the unseen list is longer than the all-new list?"

                error_func = functools.partial(self._print_differing_commit_lists, all_new_upstream_commits, "all_new_upstream_commits", unseen_new_upstream_commits, "unseen_new_upstream_commits")
                if not set(unseen_new_upstream_commits).issubset(set(all_new_upstream_commits)):
                    error_func("unseen_new_upstream_commits is not a subset of all_new_upstream_commits")

            else:  # not most_recent_job_newer_than_library_rev
                # If the most recent job isn't in the list of all new upstream commits; then the entire
                # list of new upstream commits is the list of the unseen upstream commits.
                unseen_new_upstream_commits = all_new_upstream_commits

            # Step 7: Populate the lists with additional details about the commits
            if library.should_show_commit_details:
                # The chained description lists every commit, however many there are
                detailed = len(all_new_upstream_commits) <= MAX_COMMITS_TO_DESCRIBE or 'verbose-diff' in (getattr(task, 'options', None) or {})
                self._populate_commits(all_new_upstream_commits + unseen_new_upstream_commits, library.repo_url,
                                       common_ancestor, new_version, detailed)

        finally:
            # Step 8 Return us to the origin directory
            os.chdir(self.previous_dir_stack.pop())

        # Step 9: Return it
        return all_new_upstream_commits, unseen_new_upstream_commits

    def _is_ancestor(self, ancestor, descendant):
        # True if ancestor is reachable from descendant (or they are the same commit).
        ret = self.run(["git", "merge-base", "--is-ancestor", ancestor, descendant], clean_return=False)
        if ret.returncode not in (0, 1):
            # e.g. a revision that doesn't exist upstream (any more)
            self.logger.log("Could not determine whether %s is an ancestor of %s: %s" % (
                ancestor, descendant, ret.stderr.strip()), level=LogLevel.Warning)
        return ret.returncode == 0

    def _commits_between(self, revision1, revision2):
        """
        Returns the commits rev1 and rev2, not including rev1.
        If rev1 == rev2, returns an empty list.
        """
        ret = self.run(["git", "log", "--pretty=%H|%ai|%ci", "--no-merges", "%s..%s" % (revision1, revision2)])
        commits = [line.strip() for line in ret.stdout.split("\n")]
        # Put them in order of oldest to newest
        commits.reverse()
        # Populate them into a class but don't get details just yet.
        return [Commit(c) for c in commits if c]

    def _populate_commits(self, commits, repo, revision1, revision2, detailed):
        """
        Fill in the details of commits between revision1 and revision2 with two git
        commands for the whole range, rather than several for each commit, which took
        minutes for thousands of commits. Without detailed, only their authors and
        signatures, as their descriptions and changed files couldn't be shown anyway.
        """
        by_revision = collections.defaultdict(list)
        for c in commits:
            if not c.populated:
                by_revision[c.revision].append(c)
        if not by_revision:
            return
        rev_range = "%s..%s" % (revision1, revision2)

        # A signed commit (with GPG or SSH) has a gpgsig header. We can't verify the
        # signature without the signer's key, only tell whether there is one. The
        # headers are as stored, which may not be UTF-8 (unlike git log's output,
        # which is converted), but the header names we look for are ASCII.
        signed = {}
        for record in self.run(["git", "rev-list", "--no-merges", "--header", rev_range]).stdout.split("\x00"):
            lines = record.lstrip("\n").split("\n\n", 1)[0].split("\n")
            if lines[0]:
                signed[lines[0].strip()] = any(line.startswith(("gpgsig ", "gpgsig-sha256 ")) for line in lines[1:])

        # Each commit starts with \x01, and its fields end with \x00, which can't be in them
        fields = "%x01%H%x00%P%x00%an <%ae>%x00"
        args = ["git", "log", "--no-merges"]
        if detailed:
            args += ["--format=" + fields + "%s%x00%b%x00", "--name-status"]
        else:
            args += ["--format=" + fields]
        for record in self.run(args + [rev_range]).stdout.split("\x01")[1:]:
            values = record.split("\x00")
            revision, parents, author = values[:3]
            details = {}
            if detailed:
                details = {"summary": values[3], "description": values[4], "name_status": values[5]}
            for c in by_revision.pop(revision, []):
                c.populate_from(repo, parents, author, signed.get(revision, False), **details)

        # Any commit the range didn't include, one at a time
        for c in [c for missing in by_revision.values() for c in missing]:
            c.populate_details(repo, self.run)

    def _print_differing_commit_lists(self, list_a, list_a_name, list_b, list_b_name, problem):
        self.logger.log("%s." % problem, level=LogLevel.Error)
        self.logger.log("%s (%s)" % (list_a_name, len(list_a)), level=LogLevel.Error)
        for c in list_a:
            self.logger.log("  - %s" % c, level=LogLevel.Error)
        self.logger.log("%s (%s)" % (list_b_name, len(list_b)), level=LogLevel.Error)
        for c in list_b:
            self.logger.log("  - %s" % c, level=LogLevel.Error)
        raise Exception(problem)

    # =================================================================

    @staticmethod
    def build_author_summary(list_of_commits, max_authors=20):
        """
        A list of each author's number of commits, most first, and whether they were signed.
        """
        counts = collections.defaultdict(lambda: [0, 0])
        for c in list_of_commits:
            counts[c.author.strip()][0 if c.signed else 1] += 1
        if not counts:
            return ""

        # We can only tell a commit has a signature, not check it
        def signatures(signed, unsigned):
            if signed and unsigned:
                return "%d signed but unverified, %d unsigned" % (signed, unsigned)
            state = "signed but unverified" if signed else "unsigned"
            return state if signed + unsigned == 1 else "all " + state

        authors = sorted(counts.items(), key=lambda a: (-sum(a[1]), a[0]))
        lines = ["Commits by author:"]
        for author, (signed, unsigned) in authors[:max_authors]:
            lines.append("  %4d  %s (%s)" % (signed + unsigned, author, signatures(signed, unsigned)))
        if len(authors) > max_authors:
            rest = authors[max_authors:]
            lines.append("  ... and %d more authors, with %d commits" % (len(rest), sum(sum(a[1]) for a in rest)))
        return "\n".join(lines)

    def _commit_block(self, c, verbosity):
        # Render a single commit at the given verbosity:
        #   1: revision, author and the revision link
        #   2: + authored/committed dates and the commit summary
        #   3: + the full description and the lists of changed files
        if not c.populated:
            raise Exception("Tried to build bug description; but commit details not populated.")

        s = "%s by %s\n" % (c.revision, c.author)
        s += c.revision_link + "\n"

        if verbosity >= 2:
            s += "Authored: %s\n" % (c.author_date)
            s += "Committed: %s\n" % (c.commit_date)
            s += "\n"
            s += c.summary + "\n"

        if verbosity >= 3:
            s += "\n"
            s += c.description + "\n"

            if c.files_added:
                s += "\n"
                s += "Files Added:\n"
                for f in c.files_added:
                    s += "  - %s\n" % f

            if c.files_deleted:
                s += "\n"
                s += "Files Deleted:\n"
                for f in c.files_deleted:
                    s += "  - %s\n" % f

            if c.files_modified:
                s += "\n"
                s += "Files Modified:\n"
                for f in c.files_modified:
                    s += "  - %s\n" % f

            if c.files_other:
                s += "\n"
                s += "Files Changed:\n"
                for f in c.files_other:
                    s += "  - %s\n" % f
        return s

    # -----------------------------------------------------------------

    def _build_single_comment_description(self, list_of_commits, max_length, new_commits=None):
        # Render all the commits into a single comment.
        # Reducing the verbosity until the result fits within max_length.

        # The caller has already copied the list; reorder it newest-first for display.
        list_of_commits.reverse()
        list_of_commits = _new_commits_first(list_of_commits, new_commits)

        def _get_details(verbosity):
            if verbosity == 0:
                s = COMMENT_SEPARATOR
                s += "%s commits elided, as they are too long for a bugzilla comment.\n\n" % len(list_of_commits)
                s += COMMENT_SEPARATOR
                return s

            s = COMMENT_SEPARATOR
            for c in list_of_commits:
                s += self._commit_block(c, verbosity)
                s += "\n" + COMMENT_SEPARATOR

            return s

        # Commits without their details only have a one-line entry
        verbosities = (3, 2, 1) if all(c.detailed for c in list_of_commits) else (1,)
        for verbosity in verbosities:
            details = _get_details(verbosity)
            if len(details) <= max_length:
                return [details]
        return [_get_details(verbosity=0)]

    # -----------------------------------------------------------------

    def _commit_entry(self, c, max_length):
        # A commit block plus its trailing separator, rendered at the highest
        # verbosity (3 -> 1) that fits within max_length.
        # In theory, it falls back to the least verbose form if even that is
        # too long to fit, but this will never happen in practice (knock on wood)
        for verbosity in (3, 2, 1):
            entry = self._commit_block(c, verbosity) + "\n" + COMMENT_SEPARATOR
            if len(entry) <= max_length:
                return entry
        return entry

    def _chunk_comments(self, entries, max_length, first_header=""):
        # Greedily group the already-rendered commit entries into comment-sized
        # strings, each kept under max_length. first_header goes on the first
        # comment only. entries is assumed non-empty; the first comment is
        # seeded with the first entry, then each subsequent entry starts a new
        # comment whenever it would overflow the current one.
        comments = []
        current = first_header + COMMENT_SEPARATOR + entries[0]
        for entry in entries[1:]:
            if len(current) + len(entry) > max_length:
                comments.append(current)
                current = COMMENT_SEPARATOR + entry
            else:
                current += entry
        comments.append(current)
        return comments

    def _build_chained_comment_description(self, list_of_commits, max_length, repo_url, new_commits=None, compare_range=None):
        # Always emit full commit details, split across as many comments as needed.
        if not list_of_commits:
            return [""]

        # Prefer the caller's range (e.g. in-tree revision ... new version).
        # Otherwise approximate it from the list: start at the parent of the
        # oldest commit so that commit is included (a `A...B` compare excludes
        # A). The list excludes merge commits, so with merges this can be off.
        if compare_range:
            base_revision, newest_revision = compare_range
        else:
            base_revision = list_of_commits[0].parent_revision
            newest_revision = list_of_commits[-1].revision
        # The caller has already copied the list; reorder it newest-first.
        list_of_commits.reverse()
        list_of_commits = _new_commits_first(list_of_commits, new_commits)

        # Format each commit at full detail, but drop to a lower verbosity for
        # any single commit whose block would not otherwise fit in a comment.
        # A comment is a leading separator followed by entries, so budget for it.
        entry_budget = max_length - len(COMMENT_SEPARATOR)
        entries = [self._commit_entry(c, entry_budget) for c in list_of_commits]

        # If the whole thing fits in one comment, post it as-is, with no header.
        whole_length = len(COMMENT_SEPARATOR) + sum(len(e) for e in entries)
        if whole_length <= max_length:
            return [COMMENT_SEPARATOR + "".join(entries)]

        # It needs multiple comments: head the first one with a link to the
        # whole commit range so it can be reviewed at a glance. Passing the
        # header to _chunk_comments lets its length count against the budget.
        compare_url = repo_and_compare_url(repo_url, base_revision, newest_revision) if (repo_url and base_revision) else None

        if compare_url:
            first_header = "All %s commits: %s\n(continued in following comments)\n\n" % (len(list_of_commits), compare_url)
        else:
            first_header = ""
        return self._chunk_comments(entries, max_length, first_header)

    # -----------------------------------------------------------------

    def build_bug_description(self, list_of_commits, max_length, repo_url=None, options=None, new_commits=None, compare_range=None):
        # The commits are ordered oldest to newest. Copy once here since both
        # builders reorder the list in place, then dispatch on the task options.
        # new_commits, if given, are listed first (the bug says they're the top N).
        # compare_range, if given, is the (from, to) of the link to all commits.
        options = options or {}
        list_of_commits = copy.deepcopy(list_of_commits)
        if 'verbose-diff' in options:
            return self._build_chained_comment_description(list_of_commits, max_length, repo_url, new_commits, compare_range)
        return self._build_single_comment_description(list_of_commits, max_length, new_commits)
