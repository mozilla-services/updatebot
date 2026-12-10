#!/usr/bin/env python3

# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.

import os
import json
import shutil
import tempfile

from components.utilities import load_prompt
from components.logging import logEntryExit, LogLevel
from components.providerbase import BaseProvider, INeedsCommandProvider, INeedsLoggingProvider


CONFLICT_RESOLUTION_RESULT_FILE = "conflict_resolution_result.json"
SCRIPT_FIX_RESULT_FILE = "script_fix_result.json"


class AIResult:
    def __init__(self, success, text, session_id=None):
        self.success = success
        self.text = text
        self.session_id = session_id


class AIProvider(BaseProvider, INeedsCommandProvider, INeedsLoggingProvider):
    """
    Invokes an AI coding agent headlessly to perform a task described by a
    prompt, and returns its result. Currently backed by the Claude Code CLI
    (`claude -p`).

    The prompt and system prompt are written to files rather than passed on the
    command line, so we never hit command-line length limits: the prompt is fed
    on stdin (claude reads the prompt from stdin when given no positional
    prompt) and the system prompt is passed with --append-system-prompt-file.
    """

    def __init__(self, config):
        self.model = config.get('model', 'claude-opus-4-8')
        self.max_turns = config.get('max-turns', 300)
        self.timeout = config.get('timeout', 60 * 60)
        # API key for the AI CLI, supplied through the config dictionary (like
        # the Database password and Bugzilla apikey). Passed to the CLI via the
        # environment variable it expects rather than on the command line.
        self.apikey = config.get('apikey', None)
        # For debugging: a directory into which each invocation's prompt, system
        # prompt, and the CLI's raw stdout/stderr are written. None disables it.
        self.debug_output_dir = config.get('debug-output-dir', None)
        self._invocation_count = 0
        # A label (library + job id) folded into debug filenames, set per call.
        self._debug_label = ""

    @logEntryExit
    def _run_prompt(self, prompt, system_prompt=None, cwd=None):
        tmpdir = tempfile.mkdtemp(prefix="updatebot-claude-")
        try:
            prompt_path = os.path.join(tmpdir, "prompt.txt")
            with open(prompt_path, "w") as f:
                f.write(prompt)

            args = ["claude", "-p",
                    "--output-format", "json",
                    "--permission-mode", "bypassPermissions",
                    "--model", self.model,
                    "--max-turns", str(self.max_turns)]

            if system_prompt:
                system_path = os.path.join(tmpdir, "system_prompt.txt")
                with open(system_path, "w") as f:
                    f.write(system_prompt)
                args += ["--append-system-prompt-file", system_path]

            env = {"ANTHROPIC_API_KEY": self.apikey} if self.apikey else None

            # claude returns is_error (and a non-zero exit) on failure but still
            # prints the JSON result we want to read, so don't let run() raise.
            ret = self.run(args, shell=False, clean_return=False, cwd=cwd,
                           stdin_path=prompt_path, timeout=self.timeout, env=env)
            self._write_debug_output(prompt, system_prompt, ret)
            return self._parse_result(ret)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def _write_debug_output(self, prompt, system_prompt, ret):
        # When debug-output-dir is configured, dump everything about this
        # invocation so a live run can be inspected after the fact (the CLI
        # buffers its JSON until completion, so nothing is available mid-run).
        if not self.debug_output_dir:
            return
        self._invocation_count += 1
        n = self._invocation_count
        try:
            os.makedirs(self.debug_output_dir, exist_ok=True)

            label = ("_" + self._debug_label) if self._debug_label else ""

            def _write(suffix, contents):
                path = os.path.join(self.debug_output_dir, "claude_%03d%s_%s" % (n, label, suffix))
                mode = "wb" if isinstance(contents, bytes) else "w"
                with open(path, mode) as f:
                    f.write(contents if contents is not None else "")

            _write("prompt.txt", prompt)
            if system_prompt:
                _write("system_prompt.txt", system_prompt)
            _write("stdout.json", ret.stdout)
            _write("stderr.txt", getattr(ret, "stderr", None))
            self.logger.log("Wrote AI debug output to %s (invocation %d)" % (
                self.debug_output_dir, n), level=LogLevel.Info)
        except OSError as e:
            self.logger.log("Could not write AI debug output: %s" % e, level=LogLevel.Warning)

    def _parse_result(self, ret):
        stdout = ret.stdout
        try:
            data = json.loads(stdout)
        except ValueError:
            self.logger.log("The AI CLI did not return parseable JSON output.", level=LogLevel.Error)
            return AIResult(False, stdout)

        success = (ret.returncode == 0) and not data.get("is_error", True)
        return AIResult(success, data.get("result", ""), data.get("session_id"))

    @logEntryExit
    def resolve_patch_conflicts(self, library, stage, stage_command, commit_message, cwd=None, job_id=None):
        """
        Ask the AI to fix the patches of the library's stage, whose stage_command
        (a list) fails with a patch conflict. It works in the checkout (cwd),
        commits its fix with commit_message, and writes its verdict to
        CONFLICT_RESOLUTION_RESULT_FILE. Returns (outcome, details): outcome is
        'trivial success', 'uncertain success' or 'failure' (also when there's no
        verdict), and details its explanation, one line per item. job_id only
        labels debug output.
        """
        if library.uses_stages:
            patch_source = ("the `%s` stage in its `vendoring` `stages`, and the patch files that stage "
                            "applies: its `patches`, or the `patches` of its `apply-patches` actions" % stage['name'])
        else:
            patch_source = "the list of patches in its `vendoring` `patches`"
        instructions = load_prompt("conflict_resolution_details",
                                   moz_yaml_path=library.yaml_path,
                                   patch_fix_commit_message=commit_message,
                                   stage_name=stage['name'],
                                   stage_command=" ".join(stage_command),
                                   patch_source=patch_source)
        prompt = load_prompt("conflict_resolution", conflict_resolution_instructions=instructions)
        return self._fix_stage(library, prompt, CONFLICT_RESOLUTION_RESULT_FILE, cwd, job_id)

    @logEntryExit
    def fix_script_failure(self, library, stage, stage_command, commit_message, cwd=None, job_id=None):
        """
        Like resolve_patch_conflicts, for a stage_command that fails because one of
        the stage's run-script or run-command actions does. The verdict is written
        to SCRIPT_FIX_RESULT_FILE.
        """
        if library.uses_stages:
            script_source = ("the `%s` stage in its `vendoring` `stages`, and the `run-script` and "
                             "`run-command` actions that stage runs" % stage['name'])
        else:
            script_source = "the `run-script` and `run-command` actions in its `vendoring` `update-actions`"
        prompt = load_prompt("script_failure",
                             moz_yaml_path=library.yaml_path,
                             moz_yaml_dir=os.path.dirname(library.yaml_path),
                             fix_commit_message=commit_message,
                             stage_name=stage['name'],
                             stage_command=" ".join(stage_command),
                             script_source=script_source)
        return self._fix_stage(library, prompt, SCRIPT_FIX_RESULT_FILE, cwd, job_id)

    def _fix_stage(self, library, prompt, result_file, cwd, job_id):
        """Run the prompt, and read the (outcome, details) verdict it has the AI write to result_file."""
        self._debug_label = "%s_job%s" % (library.name, job_id if job_id is not None else "none")
        self._run_prompt(prompt, system_prompt=load_prompt("system"), cwd=cwd)

        result_path = os.path.join(cwd, result_file) if cwd else result_file
        try:
            with open(result_path) as f:
                resolution = json.load(f)
            os.remove(result_path)
        except (OSError, ValueError):
            self.logger.log("Could not read %s after asking the AI to fix the stage." % result_file, level=LogLevel.Warning)
            return ("failure", "")
        if not isinstance(resolution, dict):
            resolution = {}
        outcome = resolution.get("outcome")
        self.logger.log("AI outcome: %s" % outcome, level=LogLevel.Info)
        if outcome not in ("trivial success", "uncertain success", "failure"):
            self.logger.log("Treating the unrecognised outcome %r as a failure." % outcome, level=LogLevel.Warning)
            outcome = "failure"
        details = resolution.get("details")
        if not isinstance(details, list) or not all(isinstance(d, str) for d in details):
            details = []
        return (outcome, "\n".join(details))
