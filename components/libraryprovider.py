#!/usr/bin/env python3

# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.

import os
import yaml
import functools

from components.logging import LogLevel
from components.providerbase import BaseProvider, INeedsCommandProvider, INeedsLoggingProvider


# Library metadata from moz.yaml files that we care about and example values
# NOTE: yaml_path is provided at import and may change based on the gecko-path
#       given in the localconfig
# NOTE: this format mirrors the moz.yaml schema defined at
#       https://searchfox.org/mozilla-central/source/python/mozbuild/mozbuild/vendor/moz_yaml.py

# 'bugzilla': {
#     'product': 'Core',
#     'component': 'ImageLib'
# },
# 'origin': {
#     'name': 'dav1d'
# },
# 'updatebot': {
#     'maintainer-bz': 'nobody@mozilla.com',
#     'maintainer-phab': 'nobody',
#     'tasks': [
#         { 'type': 'vendoring',
#           ' enabled': True,
#         }
#     ]
# },
# 'yaml_path': '/Users/nobody/mozilla-central/media/libdav1d/moz.yaml'

def stage(name, patches=None, title=None):
    return {'name': name, 'patches': list(patches or []), 'title': title}


def parse_stages(vendoring):
    """
    The vendoring stages of a moz.yaml's vendoring section, in order, as
    {'name', 'patches', 'title'} dicts, where 'patches' is the patch files the stage
    applies. Returns (stages, uses_stages).

    moz.yaml files describe an update as `stages` now (see mozbuild's moz_yaml.py).
    Until every moz.yaml in the tree uses them, the old format, a vendoring step and
    then the `patches`, is read as the stages it amounts to, and uses_stages is
    False, because `./mach vendor` runs it with --patch-mode rather than --stage.
    """
    if 'stages' in vendoring or 'skip-steps' in vendoring:
        if 'stages' in vendoring:
            raw = vendoring['stages']
        elif 'fetch' in vendoring['skip-steps']:
            raw = []
        else:
            raw = [{'name': 'fetch'}]
        stages = []
        for s in raw:
            patches = list(s.get('patches', []))
            for action in s.get('actions', []):
                if action.get('action') == 'apply-patches':
                    patches += action.get('patches', [])
            stages.append(stage(s['name'], patches, s.get('title')))
        return stages, True

    stages = [stage('fetch')]
    if vendoring.get('patches'):
        stages.append(stage('patches', vendoring['patches']))
    return stages, False


class Library:
    def __init__(self, dict):
        self.name = dict['name']
        self.bugzilla_product = dict['bugzilla_product']
        self.bugzilla_component = dict['bugzilla_component']
        self.revision = dict['revision']
        self.repo_url = dict['repo_url']
        if dict.get('stages') is not None:
            self.stages = dict['stages']
            self.uses_stages = dict.get('uses_stages', True)
        else:
            # The old format: a vendoring step, then the patches if there are any
            self.stages = [stage('fetch')] + ([stage('patches', ['*'])] if dict['has_patches'] else [])
            self.uses_stages = False
        self.flavor = dict['flavor']
        self.maintainer_bz = dict['maintainer_bz']
        self.maintainer_phab = dict['maintainer_phab']
        self.try_preset = dict.get('try_preset', None)
        self.fuzzy_query = dict.get('fuzzy_query', None)
        self.fuzzy_paths = dict.get('fuzzy_paths', None)
        self.artifact_build = dict.get('artifact_build', False)
        # Relative to the vendor directory, as in moz.yaml
        self.license_file = dict.get('license_file') or None
        self.yaml_path = dict['yaml_path']
        # Paths are relative to the root of the gecko checkout, like yaml_path
        self.vendor_directory = dict.get('vendor_directory') or os.path.dirname(self.yaml_path)
        self.generated = [os.path.join(self.vendor_directory, g) for g in dict.get('generated', [])]
        self.tasks = []
        self.should_show_commit_details = self.name != 'irregexp' and self.flavor != 'individual-files'

        for t in dict['tasks']:
            self.tasks.append(Task(t))

    @property
    def has_patches(self):
        # Whether any stage applies patches
        return any(s['patches'] for s in self.stages)

    def __eq__(self, other):
        if not isinstance(other, Library):
            print("not a library")
            return False

        for prop in dir(self):
            if not prop.startswith("__") and prop != "id":
                try:
                    if type(getattr(self, prop)) == str and getattr(other, prop) != getattr(self, prop):
                        print("Library differing element:", self.name, prop, type(getattr(other, prop)), getattr(other, prop), type(getattr(self, prop)), getattr(self, prop))
                        return False
                except AttributeError:
                    print(prop, "attributeerror")
                    return False

        return True

    def pretty_str(self):
        components = (self.name,
                      self.bugzilla_product,
                      self.bugzilla_component,
                      self.revision,
                      self.repo_url,
                      self.has_patches,
                      self.flavor,
                      self.maintainer_bz,
                      self.maintainer_phab,
                      self.try_preset,
                      self.fuzzy_query,
                      self.fuzzy_paths,
                      self.artifact_build,
                      self.yaml_path)
        return "{{" + (" %s " * len(components) % components) + "}}"

    def __repr__(self):
        return self.pretty_str()[:-2] + str(self.tasks) + " }}"


class Task:
    def __init__(self, dict):
        self.type = dict['type']
        self.enabled = dict['enabled']
        self.branch = dict['branch']
        self.cc = dict['cc']
        self.needinfo = dict['needinfo']
        self.frequency = dict['frequency']
        self.platform = dict['platform']
        self.blocking = dict['blocking']
        # Each option named in the moz.yaml is stored as a key set to True.
        self.options = {option: True for option in dict['options']}

        if self.type == 'commit-alert':
            self.filter = dict['filter']
            self.source_extensions = dict['source-extensions']
        else:
            self.filter = None
            self.source_extensions = None

    def __eq__(self, other):
        if not isinstance(other, Task):
            print("not a task")
            return False

        for prop in dir(self):
            if not prop.startswith("__") and prop != "id":
                try:
                    if getattr(other, prop) != getattr(self, prop):
                        print("Task differing element:", prop, type(getattr(other, prop)), getattr(other, prop), type(getattr(self, prop)), getattr(self, prop))
                        return False
                except AttributeError:
                    print(prop, "attributeerror")
                    return False

        return True

    def __repr__(self):
        components = (self.type,
                      self.enabled,
                      self.branch,
                      self.cc,
                      self.needinfo,
                      self.frequency,
                      self.platform,
                      self.blocking,
                      self.filter,
                      self.source_extensions)

        return "{" + ("%s " * len(components) % components) + "}"


def get_sub_key_or_none(key, subkey, dict, yaml_path):
    if key in dict and subkey in dict[key]:
        return dict[key][subkey]
    return None


def get_sub_key_or_raise(key, subkey, dict, yaml_path):
    ret = get_sub_key_or_none(key, subkey, dict, yaml_path)
    if ret is None:
        raise AttributeError('library imported from {0} is missing {1}: {2} field'.format(yaml_path, key, subkey))
    return ret


def get_key_or_default(key, dict, default):
    return dict[key] if key in dict else default


class LibraryProvider(BaseProvider, INeedsCommandProvider, INeedsLoggingProvider):
    def __init__(self, config):
        self._libraries = None

    def get_libraries(self, gecko_path):
        if self._libraries is None:
            libraries = []
            command = ["find", gecko_path, "-type", "f", "-name", "moz.yaml"]
            mozilla_central_yamls = self.run(command).stdout

            mozilla_central_yamls = mozilla_central_yamls.strip().split("\n")
            for file in mozilla_central_yamls:
                file = file.strip()
                if not file:
                    continue
                with open(file, "r") as mozyaml:
                    self.logger.log("Processing", file, level=LogLevel.Info)
                    # Only return libraries that have enabled tasks
                    new_library_obj = LibraryProvider.validate_library(mozyaml.read(), file.replace(gecko_path + os.path.sep, ""))
                    if new_library_obj.tasks:
                        self.logger.log("%s had %s Updatebot tasks" % (file, len(new_library_obj.tasks)), level=LogLevel.Info)
                        libraries.append(new_library_obj)

            self._libraries = libraries

        return self._libraries

    def reload_stages(self, gecko_path, library):
        library.stages, library.uses_stages = self.read_stages(gecko_path, library)

    def read_stages(self, gecko_path, library):
        # Re-read the moz.yaml rather than trusting library.stages, which reflects
        # the file as it was when the run started (the AI conflict resolver may
        # since have changed the patches, or removed a stage's last one).
        contents = self._read_moz_yaml(gecko_path, library)
        # A moz.yaml without a vendoring section is broken, not patch-free.
        if not isinstance(contents, dict) or not isinstance(contents.get('vendoring'), dict):
            raise Exception("%s has no vendoring section" % library.yaml_path)
        return parse_stages(contents['vendoring'])

    def read_completed_stages(self, gecko_path, library, index):
        # What the moz.yaml says about the stages before index, which have run: its
        # vendoring section without the stages from index on
        if index == 0:
            return None
        vendoring = self._read_moz_yaml(gecko_path, library)['vendoring']
        if 'stages' in vendoring:
            return dict(vendoring, stages=vendoring['stages'][:index])
        # The old format, where only the patches stage comes after the fetch
        return {k: v for k, v in vendoring.items() if k not in ('patches', 'post-patch-actions')}

    def read_revision(self, gecko_path, library):
        # The revision the moz.yaml records, as it is now
        return self._read_moz_yaml(gecko_path, library)['origin']['revision']

    def _read_moz_yaml(self, gecko_path, library):
        with open(os.path.join(gecko_path, library.yaml_path), "r") as mozyaml:
            return yaml.load(mozyaml.read(), Loader=yaml.BaseLoader)

    @staticmethod
    def validate_library(yaml_contents, yaml_path):
        library = yaml.load(yaml_contents, Loader=yaml.BaseLoader)

        validated_library = {
            'name': '',
            'bugzilla_product': '',
            'bugzilla_component': '',
            'revision': None,
            'repo_url': '',
            'has_patches': False,
            'stages': None,
            'uses_stages': False,
            'flavor': '',
            'maintainer_bz': '',
            'maintainer_phab': '',
            'try_preset': '',
            'fuzzy_query': '',
            'fuzzy_paths': [],
            'artifact_build': False,
            'license_file': '',
            'tasks': [],
            'yaml_path': '',
            'vendor_directory': '',
            'generated': []
        }

        get_or_none = functools.partial(get_sub_key_or_none, dict=library, yaml_path=yaml_path)
        get_or_raise = functools.partial(get_sub_key_or_raise, dict=library, yaml_path=yaml_path)

        # We assign this ourselves at import, so no need to check it
        validated_library['yaml_path'] = yaml_path

        validated_library['name'] = get_or_raise('origin', 'name')
        validated_library['bugzilla_product'] = get_or_raise('bugzilla', 'product')
        validated_library['bugzilla_component'] = get_or_raise('bugzilla', 'component')

        # Attempt to get the revision (not required by moz.yaml) if present
        if 'origin' in library and 'revision' in library['origin']:
            validated_library['revision'] = library['origin']['revision']
        else:
            validated_library['revision'] = None

        if 'origin' in library and 'license-file' in library['origin']:
            validated_library['license_file'] = library['origin']['license-file']

        # Attempt to get the repository url (not required by moz.yaml) if present
        if 'vendoring' in library and 'url' in library['vendoring']:
            validated_library['repo_url'] = library['vendoring']['url']
        else:
            validated_library['repo_url'] = None

        if 'vendoring' in library:
            validated_library['stages'], validated_library['uses_stages'] = parse_stages(library['vendoring'])

        if 'vendoring' in library:
            validated_library['vendor_directory'] = library['vendoring'].get('vendor-directory', '')
            validated_library['generated'] = library['vendoring'].get('generated', [])

        if 'vendoring' in library and 'flavor' in library['vendoring']:
            validated_library['flavor'] = library['vendoring']['flavor']
        else:
            validated_library['flavor'] = 'regular'

        # Updatebot keys aren't required by the schema, so if we don't have them
        # then we just leave it set to disabled
        if 'updatebot' in library:
            validated_library['maintainer_bz'] = get_or_raise('updatebot', 'maintainer-bz')
            validated_library['maintainer_phab'] = get_or_raise('updatebot', 'maintainer-phab')
            validated_library['try_preset'] = get_or_none('updatebot', 'try-preset')
            validated_library['fuzzy_query'] = get_or_none('updatebot', 'fuzzy-query')
            validated_library['fuzzy_paths'] = get_or_none('updatebot', 'fuzzy-paths')
            validated_library['artifact_build'] = str(get_or_none('updatebot', 'artifact-build')).lower() == 'true'

            if 'tasks' in library['updatebot']:
                for t in library['updatebot']['tasks']:
                    validated_task = LibraryProvider.validate_task(t, library['origin']['name'])

                    # Updatebot only runs on Linux; tasks for other platforms are ignored
                    if validated_task['enabled'] and validated_task['platform'] == 'linux':
                        validated_library['tasks'].append(validated_task)

        if validated_library['tasks']:
            if not validated_library['repo_url']:
                raise Exception("If a library has Updatebot Tasks, then it must specify an upstream repository url")
            if not validated_library['revision']:
                raise Exception("If a library has Updatebot Tasks, then it must specify a current revision")
        return Library(validated_library)

    @staticmethod
    def validate_task(task_dict, library_name):
        validated_task = {
            'type': '',
            'enabled': True,
            'branch': '',
            'cc': '',
            'needinfo': '',
            'frequency': '',
            'platform': '',
            'blocking': ''
        }

        if 'type' not in task_dict:
            raise AttributeError('library {0} task is missing type field'.format(library_name))
        if task_dict['type'] not in ['vendoring', 'commit-alert']:
            raise AttributeError('library {0} task has an invalid type field {1}'.format(library_name, task_dict['type']))

        validated_task['type'] = task_dict['type']

        validated_task['enabled'] = str(get_key_or_default('enabled', task_dict, 'True')).lower() == 'true'
        validated_task['branch'] = get_key_or_default('branch', task_dict, None)
        validated_task['platform'] = get_key_or_default('platform', task_dict, 'linux').lower()
        validated_task['cc'] = get_key_or_default('cc', task_dict, [])
        validated_task['needinfo'] = get_key_or_default('needinfo', task_dict, [])
        validated_task['frequency'] = get_key_or_default('frequency', task_dict, 'every')
        validated_task['blocking'] = get_key_or_default('blocking', task_dict, None)
        validated_task['options'] = get_key_or_default('options', task_dict, [])

        if validated_task['platform'] not in ('windows', 'linux'):
            raise AttributeError('library {0} task has an invalid value for a platform: {1}'.format(library_name, validated_task['platform']))

        if task_dict['type'] == 'commit-alert':
            validated_task['filter'] = get_key_or_default('filter', task_dict, 'none')
            validated_task['source-extensions'] = get_key_or_default('source-extensions', task_dict, None)
        else:
            if 'filter' in task_dict:
                raise AttributeError('library {0} task has a value for filter when type != commit-alert'.format(library_name))
            if 'source-extensions' in task_dict:
                raise AttributeError('library {0} task has a value for source-extensions when type != commit-alert'.format(library_name))

        return validated_task
