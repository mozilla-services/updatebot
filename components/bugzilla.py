#!/usr/bin/env python3

# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.
from apis.bugzilla_api import fileBug, commentOnBug, closeBug, openBugsMetadata, markFFVersionAffected, getBugComments, CommentRejectedError, task_log_url
from components.providerbase import BaseProvider, INeedsLoggingProvider
from components.logging import LogLevel, logEntryExit


class CommentTemplates:
    @staticmethod
    def VENDOR_COMMAND(library, revision):
        # The revision we vendored, so the command reproduces our patch even after upstream moves on
        command = "./mach vendor %s --revision %s" % (library.yaml_path, revision)
        if getattr(library, 'uses_stages', False) and len(library.stages) > 1:
            # mach requires a stage; all of them makes the same commits Updatebot did
            command += " --stage all"
        return command

    @staticmethod
    def UPDATE_SUMMARY(library, new_release_version, release_timestamp):
        return "Update %s to new version %s from %s UTC" % (
            library.name, new_release_version, release_timestamp)

    @staticmethod
    def UPDATE_DETAILS_WITHOUT_COMMITS(library, commit_stats, error):
        return """
Updatebot couldn't get the list of upstream commits for this update from %s, so they aren't listed here. The error was:

> %s

Here are the overall diff statistics.

----------------------------------------
%s
""" % (library.repo_url, error.strip().replace("\n", "\n> "), commit_stats)

    @staticmethod
    def LICENSE_FILES_CHANGED(files):
        return """
This update changes license files, so please check that the license in moz.yaml is still correct:

%s
""" % "\n".join("- " + f for f in files)

    @staticmethod
    def UPDATE_DETAILS(num_commits, num_new_commits, commit_stats, commit_details, author_summary=""):
        new_commit_str = ""
        if num_new_commits != num_commits:
            if num_new_commits == 0:
                new_commit_str = ", all of which I've filed a bug on before"
            elif num_new_commits == 1:
                new_commit_str = ", including %s new upstream commit I've never filed a bug on before. (It's the top one.)" % (num_new_commits)
            else:
                new_commit_str = ", including %s new upstream commits I've never filed a bug on before. (They're the top %s.)" % (num_new_commits, num_new_commits)

        return """
This update covers %s commits%s. Here are the overall diff statistics%s.

----------------------------------------
%s
%s
%s
""" % (num_commits, new_commit_str, ", and then the commit information" if commit_details else "", commit_stats, ("\n" + author_summary + "\n") if author_summary else "", commit_details)

    @staticmethod
    def EXAMINE_COMMITS_SUMMARY(library, new_commits):
        return "Examine %s for %s new commits, culminating in %s (%s)" % (
            library.name, len(new_commits), new_commits[-1].revision, new_commits[-1].commit_date)

    @staticmethod
    def COMMENT_ALSO_AFFECTS(ff_version, repo):
        return "It looks like this set of revision(s) also affects Firefox version %s (which is currently on %s)." % (
            ff_version, repo)

    @staticmethod
    def EXAMINE_COMMITS_BODY(library, task, commit_details, open_dependencies):
        open_dependencies_str = ""
        if open_dependencies:
            open_dependencies = [str(x) for x in open_dependencies]
            open_dependencies_str = """\n
This list only contains new commits, it looks like there are other open dependencies
that contain other commits you should review: Bug """ + ", Bug ".join(open_dependencies)

        return """
We detected new commits to %s %s which is currently at revision %s.%s

Please review these and determine if an update to the library is necessary.
If no update is necessary, this bug may have its security-group cleared and
set to INVALID. If the issue is security-sensitive it should change to a
security group.

%s
        """ % (
            library.name,
            "on branch '" + task.branch + "'" if task.branch else "",
            library.revision,
            open_dependencies_str,
            commit_details
        )

    @staticmethod
    def UNEXPECTED_JOB_STATE():
        return """
Updatebot has encountered an unknown error and does not know how to further
process this library update. Please review and take manual action for this update.

The Updatebot maintainers have been notified and Updatebot will no longer process
this update.
"""

    @staticmethod
    def DONE_BUILD_FAILURE(library, revision):
        return """
It looks like we experienced one or more build failures when trying to apply this
update. You will need to apply this update manually; you can replicate the patch
locally with `%s`.  I'm going to abandon the Phabricator patch and
let you submit a new one.

If the build failure wasn't caused by a library change, and was instead caused by
something structural in the build system please let my maintainers know in
Slack:#secinf.

I do my best to automatically add new files to the build, but some moz.build files
are complicated and you may need to fix them manually.
""" % CommentTemplates.VENDOR_COMMAND(library, revision)

    @staticmethod
    def DONE_CLASSIFIED_FAILURE(prefix, library, revision):
        return prefix + "\n" + """
These failures may mean that the library update succeeded; you'll need to review
them yourself and decide. If there are lint failures, you will need to fix them in
a follow-up patch. (Or ignore the patch I made, and recreate it yourself with
`%s`.)

In either event, I have done all I can, so you will need to take it from here.
When reviewing, please note that this is external code, which needs a full and
careful inspection - *not* a rubberstamp.
""" % CommentTemplates.VENDOR_COMMAND(library, revision)

    @staticmethod
    def DONE_UNCLASSIFIED_FAILURE(prefix, library, revision):
        return prefix + "\n" + """
These failures could mean that the library update changed something and caused
tests to fail. You'll need to review them yourself and decide where to go from here.

In either event, I have done all I can and you will need to take it from here. If you
don't want to land my patch, you can replicate it locally for editing with
`%s`

When reviewing, please note that this is external code, which needs a full and
careful inspection - *not* a rubberstamp.
""" % CommentTemplates.VENDOR_COMMAND(library, revision)

    @staticmethod
    def DONE_ALL_SUCCESS(ready_to_land=True):
        if ready_to_land:
            passing = "Anyway, I've done all I can, so I'm passing to you to review and land the patch."
        else:
            passing = ("Anyway, I've done all I can, so I'm passing to you to review the patch, but what's on\n"
                       "Phabricator isn't ready to land as it is; see below.")
        return """
All the jobs in the try run succeeded. Like literally all of them, there weren't
even any intermittents. That is pretty surprising to me, so maybe you should double
check to make sure I didn't misinterpret things and that the correct tests ran...

%s
When reviewing, please note that this is external code, which needs a full and
careful inspection - *not* a rubberstamp.
""" % passing

    @staticmethod
    def NOTE_NOT_ALL_SUBMITTED(missing):
        # missing is the purposes of the commits that aren't on Phabricator: the first
        # was too large to submit, and the ones after it weren't tried
        def the(purposes):
            purposes = ["the " + p for p in purposes]
            return purposes[0] if len(purposes) == 1 else ", ".join(purposes[:-1]) + " and " + purposes[-1]
        s = "Not all of this update's commits are on Phabricator: %s was too large to submit" % the(missing[:1])
        if len(missing) > 1:
            s += ", so neither it nor the %s after it (%s) %s submitted" % (
                "commit" if len(missing) == 2 else "commits", the(missing[1:]), "was" if len(missing) == 2 else "were")
        s += (". The try run tested every commit, so submit %s too (`moz-phab submit --less-context` sends less of each "
              "file), and land them all together." % ("it" if len(missing) == 1 else "them"))
        return s

    @staticmethod
    def JOB_NOTES(notes):
        # What the bug was told earlier in the job, for the comment that ends it
        if not notes:
            return ""
        s = "\nAlso, from earlier in this update:\n\n"
        for n in notes:
            s += "- %s\n" % n.note
        return s

    @staticmethod
    def COULD_NOT_VENDOR(library, revision, errormessage):
        s = "`%s` failed" % CommentTemplates.VENDOR_COMMAND(library, revision)
        if errormessage:
            s += " with the following message:\n\n"
            for line in errormessage.split("\n"):
                s += "> " + line + "\n"
        return s

    @staticmethod
    def TRY_CLOSED(reason, try_command):
        return """
I couldn't push a try run for this update because try is closed (%s).

I'm still submitting it to Phabricator, but I won't push a try run for it
myself. Once try reopens, you can apply the patch from Phabricator and push
the try run I would have, with:

    %s
""" % (reason, try_command)

    @staticmethod
    def COULD_NOT_SUBMIT_DIFF_TOO_LARGE(library, revision, errormessage, submitted=(), awaiting_try=False):
        s = "I couldn't submit this update to Phabricator, because it's too large. %s\n\n" % errormessage
        if submitted:
            s += "I did submit the commits before the one that was too large: %s.\n\n" % ", ".join("D%s" % r for r in submitted)
        s += ("You'll need to submit the rest yourself. You can recreate my patch locally with `%s`, "
              "and `moz-phab submit --less-context` sends less of each file.\n\n" % CommentTemplates.VENDOR_COMMAND(library, revision))
        if awaiting_try:
            s += "I'll still report the results of the try run here."
        else:
            s += "Updatebot will be unable to do anything more for this library version."
        return s

    @staticmethod
    def COULD_NOT_GENERAL_ERROR(action, errormessage=None):
        s = "Updatebot encountered an error while trying to %s" % action
        if errormessage:
            s += " with the following message:\n\n"
            for line in errormessage.split("\n"):
                s += "> " + line + "\n"
        s += "\nUpdatebot will be unable to do anything more for this library version."
        return s

    @staticmethod
    def COULD_NOT_GENERAL_ERROR_WITH_AI(action, initialerrormessage=None, ai_outcome=None, ai_details=None):
        s = "Updatebot encountered an error while trying to %s" % action
        if initialerrormessage:
            s += " with the following message:\n\n"
            for line in initialerrormessage.split("\n"):
                s += "> " + line + "\n"
        s += "\nAfter getting this error, Updatebot asked its AI assistant to help"
        if ai_outcome:
            s += ", which reported an outcome of '%s'." % ai_outcome
        else:
            s += ", which seemingly failed with no outcome at all."
        if ai_details:
            s += "\n\n"
            for line in ai_details.split("\n"):
                s += "> " + line + "\n"
        s += "\nUpdatebot will be unable to do anything more for this library version."
        return s

    @staticmethod
    def AI_DIDNT_COMMIT(action, ai_outcome, ai_details=None):
        s = "Updatebot asked its AI assistant to help %s. It reported an outcome of '%s', but it didn't make exactly one commit with its fix, so there was nothing for Updatebot to use." % (action, ai_outcome)
        if ai_details:
            s += "\n\n"
            for line in ai_details.split("\n"):
                s += "> " + line + "\n"
        s += "\nUpdatebot will be unable to do anything more for this library version."
        return s

    @staticmethod
    def AI_RESOLVED_PATCH_CONFLICTS(outcome, details):
        explanations = {
            "trivial success": "This means the patches were updated in a straightforward way and should be reliable.",
            "uncertain success": "This means resolving the conflicts required non-trivial judgement and the result should be reviewed carefully.",
        }
        s = "Updatebot's AI assistant resolved conflicts while applying the local patches and reported an outcome of '%s'.\n\n" % outcome
        explanation = explanations.get(outcome)
        if explanation:
            s += explanation + "\n\n"
        if details:
            for line in details.split("\n"):
                s += "> " + line + "\n"
        return s

    @staticmethod
    def COULD_NOT_VENDOR_ALL_FILES(library, revision, errormessage):
        s = "`%s` reported an error editing moz.build files:\n" % CommentTemplates.VENDOR_COMMAND(library, revision)
        for line in errormessage.split("\n"):
            s += "> " + line + "\n"
        s += "\n"
        s += "We're going to continue processing the update; but we may fail "
        s += "because we couldn't handle these files.  If we _do_ succeed, you may "
        s += "want to add these files to the 'exclude' key in the moz.yaml file, so "
        s += "they are excluded from the source tree and ignored in the future."
        return s

    @staticmethod
    def MISSING_COMPONENT(library, filed_bug_id):
        return ("%s specifies the Bugzilla component '%s :: %s', which doesn't exist, so Updatebot "
                "filed bug %s in %s :: %s instead.\n\n"
                "Please update the bugzilla product and component in %s, and move bug %s to the right component.") % (
            library.yaml_path, library.bugzilla_product, library.bugzilla_component,
            filed_bug_id, FALLBACK_PRODUCT_COMPONENT[0], FALLBACK_PRODUCT_COMPONENT[1],
            library.yaml_path, filed_bug_id)

    @staticmethod
    def COMMENT_REJECTED(log_url):
        s = "Updatebot tried to post a comment here, but Bugzilla rejected it, probably because "
        s += "it quoted command output that Bugzilla's web filter considered suspicious. "
        if log_url:
            s += "The full message is in the Updatebot log: " + log_url
        else:
            s += "The full message is in the log of the Updatebot run that tried to post it."
        return s

    @staticmethod
    def TRY_RUN_SUBMITTED(revision):
        return "I've submitted a try run for this commit: https://treeherder.mozilla.org/jobs?repo=try&revision=" + revision

    @staticmethod
    def BUG_SUPERSEDED_BUT_COMMANDEERED(new_bug_id):
        return """
A newer version of this library is in Bug %s. Because someone has taken over the
Phabricator revision here, I'm leaving this bug open instead of closing it as a
duplicate of that one.
""" % new_bug_id

    @staticmethod
    def BUG_SUPERSEDED():
        return """
This bug is being closed because a newer revision of the library is available.
This bug will be marked as a duplicate of it (because although this bug is older, it is superseded by the newer one).
"""


def is_needinfo_exception(e):
    return 'is not currently accepting "needinfo" requests' in str(e)


def is_missing_component_exception(e):
    # fileBug raises Exception(<Bugzilla's JSON error>); code 51 is "object
    # does not exist", which also covers e.g. unknown users.
    j = e.args[0] if e.args else None
    return isinstance(j, dict) and j.get('code') == 51 and \
        'There is no component named' in j.get('message', '')


# Where a bug goes when the component in its moz.yaml doesn't exist, and where
# the follow-up bug asking for the moz.yaml to be fixed goes.
FALLBACK_PRODUCT_COMPONENT = ("Core", "General")
UPDATEBOT_PRODUCT_COMPONENT = ("Developer Infrastructure", "Mach Vendor & Updatebot")
UPDATEBOT_OWNER_BZ = "tom@mozilla.com"


class BugzillaProvider(BaseProvider, INeedsLoggingProvider):
    PROTECTED_LANDING_LINK_PREFIXES = (
        "https://hg.mozilla.org/integration/autoland/",
        "https://github.com/mozilla-firefox/firefox/commit/",
        "https://hg.mozilla.org/mozilla-central/",
    )

    def __init__(self, config):
        self.config = config
        assert 'apikey' in self.config, "apikey must be provided in the Bugzilla Configration"
        if 'url' not in self.config:
            if self.config['General']['env'] == "dev":
                self.config['url'] = "https://bugzilla-dev.allizom.org/rest/"
            elif self.config['General']['env'] == "prod":
                self.config['url'] = "https://bugzilla.mozilla.org/rest/"
            else:
                assert ('url' in self.config) or (self.config['General']['env'] in ["dev", "prod"]), "No bugzilla url provided, and unknown operating environment"

    @logEntryExit
    def file_bug(self, library, summary, description, cc_list, needinfo=None, see_also=None, depends_on=None, blocks=None, moco_confidential=False):
        if len(description) > 65535:
            self.logger.log("New bug description is too long: %s characters; truncating." % (len(description)), level=LogLevel.Warning)
            suffix = "\n\nOops - the above comment was too long. I was unable to shrink it nicely, so I had to truncate it to fit Bugzilla's limits."
            description = description[0:65533 - len(suffix)] + suffix

        try:
            bugID = self._file_bug(library.bugzilla_product, library.bugzilla_component,
                                   summary, description, cc_list, needinfo, see_also, depends_on, blocks, moco_confidential)
        except Exception as e:
            if not is_missing_component_exception(e):
                raise e
            self.logger.log("The component %s :: %s from %s doesn't exist; filing in %s :: %s instead." % (
                library.bugzilla_product, library.bugzilla_component, library.yaml_path,
                FALLBACK_PRODUCT_COMPONENT[0], FALLBACK_PRODUCT_COMPONENT[1]), level=LogLevel.Warning)
            bugID = self._file_bug(FALLBACK_PRODUCT_COMPONENT[0], FALLBACK_PRODUCT_COMPONENT[1],
                                   summary, description, cc_list, needinfo, see_also, depends_on, blocks, moco_confidential)
            self._file_missing_component_bug(library, bugID)

        self.logger.log("Filed Bug with ID", bugID, level=LogLevel.Info)
        return bugID

    def _file_bug(self, product, component, summary, description, cc_list, needinfo, see_also, depends_on, blocks, moco_confidential, mark_affected=True):
        try:
            return fileBug(self.config['url'], self.config['apikey'], self.config['General']['ff-version'],
                           product, component, summary, description, cc_list, needinfo, see_also, depends_on, blocks, moco_confidential,
                           mark_affected=mark_affected)
        except Exception as e:
            if is_needinfo_exception(e):
                self.logger.log("Developer is not accepting needinfos, trying again without...", level=LogLevel.Info)
                return self._file_bug(product, component, summary, description, cc_list, None, see_also, depends_on, blocks, moco_confidential, mark_affected)
            raise e

    def _file_missing_component_bug(self, library, filed_bug_id):
        needinfo = [UPDATEBOT_OWNER_BZ]
        if library.maintainer_bz and library.maintainer_bz != UPDATEBOT_OWNER_BZ:
            needinfo.append(library.maintainer_bz)
        try:
            bugID = self._file_bug(UPDATEBOT_PRODUCT_COMPONENT[0], UPDATEBOT_PRODUCT_COMPONENT[1],
                                   "Update the Bugzilla component in %s" % library.yaml_path,
                                   CommentTemplates.MISSING_COMPONENT(library, filed_bug_id),
                                   [], needinfo, None, None, filed_bug_id, False, mark_affected=False)
            self.logger.log("Filed Bug %s about the missing component, blocking bug %s" % (bugID, filed_bug_id), level=LogLevel.Info)
        except Exception as e:
            # The library's bug is already filed; don't lose track of it over this.
            self.logger.log("Could not file a bug about the missing component in %s: %s" % (library.yaml_path, e), level=LogLevel.Error)

    @logEntryExit
    def comment_on_bug(self, bug_id, comment, needinfo=None, assignee=None, _is_fallback=False):
        if len(comment) > 65535:
            self.logger.log("Comment on Bug %s is too long: %s characters; truncating." % (bug_id, len(comment)), level=LogLevel.Warning)
            suffix = "\n\nOops - the above comment was too long. I was unable to shrink it nicely, so I had to truncate it to fit Bugzilla's limits."
            comment = comment[0:65534 - len(suffix)] + suffix

        try:
            commentOnBug(
                self.config['url'], self.config['apikey'], bug_id, comment, needinfo=needinfo, assignee=assignee)
        except CommentRejectedError:
            if _is_fallback:
                raise
            self.logger.log("Bugzilla rejected the comment on Bug %s; posting a short replacement instead. The rejected comment was:\n%s" % (bug_id, comment), level=LogLevel.Warning)
            self.comment_on_bug(bug_id, CommentTemplates.COMMENT_REJECTED(task_log_url()), needinfo, assignee, _is_fallback=True)
            return
        except Exception as e:
            if is_needinfo_exception(e):
                self.logger.log("Developer is not accepting needinfos, trying again without...", level=LogLevel.Info)
                self.comment_on_bug(bug_id, comment, None, assignee, _is_fallback=_is_fallback)
            else:
                raise e

        self.logger.log("Filed Comment on Bug %s" % (bug_id), level=LogLevel.Info)

    @logEntryExit
    def wontfix_bug(self, bug_id, comment):
        closeBug(self.config['url'], self.config['apikey'], bug_id, 'WONTFIX', comment)

    @logEntryExit
    def dupe_bug(self, bug_id, comment, dup_id):
        closeBug(self.config['url'], self.config['apikey'], bug_id, 'DUPLICATE', comment, dup_id=dup_id)

    @logEntryExit
    def bug_has_landing_link(self, bug_id):
        bug_comments = getBugComments(self.config['url'], bug_id)
        return any(any(prefix in c for prefix in self.PROTECTED_LANDING_LINK_PREFIXES) for c in bug_comments)

    @logEntryExit
    def find_open_bugs_info(self, bug_ids):
        filtered_ids = [b for b in bug_ids if b > 0]
        if len(filtered_ids) > 0:
            return openBugsMetadata(self.config['url'], filtered_ids)
        return []

    @logEntryExit
    def mark_ff_version_affected(self, bug_id, ff_version, affected=True):
        return markFFVersionAffected(self.config['url'], self.config['apikey'], bug_id, ff_version, affected)
