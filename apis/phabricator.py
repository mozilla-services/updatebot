#!/usr/bin/env python3

# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.
import re
import shlex
import json

from components.utilities import retry
from components.logging import logEntryExit, LogLevel
from components.providerbase import BaseProvider, INeedsCommandProvider, INeedsLoggingProvider


def quote_echo_string(s):
    # Also when it has a ', such as a comment's text
    return shlex.quote(s)


# arc diff asks before submitting a file whose diff (with full-file context) is
# over 4 MiB, and aborts without a TTY. The message is wrapped across lines.
ARC_DIFF_TOO_LARGE = re.compile(r"Diff\s+for\s+'([^']+)'\s+with\s+context\s+is\s+([\d,]+)\s+bytes\s+in\s+length")
# What Phabricator's PHP answers, in place of a Conduit response, when arc's request
# is larger than it accepts. arc sends each changed file whole, so a diff of a few
# MB can make a request of tens of MB.
CONDUIT_REQUEST_TOO_LARGE = re.compile(r"POST Content-Length of (\d+) bytes exceeds the limit of (\d+) bytes")


# How arc refuses a flag it doesn't have, such as --less-context without Mozilla's patch
ARC_UNRECOGNIZED_ARGUMENT = re.compile(r"Unknown argument '(?:--)?([\w-]+)'|Argument \"--([\w-]+)\" is unrecognized|Unrecognized argument \"--([\w-]+)\"")


class ArcUnrecognizedArgumentError(Exception):
    pass


LESS_CONTEXT_NOTE = (
    "This commit was too large to submit to Phabricator with full context, so it was "
    "submitted with only a few lines of context around each change, and the rest of "
    "each file can't be expanded here.")


class DiffTooLargeError(Exception):
    def __init__(self, message, submitted=()):
        super().__init__(message)
        # The revisions of the commits below the one that was too large to submit
        self.submitted = list(submitted)


# arc diff asks some questions it can't be told the answer to in advance, and arc
# exits without an answer because stdin isn't a TTY. The question is printed last,
# after a blank line, possibly wrapped.
ARC_UNANSWERED_PROMPT = re.compile(r"(?:^|\n\n)((?:(?!\n\n).)*\[(?:Y/n|y/N)\])\s*$", re.DOTALL)


class ArcNeedsInputError(Exception):
    def __init__(self, prompt):
        super().__init__("arc diff stopped to ask a question nobody can answer: " + prompt)
        self.prompt = prompt


class ConduitError(Exception):
    def __init__(self, method, result):
        super().__init__("Got an error from phabricator calling %s: %s" % (method, result))
        self.error_message = result.get('errorMessage') or ""


class PhabricatorProvider(BaseProvider, INeedsCommandProvider, INeedsLoggingProvider):
    def __init__(self, config):
        if 'url' not in config:
            if config['General']['env'] == "dev":
                self.url = "https://phabricator-dev.allizom.org/"
            elif config['General']['env'] == "prod":
                self.url = "https://phabricator.services.mozilla.com/"
            else:
                assert ('url' in config) or (config['General']['env'] in ["dev", "prod"]), "No phabricator url provided, and unknown operating environment"
        else:
            self.url = config['url']

    def _call_conduit(self, method, params):
        cmd = "echo " + quote_echo_string(json.dumps(params))
        cmd += " | arc call-conduit --conduit-uri=%s %s --" % (self.url, method)
        ret = self.run(cmd, shell=True)
        try:
            result = json.loads(ret.stdout)
        except Exception:
            raise Exception("Could not decode response as JSON: %s" % ret.stdout)
        if result['error']:
            raise ConduitError(method, result)
        return result['response']

    def _search_one(self, method, constraints, what):
        data = self._call_conduit(method, {"constraints": constraints})['data']
        if len(data) != 1:
            raise Exception("When querying conduit for %s, we got back %i results" % (what, len(data)))
        return data[0]

    def _edit_revision(self, phab_revision, transactions):
        return self._call_conduit("differential.revision.edit", {"transactions": transactions, "objectIdentifier": str(phab_revision)})

    # Only called from is_commandeered, which retries
    def _own_phid(self):
        if not getattr(self, '_phid', None):
            self._phid = self._call_conduit("user.whoami", {})['phid']
        return self._phid

    @logEntryExit
    @retry
    def is_commandeered(self, phab_revision):
        """Whether someone else has made themselves the author of one of our revisions."""
        revision = self._search_one("differential.revision.search", {"ids": [int(phab_revision)]}, "revision %s" % phab_revision)
        return revision['fields']['authorPHID'] != self._own_phid()

    # Only a note, so not worth minutes of retries
    @retry(times=3)
    def _note_less_context(self, phab_revision):
        self._edit_revision(phab_revision, [{"type": "comment", "value": LESS_CONTEXT_NOTE}])

    @retry
    def _associate_bug_id(self, phab_revision, bug_id):
        self._edit_revision(phab_revision, [{"type": "bugzilla.bug-id", "value": str(bug_id)}])

    @retry
    def _chain_revisions(self, parent_rev, child_rev):
        parent_phid = self._search_one("differential.revision.search", {"ids": [int(parent_rev)]}, "revision %s" % parent_rev)['phid']
        self._edit_revision(child_rev, [{"type": "parents.add", "value": [parent_phid]}])

    def _link_revisions(self, bug_id, phab_revisions):
        """Chain the revisions of a stack of commits together, oldest first, and
        associate them with the bug."""
        for parent_rev, child_rev in zip(phab_revisions, phab_revisions[1:]):
            self._chain_revisions(parent_rev, child_rev)
        for p in phab_revisions:
            self._associate_bug_id(p, bug_id)

    @retry(giveup=(DiffTooLargeError, ArcNeedsInputError, ArcUnrecognizedArgumentError))
    def _arc_diff(self, rev_id, less_context=False, retry_attempt=None):
        """Submit the commits from rev_id to the working directory's parent as one
        revision with arc diff, and return the revision's number."""

        context_str = "only a few lines of context" if less_context else "full context"

        cmd = ["arc", "diff", "--verbatim", "--conduit-uri", self.url]
        if less_context:
            # Mozilla's patch to arc puts back this flag, which upstream removed
            cmd.append("--less-context")
        if retry_attempt > 1:
            cmd.append("--trace")
        if rev_id:
            cmd.append(rev_id)
        cmd.append("--")

        ret = self.run(cmd, clean_return=False)
        std_output = ret.stdout
        all_output = (ret.stdout or "") + (ret.stderr or "")

        # -----------------
        # Now go through several different types of errors we might encounter

        #   -----------------
        #   An individual file is too large
        too_large = ARC_DIFF_TOO_LARGE.search(std_output)
        if too_large:
            raise DiffTooLargeError(
                "with %s, arc diff won't submit %s, whose diff is %s bytes, over arc's limit of 4 MiB for a single file"
                % ((context_str,) + too_large.groups()))

        #   -----------------
        #   We don't recognize --less-context
        unrecognized = ARC_UNRECOGNIZED_ARGUMENT.search(all_output)
        if ret.returncode and unrecognized:
            raise ArcUnrecognizedArgumentError("arc diff doesn't have the --%s flag" % next(g for g in unrecognized.groups() if g))

        #   -----------------
        #   The entire request is too large
        request_too_large = CONDUIT_REQUEST_TOO_LARGE.search(all_output)
        if request_too_large:
            raise DiffTooLargeError(
                "with %s, Phabricator refused arc's request of %s bytes, over its limit of %s bytes"
                % ((context_str,) + tuple("{:,}".format(int(n)) for n in request_too_large.groups())))

        #   -----------------
        #   We got a prompt
        if ret.returncode:
            # Asking again would get the same question
            prompt = ARC_UNANSWERED_PROMPT.search(std_output)
            if prompt:
                raise ArcNeedsInputError(" ".join(prompt.group(1).split()))

        #   -----------------
        #   We recognize the return code from --trace
        if ret.returncode == 255 and retry_attempt > 1:
            pass

        #   -----------------
        #   Okay FINALLY we think it's okay.
        else:
            ret.check_returncode()

        phab_revision = False
        r = re.compile(self.url + "D([0-9]+)")
        for line in std_output.split("\n"):
            s = r.search(line)
            if s:
                phab_revision = s.groups(0)[0]

        if not phab_revision:
            raise Exception("Could not find a phabricator revision in the output of arc diff using regex %s" % r.pattern)

        return phab_revision

    def _submit_individual_patch(self, rev_id):
        """Submit the commits from rev_id to the working directory's parent as one
        revision with arc diff, and return the revision's number. Handle diffs that
        are too large by trying again with --less-context"""

        try:
            return self._arc_diff(rev_id)
        except DiffTooLargeError as full:
            self.logger.log("Couldn't submit a commit: %s. Submitting it again with only a few lines of context." % full, level=LogLevel.Warning)
            original_too_full_message = str(full)[0].upper() + str(full)[1:]
            try:
                phab_revision = self._arc_diff(rev_id, less_context=True)
            except DiffTooLargeError as less:
                raise DiffTooLargeError("%s; and %s." % (original_too_full_message, less)) from less
            except ArcUnrecognizedArgumentError as e:
                self.logger.log("%s, so it can't submit with only a few lines of context." % e, level=LogLevel.Warning)
                raise DiffTooLargeError("%s, and %s to submit it with only a few lines of context." % (original_too_full_message, e)) from e
        try:
            self._note_less_context(phab_revision)
        except Exception as e:
            # The revision is what matters; don't lose it, or the try run, over its note
            self.logger.log("Couldn't comment on D%s that it has only a few lines of context: %s" % (phab_revision, e), level=LogLevel.Warning)
            self.logger.log_exception(e)
        return phab_revision

    @logEntryExit
    def submit_patches(self, bug_id, num_commits):
        phab_revisions = []

        # arc diff will squash everything from the base to the working parent into a
        # single revision, so to submit each commit as its own revision we walk the
        # stack from the bottom-most commit upward, submitting one commit at a time.
        # (num_commits is 1 for a plain vendor, 2+ when there are local patches, and 3+
        # when the AI added a commit resolving patch conflicts.)
        try:
            if num_commits > 1:
                # Checkout to the bottom-most commit we're submitting.
                self.run(["hg", "checkout", "tip~%d" % (num_commits - 1)])
                # Submit it as the diff from the base to the current working tree.
                phab_revisions.append(self._submit_individual_patch(""))
                # Then evolve up one commit at a time, submitting each on its own.
                for _ in range(num_commits - 1):
                    self.run(["hg", "next"])
                    phab_revisions.append(self._submit_individual_patch(".^"))
            else:
                # Submit only the single (vendoring) commit.
                phab_revisions.append(self._submit_individual_patch("tip^"))
        except DiffTooLargeError as e:
            # Still link up the revisions of the commits below it, so they can be found
            # from the bug, but they and the try run matter more than linking them
            try:
                self._link_revisions(bug_id, phab_revisions)
            except Exception as link_error:
                self.logger.log("Couldn't link up the revisions %s: %s" % (phab_revisions, link_error), level=LogLevel.Warning)
                self.logger.log_exception(link_error)
            raise DiffTooLargeError(str(e), phab_revisions) from e

        self._link_revisions(bug_id, phab_revisions)

        # Done
        for p in phab_revisions:
            self.logger.log("Submitted phabricator patch at {0}".format(self.url + p), level=LogLevel.Info)
        return phab_revisions

    @logEntryExit
    @retry
    def set_reviewer(self, phab_revision, phab_username):
        # A review group is a project, with its own search endpoint
        if phab_username[0] == "#":
            phid = self._search_one("project.search", {"slugs": [phab_username]}, "project %s" % phab_username)['phid']
        else:
            phid = self._search_one("user.search", {"usernames": [phab_username]}, "username %s" % phab_username)['phid']

        # reviewers.add, not reviewers.set: anyone already reviewing should stay a reviewer
        self._edit_revision(phab_revision, [{"type": "reviewers.add", "value": [phid]}])

    @logEntryExit
    @retry
    def abandon(self, phab_revision):
        try:
            self._edit_revision(phab_revision, [{"type": "abandon", "value": True}])
        except ConduitError as e:
            if "You can not abandon this revision because it has already been closed." in e.error_message:
                self.logger.log("Strangely, the phabricator revision %s was already closed when we tried to abandon it. Oh well." % phab_revision, level=LogLevel.Warning)
            elif "You can not abandon this revision because you are not the author." in e.error_message:
                # Someone commandeered the revision, so it's theirs to keep or abandon
                self.logger.log("The phabricator revision %s has been commandeered by someone else, so we're leaving it alone instead of abandoning it." % phab_revision, level=LogLevel.Info)
            else:
                raise
