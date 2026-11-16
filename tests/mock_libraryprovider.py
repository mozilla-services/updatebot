#!/usr/bin/env python3

# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.

import sys
sys.path.append(".")
sys.path.append("..")

from components.providerbase import BaseProvider, INeedsCommandProvider, INeedsLoggingProvider
from components.libraryprovider import LibraryProvider, Library

from tests.mock_repository import test_repo_path_wrapper, default_test_repo


class MockLibraryProvider(BaseProvider, INeedsCommandProvider, INeedsLoggingProvider):
    def __init__(self, config):
        self.config = config

    def reload_stages(self, gecko_path, library):
        library.stages, library.uses_stages = self.read_stages(gecko_path, library)

    def read_stages(self, gecko_path, library):
        # Tests set 'patches_after_ai' to False to simulate the AI removing every
        # patch (and so the patches stage), or to 'broken' to simulate it leaving
        # the moz.yaml unreadable.
        if self.config.get('patches_after_ai') == 'broken':
            raise Exception("moz.yaml has no vendoring section")
        if self.config.get('patches_after_ai') is False:
            return [s for s in library.stages if not s['patches']], library.uses_stages
        return library.stages, library.uses_stages

    def read_completed_stages(self, gecko_path, library, index):
        # There's no moz.yaml, so compare what the stages were read as
        return library.stages[:index]

    def read_revision(self, gecko_path, library):
        # There's no moz.yaml, and the mocked AI doesn't change one
        return library.revision

    def get_libraries(self, gecko_path):
        return [
            Library({
                "name": "dav1d",
                "bugzilla_product": "Core",
                "bugzilla_component": "Audio/Video: Playback",
                "maintainer_phab": "dav1d",
                "maintainer_bz": "dav1d@mozilla.com",
                "revision": self.config.get('vendoring_revision_override', None),
                "repo_url": "https://example.invalid",
                "has_patches": False,
                "flavor": "regular",
                "tasks": [
                    LibraryProvider.validate_task({
                        "type": "vendoring",
                        "enabled": True
                    }, "n/a")
                ],
                "yaml_path": "mozilla-central/source/media/libdav1d/moz.yaml"
            }),
            Library({
                "name": "cubeb-query",
                "bugzilla_product": "Core",
                "bugzilla_component": "Audio/Video: cubeb",
                "maintainer_phab": "nobody",
                "maintainer_bz": "nobody@mozilla.com",
                "fuzzy_query": "media",
                "revision": self.config.get('vendoring_revision_override', None),
                "repo_url": "https://example.invalid",
                "has_patches": False,
                "flavor": "regular",
                "tasks": [
                    LibraryProvider.validate_task({
                        "type": "vendoring",
                        "enabled": True
                    }, "n/a")
                ],
                "yaml_path": "mozilla-central/source/media/cubeb-query/moz.yaml"
            }),
            Library({
                "name": "cubeb-preset",
                "bugzilla_product": "Core",
                "bugzilla_component": "Audio/Video: cubeb",
                "maintainer_phab": "nobody",
                "maintainer_bz": "nobody@mozilla.com",
                "try_preset": "sm-shell",
                "artifact_build": True,
                "revision": self.config.get('vendoring_revision_override', None),
                "repo_url": "https://example.invalid",
                "has_patches": False,
                "flavor": "regular",
                "tasks": [
                    LibraryProvider.validate_task({
                        "type": "vendoring",
                        "enabled": True
                    }, "n/a")
                ],
                "yaml_path": "mozilla-central/source/media/cubeb-preset/moz.yaml"
            }),
            Library({
                "name": "cubeb-path",
                "bugzilla_product": "Core",
                "bugzilla_component": "Audio/Video: cubeb",
                "maintainer_phab": "nobody",
                "maintainer_bz": "nobody@mozilla.com",
                "fuzzy_paths": ["media/"],
                "revision": self.config.get('vendoring_revision_override', None),
                "repo_url": "https://example.invalid",
                "has_patches": False,
                "flavor": "regular",
                "tasks": [
                    LibraryProvider.validate_task({
                        "type": "vendoring",
                        "enabled": True,
                        "blocking": 1234
                    }, "n/a")
                ],
                "yaml_path": "mozilla-central/source/media/cubeb-path/moz.yaml"
            }),
            Library({
                "name": "cube-2commits",
                "bugzilla_product": "Core",
                "bugzilla_component": "Audio/Video: cubeb",
                "maintainer_phab": "nobody",
                "maintainer_bz": "nobody@mozilla.com",
                "fuzzy_query": "media",
                "revision": self.config.get('vendoring_revision_override', None),
                "repo_url": "https://example.invalid",
                "has_patches": False,
                "flavor": "regular",
                "tasks": [
                    LibraryProvider.validate_task({
                        "type": "vendoring",
                        "enabled": True,
                        'frequency': '2 commits'
                    }, "n/a")
                ],
                "yaml_path": "mozilla-central/source/media/cubeb/moz.yaml"
            }),
            Library({
                "name": "aom",
                "bugzilla_product": "Core",
                "bugzilla_component": "Audio/Video: Playback",
                "maintainer_phab": "nobody",
                "maintainer_bz": "nobody@mozilla.com",
                "revision": self.config.get('commitalert_revision_override', lambda: None)(),
                "repo_url": test_repo_path_wrapper((self.config.get('commitalert_repo_override', None) or default_test_repo)()),
                "has_patches": False,
                "flavor": "regular",
                "tasks": [
                    LibraryProvider.validate_task({
                        "type": "commit-alert",
                        "enabled": True,
                        "branch": self.config.get('commitalert_branch_override', None)
                    }, "n/a")
                ],
                "yaml_path": "mozilla-central/source/media/libaom/moz.yaml"
            }),
            Library({
                "name": "aom",
                "bugzilla_product": "Core",
                "bugzilla_component": "Audio/Video: Playback",
                "maintainer_phab": "nobody",
                "maintainer_bz": "nobody@mozilla.com",
                "revision": self.config.get('commitalert_revision_override', lambda: None)(),
                "repo_url": test_repo_path_wrapper((self.config.get('commitalert_repo_override', None) or default_test_repo)()),
                "has_patches": False,
                "flavor": "regular",
                "tasks": [
                    LibraryProvider.validate_task({
                        "type": "commit-alert",
                        "enabled": True,
                        "branch": self.config.get('commitalert_branch_override', None)
                    }, "n/a")
                ],
                "yaml_path": "mozilla-central/source/media/libaom/moz.yaml"
            }),
            Library({
                'name': 'libpng',
                "revision": self.config.get('vendoring_revision_override', None),
                "repo_url": "https://example.invalid",
                "has_patches": True,
                "flavor": "regular",

                'bugzilla_product': 'Core',
                'bugzilla_component': 'ImageLib',
                'maintainer_bz': 'aosmond@mozilla.com',
                'maintainer_phab': 'aosmond',
                'tasks': [
                    LibraryProvider.validate_task({
                        'type': 'vendoring',
                        'enabled': True,
                    }, "n/a")
                ],
                'yaml_path': 'mozilla-central/source/media/libpng/moz.yaml'
            })]
