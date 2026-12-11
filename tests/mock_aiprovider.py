#!/usr/bin/env python3

# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.

import sys
sys.path.append(".")
sys.path.append("..")

from components.providerbase import BaseProvider, INeedsLoggingProvider
from components.logging import LogLevel


class MockAIProvider(BaseProvider, INeedsLoggingProvider):
    """
    A stand-in for AIProvider used by the functionality tests. It never shells
    out to a real AI CLI; instead resolve_patch_conflicts returns a result
    driven by the provider's config, as does fix_script_failure:

      'ai_outcome':  the 'outcome' value to report ('trivial success',
                     'uncertain success', 'failure'), or None to simulate the
                     AI producing no parseable result (reported as 'failure').
      'ai_details':  the list of detail strings to report.
      'ai_fix':      optional; called with the checkout's path and the commit
                     message to use, to do what the AI would (fix the patches
                     and commit them).

    It also records how many times it was asked to fix something, and what, so
    tests can assert whether the AI path was taken.
    """

    def __init__(self, config):
        self.ai_outcome = config.get('ai_outcome', 'failure')
        self.ai_details = config.get('ai_details', [])
        # Called with the gecko path to act out the AI's fix: editing and committing
        # the patches, as the real one does
        self.ai_fix = config.get('ai_fix')
        self.resolve_call_count = 0
        self.resolve_calls = []

    def resolve_patch_conflicts(self, library, stage, stage_command, commit_message, cwd=None, job_id=None):
        return _fix(self, 'patches', library, stage, stage_command, commit_message, cwd)

    def fix_script_failure(self, library, stage, stage_command, commit_message, cwd=None, job_id=None):
        return _fix(self, 'script', library, stage, stage_command, commit_message, cwd)


def _fix(ai, kind, library, stage, stage_command, commit_message, cwd):
    # Outside the class, which may only have the real AIProvider's methods
    ai.resolve_call_count += 1
    ai.resolve_calls.append({'kind': kind, 'stage_name': stage['name'], 'stage_command': " ".join(stage_command), 'commit_message': commit_message})
    ai.logger.log("MockAIProvider asked to fix the %s of %s (outcome=%s)" % (
        kind, library.yaml_path, ai.ai_outcome), level=LogLevel.Info)
    if ai.ai_fix:
        ai.ai_fix(cwd, commit_message)
    if ai.ai_outcome is None:
        return ("failure", "")
    return (ai.ai_outcome, "\n".join(ai.ai_details))
