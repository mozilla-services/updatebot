#!/usr/bin/env python3

# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.

import inspect
from functools import wraps
from collections import OrderedDict

from components.providerbase import BaseProvider
from components.utilities import AssertFalse
from components.logging import logEntryExit
from components.providerbase import INeedsLoggingProvider

from tests.mock_treeherder_server import TYPE_HEALTH, TYPE_JOBS, TYPE_BUGSUGGESTIONS, TYPE_TASK


"""
Optional callbacks:
    If present, these callbacks will be used instead of the default value

vendor          ./mach vendor
commit          hg commit
phab_submit     arc diff --verbatim
try_submit      ./mach try

Required Callbacks
    If these commands are run, callbacks must be supplied or it will cause errors.

abandon         echo {\"transactions\": [{\"type\": \"abandon\"")
patch           ./mach vendor --patch-mode only (a library's second stage, in the old format)


The callbacks MAY take a single parameter - if they do, they will receive
a string containing the command that was to be executed.

The callbacks MAY return either a string, or a tuple of (int, string).
If it returns a tuple, the integer is interpetted as the returncode of the
mocked execution, and the string as the standard output.
If it returns a string, it is interpretted as the standard output and a
returncode os 0 is used.
"""


def FAKE_HISTORY_IS_ANCESTOR(expected_values, cmd):
    # The functionality tests fake a linear history: the in-tree revision
    # ('_current', which is what 'git merge-base' returns) followed by the
    # commits from git_pretty_output_func, which are newest-first.
    newest_first = [line.split("|")[0] for line in expected_values.git_pretty_output_func(False)]
    history = ["_current"] + list(reversed(newest_first))
    ancestor, descendant = cmd.split()[-2:]
    if ancestor == descendant:
        return (0, "")
    if ancestor in history and descendant in history and history.index(ancestor) < history.index(descendant):
        return (0, "")
    return (1, "")


def FAKE_COMMIT_RANGE(expected_values, cmd):
    # The revisions of the commits a `git log`/`git rev-list` over the command's
    # range lists, like the faked `git log --pretty=%H|%ai|%ci` does
    return [line.split("|")[0] for line in expected_values.git_pretty_output_func("_current" not in cmd)]


def FAKE_COMMIT_DETAILS(expected_values, cmd):
    # `git log --format=...` for the details of every commit in the range: the same
    # values as the per-commit commands below
    detailed = "--name-status" in cmd
    records = []
    for revision in FAKE_COMMIT_RANGE(expected_values, cmd):
        record = "\x01%s\x00abcdef1234567890abcdef1234567890abcdef12\x00Tom Ritter\x00" % revision
        if detailed:
            record += "Roll SPIRV-Tools from a61d07a72763 to 1cda495274bb (1 revision)\x00%s\x00\n%s" % (GIT_COMMIT_BODY, GIT_DIFF_FILES_CHANGES)
        records.append(record)
    return "\n".join(records)


def FAKE_COMMIT_HEADERS(expected_values, cmd):
    # `git rev-list --header`: each commit as stored, signed, separated by NUL
    return "".join("%s\n%s\x00" % (revision, GIT_CAT_FILE_SIGNED_COMMIT) for revision in FAKE_COMMIT_RANGE(expected_values, cmd))


def SHARED_COMMAND_MAPPINGS(expected_values, command_callbacks):
    def echo_str(s):
        return s.replace("echo {", "echo '{")

    global phab_calls
    phab_calls = -1

    def default_phab_submit():
        global phab_calls
        phab_calls += 1

        value = expected_values.phab_revision_func()

        # If we have two_phab_revisions, then we need to increment the
        # phab revision on every other call.
        if expected_values.two_phab_revisions:
            value += (phab_calls % 2)

        return ARC_OUTPUT % (value, value)

    def call(callback, cmd):
        return callback(cmd) if len(inspect.signature(callback).parameters) > 0 else callback()

    # A model of the checkout's history, as the line of commits from the base revision
    # to the working directory's parent, enough for committing each vendoring stage,
    # rewording the commits by grafting them, and stripping them.
    base = "%040x" % 0
    history = {'line': [], 'made': 0}

    def new_node():
        history['made'] += 1
        return "%040x" % (1000 + history['made'])

    def commit(cmd):
        ret = call(command_callbacks.get('commit', lambda: ""), cmd)
        history['line'].append(new_node())
        return ret

    def amend():
        history['line'][-1] = new_node()
        return ""

    def current_revision():
        return history['line'][-1] if history['line'] else base

    def commits_since(cmd):
        # hg log -r REV::. - REV
        revision = cmd.split()[3].split("::")[0]
        if revision == base:
            return "".join(n + "\n" for n in history['line'])
        if revision in history['line']:
            return "".join(n + "\n" for n in history['line'][history['line'].index(revision) + 1:])
        return ""

    def update(cmd):
        revision = cmd.split()[-1]
        history['line'] = history['line'][:history['line'].index(revision) + 1] if revision in history['line'] else []
        return ""

    def graft():
        history['line'].append(new_node())
        return ""

    def strip(cmd):
        if "roots(outgoing())" in cmd:
            history['line'] = []
        else:
            # Only commits on the working directory's line; the others are elsewhere
            revision = cmd.split()[-1]
            if revision in history['line']:
                history['line'] = history['line'][:history['line'].index(revision)]
        return ""

    def reset():
        history['line'] = []
        return ""

    return OrderedDict([
        ("hg revert --all --no-backup", lambda: ""),
        ("hg addremove", lambda: ""),
        ("hg --config ui.relative-paths=no status", command_callbacks.get('changed_files', lambda: "media/libdav1d/src/changed.c")),
        ("./mach vendor --patch-mode only", command_callbacks.get('patch', AssertFalse)),
        ("./mach vendor --check-for-update", command_callbacks.get('check_for_update', lambda: expected_values.library_new_version_id() + " 2020-08-21T15:13:49.000+02:00")),
        ("./mach vendor ", command_callbacks.get('vendor', lambda: "")),
        ("hg commit --amend", amend),
        ("hg commit", commit),
        ("hg status --modified --added --removed", command_callbacks.get('stage_changes', lambda: "M media/libdav1d/src/changed.c")),
        ("hg log -r . -l 1 -T {node}", current_revision),
        ("hg log -r ", commits_since),
        ("hg update -r", update),
        ("hg update -C -r", update),
        ("hg graft", graft),
        ("hg checkout -C .", reset),
        ("hg purge .", lambda: ""),
        ("hg status", lambda: ""),
        ("hg strip", strip),
        ("hg log -r tip --template", lambda: "a61d07a72763"),
        ("hg diff --git", command_callbacks.get('stack_diff', lambda: "diff --git a/media/libdav1d/src/changed.c b/media/libdav1d/src/changed.c\n")),
        ("hg diff --stat", lambda: " accessible/interfaces/ia2/moz.build |  6 +++---\n 1 files changed, 3 insertions(+), 3 deletions(-)\n"),
        ("arc diff --verbatim", command_callbacks.get('phab_submit', default_phab_submit)),
        ("arcanist diff --verbatim", command_callbacks.get('phab_submit', default_phab_submit)),
        (echo_str("echo {\"constraints\""), command_callbacks.get('conduit_search', lambda: CONDUIT_USERNAME_SEARCH_OUTPUT)),  # This is also used for differential.revision.search, that's alright
        (echo_str("echo {}"), lambda: CONDUIT_WHOAMI_OUTPUT),
        (echo_str("echo {\"transactions\": [{\"type\": \"reviewers.add\""), lambda: CONDUIT_EDIT_OUTPUT),
        (echo_str("echo {\"transactions\": [{\"type\": \"abandon\""), command_callbacks.get('abandon', AssertFalse)),
        (echo_str("echo {\"transactions\": [{\"type\": \"bugzilla.bug-id\""), command_callbacks.get('phab_associate', lambda: CONDUIT_EDIT_OUTPUT)),
        (echo_str("echo {\"transactions\": [{\"type\": \"parents.add\""), lambda: CONDUIT_EDIT_OUTPUT),
        (echo_str("echo {\"transactions\": [{\"type\": \"comment\""), command_callbacks.get('phab_comment', lambda: CONDUIT_EDIT_OUTPUT)),
        ("git log -1 --oneline", lambda: "0481f1c (HEAD -> issue-115-add-revision-to-log, origin/issue-115-add-revision-to-log) Issue #115 - Add revision of updatebot to log output"),
        ("git clone --filter=blob:none --no-checkout https://example.invalid .", command_callbacks.get('upstream_clone', lambda: "")),
        ("git merge-base --is-ancestor", lambda cmd: FAKE_HISTORY_IS_ANCESTOR(expected_values, cmd)),
        ("git merge-base", lambda: "_current"),
        ("git rev-parse", lambda: "abcdef1234567890abcdef1234567890abcdef12"),
        ("git log --pretty=%H|%ai|%ci", lambda cmd: "\n".join(expected_values.git_pretty_output_func("_current" not in cmd))),
        ("git log --no-merges --format=", lambda cmd: FAKE_COMMIT_DETAILS(expected_values, cmd)),
        ("git rev-list --no-merges --header", lambda cmd: FAKE_COMMIT_HEADERS(expected_values, cmd)),
        ("git diff --name-status", lambda: GIT_DIFF_FILES_CHANGES),
        ("git log --pretty=%s", lambda: "Roll SPIRV-Tools from a61d07a72763 to 1cda495274bb (1 revision)"),
        ("git log --pretty=%an", lambda: "Tom Ritter"),
        ("git log --pretty=%b", lambda: GIT_COMMIT_BODY),
        ("git cat-file commit", lambda: GIT_CAT_FILE_SIGNED_COMMIT),
    ])


def TRY_OUTPUT(revision, include_auto_line=True):
    s = ""
    if include_auto_line:
        s = "warning: 'mach try auto' is experimental, results may vary!\n"
    s += """
Test configuration changed. Regenerating backend.
Creating temporary commit for remote...
A try_task_config.json
pushing to ssh://hg.mozilla.org/try
searching for changes
remote: adding changesets
remote: adding manifests
remote: adding file changes
remote: recorded push in pushlog
remote: added 2 changesets with 1 changes to 6 files (+1 heads)
remote:
remote: View your changes here:
remote:   https://hg.mozilla.org/try/rev/a8adec7d117968b8f0006a9e54393dba7c444717
remote:   https://hg.mozilla.org/try/rev/%s
remote:
remote: Follow the progress of your build on Treeherder:
remote:   https://treeherder.mozilla.org/jobs?repo=try&revision=%s
remote: recorded changegroup in replication log in 0.011s
push complete
temporary commit removed, repository restored
""" % (revision, revision)
    return s


# What hg.mozilla.org's push hook prints when try is closed, and when it can't reach treestatus
TRY_CLOSED_OUTPUT = """
Creating temporary commit for remote...
pushing to ssh://hg.mozilla.org/try
remote: adding changesets
remote: adding manifests
remote: adding file changes
remote:
remote:
remote: ************************** ERROR ****************************
remote: try is CLOSED! Reason: infra: worker pools are down
remote: To push despite the closed tree, include "CLOSED TREE" in your push comment
remote: *************************************************************
remote:
remote:
remote: transaction abort!
remote: rollback completed
temporary commit removed, repository restored
Error running mach:
"""

TRY_TREESTATUS_UNAVAILABLE_OUTPUT = """
Creating temporary commit for remote...
pushing to ssh://hg.mozilla.org/try
remote: ************************** ERROR ****************************
remote: Error accessing https://treestatus.prod.lando.prod.cloudops.mozgcp.net/trees/try :
remote: HTTP Error 502: Bad Gateway
remote: Unable to check if the tree is open - treating as if CLOSED.
remote: To push regardless, include "CLOSED TREE" in your push comment.
remote: *************************************************************
remote: transaction abort!
remote: rollback completed
temporary commit removed, repository restored
Error running mach:
"""

TRY_LOCKED_OUTPUT = """
Creating temporary commit for remote...
A try_task_config.json
pushing to ssh://hg.mozilla.org/try
searching for changes
remote: waiting for lock on working directory of /repo/hg/mozilla/try held by process '18116' on host 'hgssh1.dmz.mdc1.mozilla.com/effffffc'
remote: abort: working directory of /repo/hg/mozilla/try: timed out waiting for lock held by 'hgssh1.dmz.mdc1.mozilla.com/effffffc:20282'
temporary commit removed, repository restored
Error running mach:

    ['try', 'auto']

The error occurred in code that was called by the mach command. This is either
a bug in the called code itself or in the way that mach is calling it.
You can invoke ``./mach busted`` to check if this issue is already on file. If it
isn't, please use ``./mach busted file try`` to report it. If ``./mach busted`` is
misbehaving, you can also inspect the dependencies of bug 1543241.
"""

ARC_OUTPUT = """
Submitting 1 commit for review:
(New) 539627:dc5f73bea33e Bug 1652039 - Include checks in subdirectories in MozillaTidyModule.cpp r?andi
dc5f73bea33e is based off non-public commit 76fbb2477f01
Warning: found 2 untracked files (will not be submitted):
  sshkey.patch
  taskcluster/ci/fetch/toolchains.yml.orig
Automatically submitting (as per submit.auto_submit in ~/.moz-phab-config)

Creating new revision:
539627:dc5f73bea33e Bug 1652039 - Include checks in subdirectories in MozillaTidyModule.cpp r?andi
1 new orphan changesets
rebasing 539628:2f4625139f7e "Bug 1652037 - Wire up build_clang_tidy_external in build-clang.py r?#build" (civet)
1 files updated, 0 files merged, 0 files removed, 0 files unresolved
(activating bookmark civet)

Completed
(D%s) 539629:94adaadd8131 Bug 1652039 - Include checks in subdirectories in MozillaTidyModule.cpp r?andi
-> https://phabricator-dev.allizom.org/D%s
"""

# This is also used for differential.revision.search, that's alright, because it returns a PHID
# even if it's not the right type of PHID.
CONDUIT_USERNAME_SEARCH_OUTPUT = """
{"error":null,"errorMessage":null,"response":{"data":[{"id":154,"type":"USER","phid":"PHID-USER-dd6rge2k2csia46r2wcw","fields":{"authorPHID":"PHID-USER-updatebot0000000000","username":"tjr","realName":"Tom Ritter","roles":["verified","approved","activated"],"dateCreated":1519415695,"dateModified":1519416233,"policy":{"view":"public","edit":"no-one"}},"attachments":[]}],"maps":[],"query":{"queryKey":null},"cursor":{"limit":100,"after":null,"before":null,"order":null}}}
"""

CONDUIT_WHOAMI_OUTPUT = """
{"error":null,"errorMessage":null,"response":{"phid":"PHID-USER-updatebot0000000000","userName":"updatebot","realName":"Updatebot"}}
"""

CONDUIT_EDIT_OUTPUT = """
{"error":null,"errorMessage":null,"response":{"object":{"id":3643,"phid":"PHID-DREV-4pi6s6fwd57bktfzvfns"},"transactions":[{"phid":"PHID-XACT-DREV-om5mlg2ib34yaoi"},{"phid":"PHID-XACT-DREV-2pzq4qktezb7qqc"}]}}
"""

GIT_DIFF_FILES_CHANGES = """
M	src/libANGLE/renderer/vulkan/VertexArrayVk.cpp
M	src/tests/gl_tests/StateChangeTest1.cpp
A	src/tests/gl_tests/StateChangeTest2.cpp
D	src/tests/gl_tests/StateChangeTest3.cpp
R	src/tests/gl_tests/StateChangeTest4.cpp
Q	src/tests/gl_tests/StateChangeTest5.cpp
"""

# The headers of a signed commit, from `git cat-file commit`
GIT_CAT_FILE_SIGNED_COMMIT = """tree 4b825dc642cb6eb9a060e54bf8d69288fbee4904
parent abcdef1234567890abcdef1234567890abcdef12
author Tom Ritter <tom@ritter.vg> 1612908604 -0500
committer GitHub <noreply@github.com> 1612908604 -0500
gpgsig -----BEGIN PGP SIGNATURE-----
 wsBcBAABCAAQBQJgIu88CRBK7hj4Ov3rIwAAdHIIAJgf
 =abcd
 -----END PGP SIGNATURE-----

Roll SPIRV-Tools from a61d07a72763 to 1cda495274bb (1 revision)
"""

GIT_COMMIT_BODY = """
If glBufferSubData results in a new vk::BufferHelper allocation,
VertexArrayVk::mCurrentElementArrayBuffer needs to be updated.
VertexArrayVk::syncState was working under the assumption that
DIRTY_BIT_ELEMENT_ARRAY_BUFFER_DATA cannot result in a vk::BufferHelper
pointer change.

This assumption was broken in
https://chromium-review.googlesource.com/c/angle/angle/+/2204655.

Bug: b/178231226
Change-Id: I969549c5ffec3456bdc08ac3e03a0fa0e7b4593f
(cherry picked from commit bb062070cb5257098f0e2d775fa66b74d6d32468)
Reviewed-on: https://chromium-review.googlesource.com/c/angle/angle/+/2693346
Reviewed-by: Jamie Madill <jmadill@chromium.org>
Commit-Queue: Jamie Madill <jmadill@chromium.org>
"""


ALL_BUGS = False
ONLY_OPEN = True


class MockedBugzillaProvider(BaseProvider, INeedsLoggingProvider):
    def __init__(self, config):
        self.config = config
        self._get_filed_bug_id_func = config['get_filed_bug_id_func']
        self._filed_bug_ids_func = config['filed_bug_ids_func']
        if config['assert_affected_func']:
            self._assert_affected_func = config['assert_affected_func']
        else:
            self._assert_affected_func = AssertFalse
        self._assert_prior_bug_reference = config['assert_prior_bug_reference']
        if config['assert_assignee_func']:
            self._assert_assignee_func = config['assert_assignee_func']
        else:
            self._assert_assignee_func = lambda x: x

    @logEntryExit
    def file_bug(self, library, summary, description, cc, needinfo=None, see_also=None, blocks=None):
        references_prior_bug = "I've never filed a bug on before." in description
        if len(self._filed_bug_ids_func(False)) > 0:
            assert not self._assert_prior_bug_reference or references_prior_bug, "We did not reference a prior bug when we should have"
            self.config['expect_a_dupe'] = True
        else:
            assert not self._assert_prior_bug_reference or not references_prior_bug, "We should not have referenced a prior bug but we did"
            self.config['expect_a_dupe'] = False

        return self._get_filed_bug_id_func()

    @logEntryExit
    def comment_on_bug(self, bug_id, comment, needinfo=None, assignee=None):
        self._assert_assignee_func(assignee)
        if len(comment) > 65535:
            assert False, "Bug comment cannot be longer than 65535 characters"
        pass

    @logEntryExit
    def wontfix_bug(self, bug_id, comment):
        pass

    @logEntryExit
    def dupe_bug(self, bug_id, comment, dup_id):
        assert self.config['expect_a_dupe'], "We marked a bug as a duplicate when we weren't execting to."
        assert bug_id == list(self._filed_bug_ids_func(ALL_BUGS).keys())[-1], \
            "We expected to close %s as a dupe, but it was actually %s" % (
                list(self._filed_bug_ids_func(ALL_BUGS).keys())[-1], bug_id)
        assert dup_id == self._get_filed_bug_id_func(), \
            "We expected to mark %s as a dupe of %s as a dupe, but we actually marked it a dupe of %s" % (
                bug_id, self._get_filed_bug_id_func(), dup_id)

    @logEntryExit
    def find_open_bugs_info(self, bug_ids):
        return self._filed_bug_ids_func(ONLY_OPEN)

    @logEntryExit
    def mark_ff_version_affected(self, bug_id, ff_version, affected):
        self._assert_affected_func(bug_id, ff_version, affected)

    @logEntryExit
    def bug_has_landing_link(self, bug_id):
        return False


# Decorator for the response callback given to MockTreeherderServer
# It will initialize function-static variables `health_calls` and 'jobs_calls'
# and increment them after every call to the function.
# This reduces boilerplate in the individual tests that will define their own
# callbacks.
def treeherder_response(treeherder_response_func):
    @wraps(treeherder_response_func)
    def func_wrapper(request_type, fullpath):
        ret = treeherder_response_func(request_type, fullpath)
        if request_type == TYPE_HEALTH:
            func_wrapper.health_calls += 1
        elif request_type == TYPE_JOBS:
            func_wrapper.jobs_calls += 1
        elif request_type == TYPE_BUGSUGGESTIONS:
            func_wrapper.bug_suggestions_calls += 1
        elif request_type == TYPE_TASK:
            func_wrapper.task_calls += 1
        else:
            raise Exception("Unknown request type given to treeherder_response")
        return ret
    func_wrapper.health_calls = 0
    func_wrapper.jobs_calls = 0
    func_wrapper.bug_suggestions_calls = 0
    func_wrapper.task_calls = 0
    return func_wrapper
