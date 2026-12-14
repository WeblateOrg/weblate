# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Test for notification hooks."""

from __future__ import annotations

import json
from abc import ABC, abstractmethod
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import patch
from urllib.parse import urlencode

from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import connection
from django.http import QueryDict
from django.test import SimpleTestCase
from django.test.utils import modify_settings, override_settings
from django.urls import reverse
from rest_framework.exceptions import ParseError

from weblate.addons.discovery import BranchDiscoveryAddon
from weblate.addons.events import (
    AddonActivityLogReason,
    AddonActivityLogStatus,
    AddonEvent,
)
from weblate.addons.models import (
    Addon,
    Event,
    branch_repository_scope,
    schedule_branch_create,
)
from weblate.addons.tasks import dispatch_branch_create
from weblate.addons.tests import NoOpAddon
from weblate.billing.models import Billing, Plan
from weblate.lang.models import Language
from weblate.trans.actions import ActionEvents
from weblate.trans.branch_discovery import (
    BranchDiscovery,
    already_translated_or_outgoing,
)
from weblate.trans.component_creation import build_branch_component
from weblate.trans.defines import COMPONENT_NAME_LENGTH
from weblate.trans.hooks.repository import validate_full_name
from weblate.trans.models import AutoComponentList, Component, ComponentList
from weblate.trans.tests.test_views import ReusableViewTestCase
from weblate.trans.tests.utils import allow_git_file_transport, create_test_addon
from weblate.trans.views.hooks import (
    HOOK_HANDLERS,
    HOOK_MAX_REPOSITORY_URLS,
    HookPayloadError,
    HookRequestSerializer,
    extract_payload,
    extract_request_data,
    get_hook_components,
    gitea_like_repo_variants,
    normalize_branch_ref,
    require_mapping,
)
from weblate.utils.data import data_path
from weblate.utils.tests.network import mock_dns
from weblate.vcs.base import RepositoryCommandError
from weblate.vcs.git import GitMergeRequestBase, GitRepository
from weblate.vcs.github import GitHubAppCredentials, GitHubInstallation
from weblate.vcs.tests.utils import sign_webhook_payload
from weblate.workspaces.models import Workspace

if TYPE_CHECKING:
    from django.test.client import _MonkeyPatchedWSGIResponse as ClientResponse

    from weblate.trans.views.hooks import (
        JSONDict,
    )

GITHUB_PAYLOAD = """
{
"before": "5aef35982fb2d34e9d9d4502f6ede1072793222d",
"repository": {
"url": "http://github.com/defunkt/github",
"name": "github",
"description": "You're looking at it.",
"watchers": 5,
"forks": 2,
"private": 1,
"owner": {
"email": "chris@ozmm.org",
"name": "defunkt"
}
},
"commits": [
{
"id": "41a212ee83ca127e3c8cf465891ab7216a705f59",
"url": "http://github.com/defunkt/github/commit/41a212ee83",
"author": {
"email": "chris@ozmm.org",
"name": "Chris Wanstrath"
},
"message": "okay i give in",
"timestamp": "2008-02-15T14:57:17-08:00",
"added": ["filepath.rb"]
},
{
"id": "de8251ff97ee194a289832576287d6f8ad74e3d0",
"url": "http://github.com/defunkt/github/commit/de8251ff97",
"author": {
"email": "chris@ozmm.org",
"name": "Chris Wanstrath"
},
"message": "update pricing a tad",
"timestamp": "2008-02-15T14:36:34-08:00"
}
],
"after": "de8251ff97ee194a289832576287d6f8ad74e3d0",
"ref": "refs/heads/main"
}
"""

GITHUB_NEW_PAYLOAD = """
{
"before": "5aef35982fb2d34e9d9d4502f6ede1072793222d",
"repository": {
"url": "http://github.com/defunkt/github",
"git_url": "git://github.com/defunkt/github.git",
"ssh_url": "git@github.com:defunkt/github.git",
"clone_url": "https://github.com/defunkt/github.git",
"svn_url": "https://github.com/defunkt/github",
"name": "github",
"description": "You're looking at it.",
"watchers": 5,
"forks": 2,
"private": 1,
"owner": {
"email": "chris@ozmm.org",
"name": "defunkt"
}
},
"commits": [
{
"id": "41a212ee83ca127e3c8cf465891ab7216a705f59",
"url": "http://github.com/defunkt/github/commit/41a212ee83",
"author": {
"email": "chris@ozmm.org",
"name": "Chris Wanstrath"
},
"message": "okay i give in",
"timestamp": "2008-02-15T14:57:17-08:00",
"added": ["filepath.rb"]
},
{
"id": "de8251ff97ee194a289832576287d6f8ad74e3d0",
"url": "http://github.com/defunkt/github/commit/de8251ff97",
"author": {
"email": "chris@ozmm.org",
"name": "Chris Wanstrath"
},
"message": "update pricing a tad",
"timestamp": "2008-02-15T14:36:34-08:00"
}
],
"after": "de8251ff97ee194a289832576287d6f8ad74e3d0",
"ref": "refs/heads/main"
}
"""

GITLAB_PAYLOAD = r"""
{
  "object_kind": "push",
  "event_name": "push",
  "before": "95790bf891e76fee5e1747ab589903a6a1f80f22",
  "after": "da1560886d4f094c3e6c9ef40349f7d38b5d27d7",
  "ref": "refs/heads/main",
  "ref_protected": true,
  "checkout_sha": "da1560886d4f094c3e6c9ef40349f7d38b5d27d7",
  "user_id": 4,
  "user_name": "John Smith",
  "user_username": "jsmith",
  "user_email": "john@example.com",
  "user_avatar": "https://s.gravatar.com/avatar/d4c74594d841139328695756648b6bd6?s=8://s.gravatar.com/avatar/d4c74594d841139328695756648b6bd6?s=80",
  "project_id": 15,
  "project":{
    "id": 15,
    "name":"Diaspora",
    "description":"",
    "web_url":"http://example.com/mike/diaspora",
    "avatar_url":null,
    "git_ssh_url":"git@example.com:mike/diaspora.git",
    "git_http_url":"http://example.com/mike/diaspora.git",
    "namespace":"Mike",
    "visibility_level":0,
    "path_with_namespace":"mike/diaspora",
    "default_branch":"main",
    "homepage":"http://example.com/mike/diaspora",
    "url":"git@example.com:mike/diaspora.git",
    "ssh_url":"git@example.com:mike/diaspora.git",
    "http_url":"http://example.com/mike/diaspora.git"
  },
  "repository":{
    "name": "Diaspora",
    "url": "git@example.com:mike/diaspora.git",
    "description": "",
    "homepage": "http://example.com/mike/diaspora",
    "git_http_url":"http://example.com/mike/diaspora.git",
    "git_ssh_url":"git@example.com:mike/diaspora.git",
    "visibility_level":0
  },
  "commits": [
    {
      "id": "b6568db1bc1dcd7f8b4d5a946b0b91f9dacd7327",
      "message": "Update Catalan translation to e38cb41.\n\nSee https://gitlab.com/gitlab-org/gitlab for more information",
      "title": "Update Catalan translation to e38cb41.",
      "timestamp": "2011-12-12T14:27:31+02:00",
      "url": "http://example.com/mike/diaspora/commit/b6568db1bc1dcd7f8b4d5a946b0b91f9dacd7327",
      "author": {
        "name": "Jordi Mallach",
        "email": "jordi@softcatala.org"
      },
      "added": ["CHANGELOG"],
      "modified": ["app/controller/application.rb"],
      "removed": []
    },
    {
      "id": "da1560886d4f094c3e6c9ef40349f7d38b5d27d7",
      "message": "fixed readme",
      "title": "fixed readme",
      "timestamp": "2012-01-03T23:36:29+02:00",
      "url": "http://example.com/mike/diaspora/commit/da1560886d4f094c3e6c9ef40349f7d38b5d27d7",
      "author": {
        "name": "GitLab dev user",
        "email": "gitlabdev@dv6700.(none)"
      },
      "added": ["CHANGELOG"],
      "modified": ["app/controller/application.rb"],
      "removed": []
    }
  ],
  "total_commits_count": 4
}
"""

BITBUCKET_PAYLOAD_GIT = """
{
    "canon_url": "https://bitbucket.org",
    "commits": [
        {
            "author": "marcus",
            "branch": "main",
            "files": [
                {
                    "file": "somefile.py",
                    "type": "modified"
                }
            ],
            "message": "Added some more things to somefile.py\\n",
            "node": "620ade18607a",
            "parents": [
                "702c70160afc"
            ],
            "raw_author": "Marcus Bertrand <marcus@somedomain.com>",
            "raw_node": "620ade18607ac42d872b568bb92acaa9a28620e9",
            "revision": null,
            "size": -1,
            "timestamp": "2012-05-30 05:58:56",
            "utctimestamp": "2012-05-30 03:58:56+00:00"
        }
    ],
    "repository": {
        "absolute_url": "/marcus/project-x/",
        "fork": false,
        "is_private": true,
        "name": "Project X",
        "owner": "marcus",
        "scm": "git",
        "slug": "project-x",
        "website": "https://atlassian.com/"
    },
    "user": "marcus"
}
"""


BITBUCKET_PAYLOAD_HG = """
{
    "canon_url": "https://bitbucket.org",
    "commits": [
        {
            "author": "marcus",
            "branch": "featureA",
            "files": [
                {
                    "file": "somefile.py",
                    "type": "modified"
                }
            ],
            "message": "Added some featureA things",
            "node": "d14d26a93fd2",
            "parents": [
                "1b458191f31a"
            ],
            "raw_author": "Marcus Bertrand <marcus@somedomain.com>",
            "raw_node": "d14d26a93fd28d3166fa81c0cd3b6f339bb95bfe",
            "revision": 3,
            "size": -1,
            "timestamp": "2012-05-30 06:07:03",
            "utctimestamp": "2012-05-30 04:07:03+00:00"
        }
    ],
    "repository": {
        "absolute_url": "/marcus/project-x/",
        "fork": false,
        "is_private": true,
        "name": "Project X",
        "owner": "marcus",
        "scm": "hg",
        "slug": "project-x",
        "website": ""
    },
    "user": "marcus"
}
"""


BITBUCKET_PAYLOAD_HG_NO_COMMIT = """
{
    "canon_url": "https://bitbucket.org",
    "commits": [],
    "repository": {
        "absolute_url": "/marcus/project-x/",
        "fork": false,
        "is_private": true,
        "name": "Project X",
        "owner": "marcus",
        "scm": "hg",
        "slug": "project-x",
        "website": ""
    },
    "user": "marcus"
}
"""

BITBUCKET_PAYLOAD_WEBHOOK = r"""
{
  "actor": {
    "username": "emmap1",
    "display_name": "Emma",
    "uuid": "{a54f16da-24e9-4d7f-a3a7-b1ba2cd98aa3}",
    "links": {
      "self": {
        "href": "https://api.bitbucket.org/api/2.0/users/emmap1"
      },
      "html": {
        "href": "https://api.bitbucket.org/emmap1"
      },
      "avatar": {
        "href": "https://bitbucket-api-assetroot/emmap1-avatar_avatar.png"
      }
    }
  },
  "repository": {
    "links": {
      "self": {
        "href": "https://api.bitbucket.org/api/2.0/repositories/bitbucket/bit"
      },
      "html": {
        "href": "https://api.bitbucket.org/bitbucket/bitbucket"
      },
      "avatar": {
        "href": "https://api-staging-assetroot/2629490769-3_avatar.png"
      }
    },
    "uuid": "{673a6070-3421-46c9-9d48-90745f7bfe8e}",
    "full_name": "team_name/repo_name",
    "name": "repo_name"
  },
  "push": {
    "changes": [
      {
        "new": {
          "type": "branch",
          "name": "name-of-branch",
          "target": {
            "type": "commit",
            "hash": "709d658dc5b6d6afcd46049c2f332ee3f515a67d",
            "author": {},
            "message": "new commit message\n",
            "date": "2015-06-09T03:34:49+00:00",
            "parents": [
              {
              "hash": "1e65c05c1d5171631d92438a13901ca7dae9618c",
              "type": "commit"
              }
            ]
          }
        },
        "old": {
          "type": "branch",
          "name": "name-of-branch",
          "target": {
            "type": "commit",
            "hash": "1e65c05c1d5171631d92438a13901ca7dae9618c",
            "author": {},
            "message": "old commit message\n",
            "date": "2015-06-08T21:34:56+00:00",
            "parents": [
              {
              "hash": "e0d0c2041e09746be5ce4b55067d5a8e3098c843",
              "type": "commit"
              }
            ]
          }
        },
        "created": false,
        "forced": false,
        "closed": false
      }
    ]
  }
}
"""

BITBUCKET_PAYLOAD_MERGED = r"""
{
  "actor": {
    "username": "emmap1",
    "display_name": "Emma",
    "uuid": "{a54f16da-24e9-4d7f-a3a7-b1ba2cd98aa3}",
    "links": {
      "self": {
        "href": "https://api.bitbucket.org/api/2.0/users/emmap1"
      },
      "html": {
        "href": "https://api.bitbucket.org/emmap1"
      },
      "avatar": {
        "href": "https://bitbucket-api-assetroot/emmap1-avatar_avatar.png"
      }
    }
  },
  "repository": {
    "links": {
      "self": {
        "href": "https://api.bitbucket.org/api/2.0/repositories/bitbucket/bit"
      },
      "html": {
        "href": "https://api.bitbucket.org/bitbucket/bitbucket"
      },
      "avatar": {
        "href": "https://api-staging-assetroot/2629490769-3_avatar.png"
      }
    },
    "uuid": "{673a6070-3421-46c9-9d48-90745f7bfe8e}",
    "full_name": "team_name/repo_name",
    "name": "repo_name"
  },
  "pullrequest": {
   "id" :  1 ,
   "title" :  "Title of pull request" ,
   "description" :  "Description of pull request" ,
   "state" :  "OPEN|MERGED|DECLINED" ,
   "author" : {},
   "source" : {
     "branch" : {  "name" :  "branch2" },
     "commit" : {  "hash" :  "d3022fc0ca3d" },
     "repository" : {}
   },
   "destination" : {
     "branch" : {  "name" :  "target" },
     "commit" : {  "hash" :  "ce5965ddd289" },
     "repository" : {}
   },
   "merge_commit" : {  "hash" :  "764413d85e29" },
   "participants" : [{}],
   "reviewers" : [{}],
   "close_source_branch" :  true ,
   "closed_by" : {},
   "reason" :  "reason for declining the PR (if applicable)" ,
   "created_on" :  "2015-04-06T15:23:38.179678+00:00" ,
   "updated_on" :  "2015-04-06T15:23:38.205705+00:00",

  "links": {
    "self": {
      "href": "https://api.bitbucket.org/api/2.0/pullrequests/pullrequest_id"
    },
    "html": {
      "href": "https://api.bitbucket.org/pullrequest_id"
    }
  }
  }
}
"""

BITBUCKET_PAYLOAD_SERVER_MERGED = r"""
{
    "date":"2020-10-20T14:07:35+0100",
    "pullRequest":{
        "closedDate":1603199255087,
        "title":"APP-26387: Adds strings",
        "updatedDate":1603199255087,
        "state":"MERGED",
        "version":2,
        "closed":true,
        "createdDate":1603196195463,
        "fromRef":{
            "displayId":"feature/APP-26387",
            "latestCommit":"4a257ccb3c27f468b4ff02b42d6eee7ce6149e5d",
            "id":"refs/heads/feature/APP-26387",
            "repository":{
                "scmId":"git",
                "slug":"locre",
                "forkable":true,
                "name":"locre",
                "links":{
                    "clone": [
                        {
                            "href": "https://example.com/scm/wlt/locre.git",
                            "name": "http"
                        },
                        {
                            "href": "ssh://git@example.com:7999/wlt/locre.git",
                            "name": "ssh"
                        }
                    ],
                    "self": [
                        {"href": "https://example.com/projects/WLT/repos/locre/browse"}
                    ]
                },
                "id":1796,
                "project":{
                    "name":"EXAMPLE",
                    "links":{"self": [{"href": "https://example.com/projects/WLT"}]},
                    "id":"790",
                    "key":"WLT",
                    "type":"NORMAL",
                    "public":"False",
                    "description":"Shared resources"
                },
                "state":"AVAILABLE",
                "public":false,
                "statusMessage":"Available"
            }
        },
        "open":false,
        "id":788
    },
    "eventKey":"pr:merged",
    "actor":{
        "displayName":"Bill",
        "name":"bill",
        "links":{
            "self":[
                {"href":"https://example.com/users/bill"}
            ]
        },
        "slug":"bill",
        "emailAddress":"bill@example.com",
        "active":true,
        "type":"NORMAL",
        "id":1350586
    }
}
"""


BITBUCKET_PAYLOAD_HOSTED = r"""
{
  "actor":{
    "username":"DSnoeck",
    "displayName":"Snoeck, Damien"
  },
  "repository":{
    "scmId":"git",
    "project":{
      "key":"~DSNOECK",
      "name":"Snoeck, Damien"
    },
    "slug":"weblate-training",
    "links":{
      "self":[
        {
          "href":"https://example.com/weblate-training/browse"
        }
      ]
    },
    "fullName":"~DSNOECK/weblate-training",
    "public":false,
    "ownerName":"~DSNOECK",
    "owner":{
      "username":"~DSNOECK",
      "displayName":"~DSNOECK"
    }
  },
  "push":{
    "changes":[
      {
        "created":false,
        "closed":false,
        "old":{
          "type":"branch",
          "name":"develop",
          "target":{
            "type":"commit",
            "hash":"2b44604898704e301a07dda936158a7ae96b1ab6"
          }
        },
        "new":{
          "type":"branch",
          "name":"develop",
          "target":{
            "type":"commit",
            "hash":"5371124bf9db76cd6c9386048ef3e821d1f59ff3"
          }
        }
      }
    ]
  }
}
"""

BITBUCKET_PAYLOAD_SERVER = r"""
{
    "eventKey": "repo:refs_changed",
    "date": "2019-02-20T03:28:49+0000",
    "actor": {
        "name": "joe.blogs",
        "emailAddress": "joe.bloggs@example.com",
        "id": 160,
        "displayName": "Joe Bloggs",
        "active": true,
        "slug": "joe.blogs",
        "type": "NORMAL",
        "links": {
            "self": [
                {
                    "href": "https://example.com/users/joe.blogs"
                }
            ]
        }
    },
    "repository": {
        "slug": "my-repo",
        "id": 3944,
        "name": "my-repo",
        "scmId": "git",
        "state": "AVAILABLE",
        "statusMessage": "Available",
        "forkable": true,
        "project": {
            "key": "SANDPIT",
            "id": 205,
            "name": "Sandpit",
            "description": "sandpit project",
            "public": false,
            "type": "NORMAL",
            "links": {
                "self": [
                    {
                        "href": "https://example.com/projects/SANDPIT"
                    }
                ]
            }
        },
        "public": false,
        "links": {
            "clone": [
                {
                    "href": "https://example.com/scm/sandpit/my-repo.git",
                    "name": "http"
                },
                {
                    "href": "ssh://git@example.com:7999/sandpit/my-repo.git",
                    "name": "ssh"
                }
            ],
            "self": [
                {
                    "href": "https://example.com/projects/SANDPIT/repos/my-repo/browse"
                }
            ]
        }
    },
    "changes": [
        {
            "ref": {
                "id": "refs/heads/main",
                "displayId": "main",
                "type": "BRANCH"
            },
            "refId": "refs/heads/main",
            "fromHash": "fdff3f418a8e3d25d6c8cb80776d6ac142bef800",
            "toHash": "7cb42185f7d8eab95f5fac3de2648a16361ecf34",
            "type": "UPDATE"
        }
    ]
}
"""

BITBUCKET_PAYLOAD_WEBHOOK_CLOSED = r"""
{
  "actor": {
    "username": "emmap1",
    "display_name": "Emma",
    "uuid": "{a54f16da-24e9-4d7f-a3a7-b1ba2cd98aa3}",
    "links": {
      "self": {
        "href": "https://api.bitbucket.org/api/2.0/users/emmap1"
      },
      "html": {
        "href": "https://api.bitbucket.org/emmap1"
      },
      "avatar": {
        "href": "https://bitbucket-api-assetroot/emmap1-avatar_avatar.png"
      }
    }
  },
  "repository": {
    "links": {
      "self": {
        "href": "https://api.bitbucket.org/api/2.0/repositories/bitbucket/bit"
      },
      "html": {
        "href": "https://api.bitbucket.org/bitbucket/bitbucket"
      },
      "avatar": {
        "href": "https://api-staging-assetroot/2629490769-3_avatar.png"
      }
    },
    "uuid": "{673a6070-3421-46c9-9d48-90745f7bfe8e}",
    "full_name": "team_name/repo_name",
    "name": "repo_name"
  },
  "push": {
    "changes": [
      {
        "new": null,
        "old": {
          "type": "branch",
          "name": "name-of-branch",
          "target": {
            "type": "commit",
            "hash": "1e65c05c1d5171631d92438a13901ca7dae9618c",
            "author": {},
            "message": "old commit message\n",
            "date": "2015-06-08T21:34:56+00:00",
            "parents": [
              {
              "hash": "e0d0c2041e09746be5ce4b55067d5a8e3098c843",
              "type": "commit"
              }
            ]
          }
        },
        "created": false,
        "forced": false,
        "closed": true
      }
    ]
  }
}
"""

PAGURE_PAYLOAD = r"""
{
    "i": 17,
    "msg": {
        "agent": "nijel",
        "authors": [
            {
                "fullname": "Michal \u010ciha\u0159",
                "name": "nijel"
            }
        ],
        "branch": "main",
        "end_commit": "4d0f02a0282c5fcd10a396624d3f6b950dc16296",
        "forced": false,
        "pagure_instance": "https://pagure.io/",
        "project_fullname": "nijel-test",
        "repo": {
            "access_groups": {
                "admin": [],
                "commit": [],
                "ticket": []
            },
            "access_users": {
                "admin": [],
                "commit": [],
                "owner": [
                    "nijel"
                ],
                "ticket": []
            },
            "close_status": [],
            "custom_keys": [],
            "date_created": "1539762879",
            "date_modified": "1539763111",
            "description": "Test",
            "fullname": "nijel-test",
            "id": 5075,
            "milestones": {},
            "name": "nijel-test",
            "namespace": null,
            "parent": null,
            "priorities": {},
            "tags": [],
            "url_path": "nijel-test",
            "user": {
                "fullname": "Michal \u010ciha\u0159",
                "name": "nijel"
            }
        },
        "start_commit": "4d0f02a0282c5fcd10a396624d3f6b950dc16296",
        "total_commits": 1
    },
    "msg_id": "2018-8eb272b9-e33b-42f6-af06-fce41a5494de",
    "timestamp": 1539763221,
    "topic": "git.receive"
}
"""

AZURE_PAYLOAD_FALLBACK = """
{
  "subscriptionId": "e40cce28-7b73-4d33-ada2-2f5bd5e070ce",
  "notificationId": 18,
  "id": "108f81f3-fc7a-4aef-b990-14a8a31de20f",
  "eventType": "git.push",
  "publisherId": "tfs",
  "resource": {
    "refUpdates": [
      {
        "name": "refs/heads/feat/localization",
        "oldObjectId": "9e219f8adc6d2f42e9228d33aeacb227e74439de",
        "newObjectId": "7d85491a4f0289f2ffcf70939b7c7160e8ce2865"
      }
    ],
    "repository": {
      "id": "278d5cd2-584d-4b63-824a-2ba458937249",
      "name": "ATEST",
      "url": "https://dev.azure.com/f/_apis/git/repositories/278d5cd2-584d-4b63",
      "project": {
        "id": "be9b3917-87e6-42a4-a549-2bc06a7a878f",
        "name": "p",
        "url": "https://dev.azure.com/f/_apis/projects/be9b3917-87e6-42a4"
      },
      "defaultBranch": "refs/heads/main",
      "remoteUrl": "https://devops.azure.com/f/p/_git/ATEST"
    },
    "pushId": 1,
    "date": "2014-05-02T19:17:13.3309587Z",
    "url": "https://dev.azure.com/f/_apis/git/repositories/278d5cd2-584d-4b63/pushes/1"
  },
  "resourceVersion": "1.0",
  "resourceContainers": {
    "collection": {
      "id": "ce901e71-c714-4dcc-a641-7e73281fd0d5"
    },
    "account": {
      "id": "f60924c9-19b8-461e-9c85-fab350512c61"
    },
    "project": {
      "id": "be9b3917-87e6-42a4-a549-2bc06a7a878f"
    }
  },
  "createdDate": "2014-05-02T20:45:11.5664246Z"
}
"""

AZURE_PAYLOAD_NEW = """
{
  "subscriptionId": "e40cce28-7b73-4d33-ada2-2f5bd5e070ce",
  "notificationId": 18,
  "id": "108f81f3-fc7a-4aef-b990-14a8a31de20f",
  "eventType": "git.push",
  "publisherId": "tfs",
  "message": {
    "text": "Jamal Hartnett pushed updates to ATEST:main.",
    "html": "Jamal Hartnett pushed updates to ATEST:main.",
    "markdown": "Jamal Hartnett pushed updates to `ATEST`:`main`."
  },
  "detailedMessage": {
    "text": "Jamal Hartnett pushed a commit to ATEST:main.",
    "html": "Jamal Hartnett pushed a commit to ",
    "markdown": "Jamal Hartnett pushed a commit to [ATEST])"
  },
  "resource": {
    "commits": [
      {
        "commitId": "33b55f7cb7e7e245323987634f960cf4a6e6bc74",
        "author": {
          "name": "Jamal Hartnett",
          "email": "fabrikamfiber4@hotmail.com",
          "date": "2015-02-25T19:01:00Z"
        },
        "committer": {
          "name": "Jamal Hartnett",
          "email": "fabrikamfiber4@hotmail.com",
          "date": "2015-02-25T19:01:00Z"
        },
        "comment": "Fixed bug in web.config file",
        "url": "https://f.visualstudio.com/c/_git/ATEST/commit/33b55f7cb7e7e2453239"
      }
    ],
    "refUpdates": [
      {
        "name": "refs/heads/feat/localization",
        "oldObjectId": "9e219f8adc6d2f42e9228d33aeacb227e74439de",
        "newObjectId": "7d85491a4f0289f2ffcf70939b7c7160e8ce2865"
      }
    ],
    "repository": {
      "id": "278d5cd2-584d-4b63-824a-2ba458937249",
      "name": "ATEST",
      "url": "https://dev.azure.com/f/_apis/git/repositories/278d5cd2-584d-4b63",
      "project": {
        "id": "be9b3917-87e6-42a4-a549-2bc06a7a878f",
        "name": "p",
        "url": "https://dev.azure.com/f/_apis/projects/be9b3917-87e6-42a4",
        "state": "wellFormed",
        "visibility": "unchanged",
        "lastUpdateTime": "0001-01-01T00:00:00"
      },
      "defaultBranch": "refs/heads/main",
      "remoteUrl": "https://dev.azure.com/f/p/_git/ATEST"
    },
    "pushedBy": {
      "displayName": "Jamal Hartnett",
      "id": "00067FFED5C7AF52@Live.com",
      "uniqueName": "fabrikamfiber4@hotmail.com"
    },
    "pushId": 1,
    "date": "2014-05-02T19:17:13.3309587Z",
    "url": "https://dev.azure.com/f/_apis/git/repositories/278d5cd2-584d-4b63/pushes/1"
  },
  "resourceVersion": "1.0",
  "resourceContainers": {
    "collection": {
      "id": "ce901e71-c714-4dcc-a641-7e73281fd0d5"
    },
    "account": {
      "id": "f60924c9-19b8-461e-9c85-fab350512c61"
    },
    "project": {
      "id": "be9b3917-87e6-42a4-a549-2bc06a7a878f"
    }
  },
  "createdDate": "2014-05-02T20:45:11.5664246Z"
}
"""

AZURE_PAYLOAD_OLD = """
{
  "subscriptionId": "00000000-0000-0000-0000-000000000000",
  "notificationId": 1,
  "id": "03c164c2-8912-4d5e-8009-3707d5f83734",
  "eventType": "git.push",
  "publisherId": "tfs",
  "message": {
    "text": "Jamal Hartnett pushed updates to ATEST:main.",
    "html": "Jamal Hartnett pushed updates to ATEST:main.",
    "markdown": "Jamal Hartnett pushed updates to `ATEST`:`main`."
  },
  "detailedMessage": {
    "text": "Jamal Hartnett pushed a commit to ATEST:main.",
    "html": "Jamal Hartnett pushed a commit to ",
    "markdown": "Jamal Hartnett pushed a commit to [ATEST])"
  },
  "resource": {
    "commits": [
      {
        "commitId": "33b55f7cb7e7e245323987634f960cf4a6e6bc74",
        "author": {
          "name": "Jamal Hartnett",
          "email": "fabrikamfiber4@hotmail.com",
          "date": "2015-02-25T19:01:00Z"
        },
        "committer": {
          "name": "Jamal Hartnett",
          "email": "fabrikamfiber4@hotmail.com",
          "date": "2015-02-25T19:01:00Z"
        },
        "comment": "Fixed bug in web.config file",
        "url": "https://My-Org2.visualstudio.com/c/_git/ATEST/commit/33b55f7cb7e7e2453239"
      }
    ],
    "refUpdates": [
      {
        "name": "refs/heads/main",
        "oldObjectId": "aad331d8d3b131fa9ae03cf5e53965b51942618a",
        "newObjectId": "33b55f7cb7e7e245323987634f960cf4a6e6bc74"
      }
    ],
    "repository": {
      "id": "278d5cd2-584d-4b63-824a-2ba458937249",
      "name": "ATEST",
      "url": "https://My-Org2.visualstudio.com/c/_apis/git/repositories/278d5cd2-584d-4b63",
      "project": {
        "id": "be9b3917-87e6-42a4-a549-2bc06a7a878f",
        "name": "c",
        "url": "https://My-Org2.visualstudio.com/c/_apis/projects/6ce954b1-ce1f-45d1",
        "state": "wellFormed",
        "visibility": "unchanged",
        "lastUpdateTime": "0001-01-01T00:00:00"
      },
      "defaultBranch": "refs/heads/main",
      "remoteUrl": "https://My-Org2.visualstudio.com/c/_git/ATEST"
    },
    "pushedBy": {
      "displayName": "Jamal Hartnett",
      "id": "00067FFED5C7AF52@Live.com",
      "uniqueName": "fabrikamfiber4@hotmail.com"
    },
    "pushId": 14,
    "date": "2014-05-02T19:17:13.3309587Z",
    "url": "https://My-Org2.visualstudio.com/c/_apis/git/repositories/278d5cd2/pushes/14"
  },
  "resourceVersion": "1.0",
  "resourceContainers": {
    "collection": {
      "id": "c12d0eb8-e382-443b-9f9c-c52cba5014c2"
    },
    "account": {
      "id": "f844ec47-a9db-4511-8281-8b63f4eaf94e"
    },
    "project": {
      "id": "be9b3917-87e6-42a4-a549-2bc06a7a878f"
    }
  },
  "createdDate": "2019-08-06T12:12:53.3798179Z"
}
"""
# spellchecker:off
AZURE_PAYLOAD_SPACES = r"""
{
    "subscriptionId": "8efced88-c100-41a3-96ca-ee29eb1f877a",
    "notificationId": 2,
    "id": "8efced88-c100-41a3-96ca-ee29eb1f877a",
    "eventType": "git.push",
    "publisherId": "tfs",
    "message": {
        "text": "Dev User pushed updates to My-Fe-App:dev\r\n(https://dev.azure.com/MyOrg/My%20Special%20Shop/_git/My-Fe-App/#version=GBdev)",
        "html": "Dev User pushed updates to <a href=\"https://dev.azure.com/MyOrg/My%20Special%20Shop/_git/My-Fe-App/\">My-Fe-App</a>:<a href=\"https://dev.azure.com/MyOrg/My%20Special%20Shop/_git/My-Fe-App/#version=GBdev\">dev</a>",
        "markdown": "Dev User pushed updates to [My-Fe-App](https://dev.azure.com/MyOrg/My%20Special%20Shop/_git/My-Fe-App/):[dev](https://dev.azure.com/MyOrg/My%20Special%20Shop/_git/My-Fe-App/#version=GBdev)"
    },
    "detailedMessage": {
        "text": "Dev User pushed a commit to My-Fe-App:dev\r\n - Add translation from dev ed967ae1 (https://dev.azure.com/MyOrg/My%20Special%20Shop/_git/My-Fe-App/commit/ed967ae1dd2e97e3bdadf78281c5489c47f971e6)",
        "html": "Dev User pushed a commit to <a href=\"https://dev.azure.com/MyOrg/My%20Special%20Shop/_git/My-Fe-App/\">My-Fe-App</a>:<a href=\"https://dev.azure.com/MyOrg/My%20Special%20Shop/_git/My-Fe-App/#version=GBdev\">dev</a>\r\n<ul>\r\n<li>Add translation from dev <a href=\"https://dev.azure.com/MyOrg/My%20Special%20Shop/_git/My-Fe-App/commit/ed967ae1dd2e97e3bdadf78281c5489c47f971e6\">ed967ae1</a></li>\r\n</ul>",
        "markdown": "Dev User pushed a commit to [My-Fe-App](https://dev.azure.com/MyOrg/My%20Special%20Shop/_git/My-Fe-App/):[dev](https://dev.azure.com/MyOrg/My%20Special%20Shop/_git/My-Fe-App/#version=GBdev)\r\n* Add translation from dev [ed967ae1](https://dev.azure.com/MyOrg/My%20Special%20Shop/_git/My-Fe-App/commit/ed967ae1dd2e97e3bdadf78281c5489c47f971e6)"
    },
    "resource": {
        "refUpdates": [
            {
                "name": "refs/heads/dev",
                "oldObjectId": "8efced88-c100-41a3-96ca-ee29eb1f877a",
                "newObjectId": "8efced88-c100-41a3-96ca-ee29eb1f877a"
            }
        ],
        "repository": {
            "id": "8efced88-c100-41a3-96ca-ee29eb1f877a",
            "name": "My-Fe-App",
            "url": "https://dev.azure.com/MyOrg/_apis/git/repositories/8efced88-c100-41a3-96ca-ee29eb1f877a",
            "project": {
                "id": "8efced88-c100-41a3-96ca-ee29eb1f877a",
                "name": "NextGen B2B Shop",
                "url": "https://dev.azure.com/MyOrg/_apis/projects/8efced88-c100-41a3-96ca-ee29eb1f877a",
                "state": "wellFormed",
                "visibility": "unchanged",
                "lastUpdateTime": "0001-01-01T00:00:00"
            },
            "defaultBranch": "refs/heads/main",
            "remoteUrl": "https://dev.azure.com/MyOrg/My%20Special%20Shop/_git/My-Fe-App"
        },
        "pushedBy": {
            "displayName": "Dev User",
            "url": "https://spsprodweu5.vssps.visualstudio.com/8efced88-c100-41a3-96ca-ee29eb1f877a/_apis/Identities/8efced88-c100-41a3-96ca-ee29eb1f877a",
            "_links": {
                "avatar": {
                    "href": "https://dev.azure.com/MyOrg/_apis/GraphProfile/MemberAvatars/aad.NzZjOWE5ODgtN2E1OS03NDYwLWIwOGUtZjJhODE3NDVkMjdk"
                }
            },
            "id": "76c9a988-7a59-6460-b08e-f2a81745d27d",
            "uniqueName": "devuser@email.com",
            "imageUrl": "https://dev.azure.com/MyOrg/_api/_common/identityImage?id=8efced88-c100-41a3-96ca-ee29eb1f877a",
            "descriptor": "aad.NzZjOWE5ODgtN2E1OS03NDYwLWIwOGUtZjJhODE3NDVkMjdk"
        },
        "pushId": 2952,
        "date": "2024-03-07T12:27:01.2266022Z",
        "url": "https://dev.azure.com/MyOrg/_apis/git/repositories/8efced88-c100-41a3-96ca-ee29eb1f877a/pushes/2952",
        "_links": {
            "self": {
                "href": "https://dev.azure.com/MyOrg/_apis/git/repositories/8efced88-c100-41a3-96ca-ee29eb1f877a/pushes/2952"
            },
            "repository": {
                "href": "https://dev.azure.com/MyOrg/8efced88-c100-41a3-96ca-ee29eb1f877a/_apis/git/repositories/8efced88-c100-41a3-96ca-ee29eb1f877a"
            },
            "commits": {
                "href": "https://dev.azure.com/MyOrg/_apis/git/repositories/8efced88-c100-41a3-96ca-ee29eb1f877a/pushes/2952/commits"
            },
            "pusher": {
                "href": "https://spsprodweu5.vssps.visualstudio.com/8efced88-c100-41a3-96ca-ee29eb1f877a/_apis/Identities/76c9a988-7a59-6460-b08e-f2a81745d27d"
            },
            "refs": {
                "href": "https://dev.azure.com/MyOrg/8efced88-c100-41a3-96ca-ee29eb1f877a/_apis/git/repositories/8efced88-c100-41a3-96ca-ee29eb1f877a/refs/heads/dev"
            }
        }
    },
    "resourceVersion": "1.0",
    "resourceContainers": {
        "collection": {
            "id": "8efced88-c100-41a3-96ca-ee29eb1f877a",
            "baseUrl": "https://dev.azure.com/MyOrg/"
        },
        "account": {
            "id": "8efced88-c100-41a3-96ca-ee29eb1f877a",
            "baseUrl": "https://dev.azure.com/MyOrg/"
        },
        "project": {
            "id": "8efced88-c100-41a3-96ca-ee29eb1f877a",
            "baseUrl": "https://dev.azure.com/MyOrg/"
        }
    },
    "createdDate": "8efced88-c100-41a3-96ca-ee29eb1f877a"
}
"""
# spellchecker:on

GITEA_PAYLOAD = """
{
  "secret": "3gEsCfjlV2ugRwgpU#w1*WaW*wa4NXgGmpCfkbG3",
  "ref": "refs/heads/main",
  "before": "28e1879d029cb852e4844d9c718537df08844e03",
  "after": "bffeb74224043ba2feb48d137756c8a9331c449a",
  "compare_url": "http://localhost:3000/gitea/webhooks/compare/28e187...bffeb7422",
  "commits": [
    {
      "id": "bffeb74224043ba2feb48d137756c8a9331c449a",
      "message": "Webhooks Yay!",
      "url": "http://localhost:3000/gitea/webhooks/commit/bffeb74224043ba2feb4",
      "author": {
        "name": "Gitea",
        "email": "someone@gitea.io",
        "username": "gitea"
      },
      "committer": {
        "name": "Gitea",
        "email": "someone@gitea.io",
        "username": "gitea"
      },
      "timestamp": "2017-03-13T13:52:11-04:00"
    }
  ],
  "repository": {
    "id": 140,
    "owner": {
      "id": 1,
      "login": "gitea",
      "full_name": "Gitea",
      "email": "someone@gitea.io",
      "avatar_url": "https://localhost:3000/avatars/1",
      "username": "gitea"
    },
    "name": "webhooks",
    "full_name": "gitea/webhooks",
    "description": "",
    "private": false,
    "fork": false,
    "html_url": "http://localhost:3000/gitea/webhooks",
    "ssh_url": "ssh://gitea@localhost:2222/gitea/webhooks.git",
    "clone_url": "http://localhost:3000/gitea/webhooks.git",
    "website": "",
    "stars_count": 0,
    "forks_count": 1,
    "watchers_count": 1,
    "open_issues_count": 7,
    "default_branch": "main",
    "created_at": "2017-02-26T04:29:06-05:00",
    "updated_at": "2017-03-13T13:51:58-04:00"
  },
  "pusher": {
    "id": 1,
    "login": "gitea",
    "full_name": "Gitea",
    "email": "someone@gitea.io",
    "avatar_url": "https://localhost:3000/avatars/1",
    "username": "gitea"
  },
  "sender": {
    "id": 1,
    "login": "gitea",
    "full_name": "Gitea",
    "email": "someone@gitea.io",
    "avatar_url": "https://localhost:3000/avatars/1",
    "username": "gitea"
  }
}
"""

FORGEJO_PAYLOAD = """
{
  "secret": "3gEsCfjlV2ugRwgpU#w1*WaW*wa4NXgGmpCfkbG3",
  "ref": "refs/heads/main",
  "before": "28e1879d029cb852e4844d9c718537df08844e03",
  "after": "bffeb74224043ba2feb48d137756c8a9331c449a",
  "compare_url": "http://localhost:3000/forgejo/webhooks/compare/28e187...bffeb7422",
  "commits": [
    {
      "id": "bffeb74224043ba2feb48d137756c8a9331c449a",
      "message": "Webhooks Yay!",
      "url": "http://localhost:3000/forgejo/webhooks/commit/bffeb74224043ba2feb4",
      "author": {
        "name": "Forgejo",
        "email": "someone@forgejo.org",
        "username": "forgejo"
      },
      "committer": {
        "name": "Forgejo",
        "email": "someone@forgejo.org",
        "username": "forgejo"
      },
      "timestamp": "2017-03-13T13:52:11-04:00"
    }
  ],
  "repository": {
    "id": 140,
    "owner": {
      "id": 1,
      "login": "forgejo",
      "full_name": "Forgejo",
      "email": "someone@forgejo.org",
      "avatar_url": "https://localhost:3000/avatars/1",
      "username": "forgejo"
    },
    "name": "webhooks",
    "full_name": "forgejo/webhooks",
    "description": "",
    "private": false,
    "fork": false,
    "html_url": "http://localhost:3000/forgejo/webhooks",
    "ssh_url": "ssh://forgejo@localhost:2222/forgejo/webhooks.git",
    "clone_url": "http://localhost:3000/forgejo/webhooks.git",
    "website": "",
    "stars_count": 0,
    "forks_count": 1,
    "watchers_count": 1,
    "open_issues_count": 7,
    "default_branch": "main",
    "created_at": "2017-02-26T04:29:06-05:00",
    "updated_at": "2017-03-13T13:51:58-04:00"
  },
  "pusher": {
    "id": 1,
    "login": "forgejo",
    "full_name": "Forgejo",
    "email": "someone@forgejo.org",
    "avatar_url": "https://localhost:3000/avatars/1",
    "username": "forgejo"
  },
  "sender": {
    "id": 1,
    "login": "forgejo",
    "full_name": "Forgejo",
    "email": "someone@forgejo.org",
    "avatar_url": "https://localhost:3000/avatars/1",
    "username": "forgejo"
  }
}
"""


GITEE_PAYLOAD = """
{
  "hook_name": "push_hooks",
  "password": "pwd",
  "ref": "refs/heads/main",
  "before": "0000000000000000000000000000000000000000",
  "after": "1cdcd819599cbb4099289dbbec762452f006cb40",
  "created": true,
  "deleted": false,
  "compare": "https://gitee.com/oschina/gitee/compare/000",
  "commits": [
    {
      "id": "1cdcd819599cbb4099289dbbec762452f006cb40",
      "tree_id": "db78f3594ec0683f5d857ef731df0d860f14f2b2",
      "distinct": true,
      "message": "Update README.md",
      "timestamp": "2018-02-05T23:46:46+08:00",
      "url": "https://gitee.com/oschina/gitee/commit/1cdcd819599cbb4099289dbbec7624",
      "author": {
        "time": "2018-02-05T23:46:46+08:00",
        "name": "robot",
        "email": "robot@gitee.com",
        "username": "robot",
        "user_name": "robot",
        "url": "https://gitee.com/robot"
      },
      "committer": {
        "name": "robot",
        "email": "robot@gitee.com",
        "username": "robot",
        "user_name": "robot",
        "url": "https://gitee.com/robot"
      },
      "added": null,
      "removed": null,
      "modified": [
        "README.md"
      ]
    }
  ],
  "head_commit": {
    "id": "1cdcd819599cbb4099289dbbec762452f006cb40",
    "tree_id": "db78f3594ec0683f5d857ef731df0d860f14f2b2",
    "distinct": true,
    "message": "Update README.md",
    "timestamp": "2018-02-05T23:46:46+08:00",
    "url": "https://gitee.com/oschina/gitee/commit/1cdcd819599cbb4099289dbbec76245",
    "author": {
      "time": "2018-02-05T23:46:46+08:00",
      "name": "robot",
      "email": "robot@gitee.com",
      "username": "robot",
      "user_name": "robot",
      "url": "https://gitee.com/robot"
    },
    "committer": {
      "name": "robot",
      "email": "robot@gitee.com",
      "username": "robot",
      "user_name": "robot",
      "url": "https://gitee.com/robot"
    },
    "added": null,
    "removed": null,
    "modified": [
      "README.md"
    ]
  },
  "total_commits_count": 0,
  "commits_more_than_ten": false,
  "repository": {
    "id": 120249025,
    "name": "Gitee",
    "path": "gitee",
    "full_name": "开源中国/Gitee",
    "owner": {
      "id": 1,
      "login": "robot",
      "avatar_url": "https://gitee.com/assets/favicon.ico",
      "html_url": "https://gitee.com/robot",
      "type": "User",
      "site_admin": false,
      "name": "robot",
      "email": "robot@gitee.com",
      "username": "robot",
      "user_name": "robot",
      "url": "https://gitee.com/robot"
    },
    "private": false,
    "html_url": "https://gitee.com/oschina/gitee",
    "url": "https://gitee.com/oschina/gitee",
    "description": "",
    "fork": false,
    "created_at": "2018-02-05T23:46:46+08:00",
    "updated_at": "2018-02-05T23:46:46+08:00",
    "pushed_at": "2018-02-05T23:46:46+08:00",
    "git_url": "git://gitee.com:oschina/gitee.git",
    "ssh_url": "git@gitee.com:oschina/gitee.git",
    "clone_url": "https://gitee.com/oschina/gitee.git",
    "svn_url": "svn://gitee.com/oschina/gitee",
    "git_http_url": "https://gitee.com/oschina/gitee.git",
    "git_ssh_url": "git@gitee.com:oschina/gitee.git",
    "git_svn_url": "svn://gitee.com/oschina/gitee",
    "homepage": null,
    "stargazers_count": 11,
    "watchers_count": 12,
    "forks_count": 0,
    "language": "ruby",
    "has_issues": true,
    "has_wiki": true,
    "has_pages": false,
    "license": null,
    "open_issues_count": 0,
    "default_branch": "main",
    "namespace": "oschina",
    "name_with_namespace": "开源中国/Gitee",
    "path_with_namespace": "oschina/gitee"
  },
  "sender": {
    "id": 1,
    "login": "robot",
    "avatar_url": "https://gitee.com/assets/favicon.ico",
    "html_url": "https://gitee.com/robot",
    "type": "User",
    "site_admin": false,
    "name": "robot",
    "email": "robot@gitee.com",
    "username": "robot",
    "user_name": "robot",
    "url": "https://gitee.com/robot"
  },
  "enterprise": {
    "name": "开源中国",
    "url": "https://gitee.com/oschina"
  }
}
"""


@override_settings(ENABLE_HOOKS=True)
class GitHubBranchDiscoveryTest(ReusableViewTestCase):
    repo = "https://github.com/example/example.git"

    def create_component(self) -> Component:
        project = self.create_project()
        return self.create_android(
            project=project,
            category=self.create_category(project),
            restricted=True,
            secondary_language=Language.objects.get(code="de"),
        )

    def setUp(self) -> None:
        super().setUp()
        self.enterContext(allow_git_file_transport())
        self.enterContext(mock_dns("github.com"))
        self.enterContext(
            patch.object(
                GitHubInstallation, "get_access_token", return_value="test-token"
            )
        )
        self.project.workspace = Workspace.objects.create(name="Discovery workspace")
        self.project.save(update_fields=["workspace"])
        self.app = GitHubAppCredentials.objects.create(
            hostname="github.com",
            app_id="42",
            app_slug="discovery",
            webhook_secret="test-secret",
        )
        self.installation = GitHubInstallation.objects.create(
            workspace=self.project.workspace,
            installation_id="12345",
            target_type="Organization",
            target_login="example",
            repositories=[{"full_name": "example/example", "clone_url": self.repo}],
        )
        # Route the App clone URL to the local Git fixture as well.
        GitRepository.git_config_update(
            data_path("home") / ".gitconfig",
            (
                f'url "{Path(self.git_repo_path).resolve().as_uri()}/"',
                "insteadOf",
                self.repo,
            ),
        )
        self.component = self.use_app_repository(self.component)

    def use_app_repository(self, component: Component) -> Component:
        Component.objects.filter(pk=component.pk).update(
            vcs="github-app", repo=self.repo, push="", push_branch=""
        )
        component = Component.objects.get(pk=component.pk)
        component.configure_repo(pull=False)
        return component

    def install(self, match: str = "*", exclude: str = "") -> BranchDiscoveryAddon:
        return BranchDiscoveryAddon.create(
            component=self.component,
            configuration={"match": match, "exclude": exclude},
            acting_user=self.user,
        )

    def notify_branch(
        self, ref: str = "refs/heads/translations", **overrides: bool
    ) -> ClientResponse:
        payload = {
            "installation": {"id": int(self.installation.installation_id)},
            "repository": {
                "name": "example",
                "owner": {"login": "example"},
                "url": self.component.repo,
                "clone_url": self.component.repo,
            },
            "ref": ref,
            "created": True,
            "deleted": False,
            **overrides,
        }
        body = json.dumps(payload)
        return self.client.post(
            reverse(
                "integration-webhook",
                kwargs={"integration_token": self.app.webhook_token},
            ),
            data=body,
            content_type="application/json",
            headers={
                "x-github-event": "push",
                "x-hub-signature-256": sign_webhook_payload(
                    body, self.app.webhook_secret
                ),
            },
        )

    def test_create_and_redeliver(self) -> None:
        addon = self.install(match="trans*")
        create_test_addon(
            component=self.component,
            name="weblate.flags.target_edit",
            acting_user=self.user,
        )
        manual = ComponentList.objects.create(name="Manual", slug="manual")
        manual.components.add(self.component)
        automatic = ComponentList.objects.create(name="Automatic", slug="automatic")
        AutoComponentList.objects.create(
            componentlist=automatic, project_match=".*", component_match="^never$"
        )
        automatic.components.add(self.component)
        self.component.do_lock(user=self.user, auto=True)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.notify_branch()
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()["status"], "success")
        target = self.project.component_set.get(branch="translations")
        self.assertEqual(target.category, self.component.category)
        self.assertEqual(target.name, f"{self.component.name} (translations)")
        self.assertEqual(target.secondary_language, self.component.secondary_language)
        self.assertEqual(target.filemask, self.component.filemask)
        self.assertEqual(target.vcs, "github-app")
        self.assertEqual(target.repo, self.repo)
        self.assertTrue(
            target.addon_set.filter(name="weblate.flags.target_edit").exists()
        )
        self.assertTrue(manual.components.filter(pk=target.pk).exists())
        self.assertFalse(automatic.components.filter(pk=target.pk).exists())
        self.assertTrue(target.restricted)
        self.assertFalse(target.locked)
        self.assertEqual(target.auto_lock_error, self.component.auto_lock_error)
        self.component.refresh_from_db()
        self.assertTrue(self.component.locked)
        self.assertFalse(
            target.addon_set.filter(name=BranchDiscoveryAddon.name).exists()
        )
        change = target.change_set.get(action=ActionEvents.CREATE_COMPONENT)
        self.assertEqual(change.user, addon.user)
        self.assertEqual(change.details["origin"], "branch")

        with (
            patch("weblate.trans.views.hooks.perform_update.delay") as update,
            patch("weblate.vcs.git.GitRepository.has_remote_branch") as remote,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.notify_branch()
        self.assertEqual(response.status_code, 200)
        update.assert_called_once()
        remote.assert_not_called()
        self.assertEqual(
            self.project.component_set.filter(branch="translations").count(), 1
        )

    def test_project_and_addon_discover_same_branch(self) -> None:
        self.install()
        self.project.branch_discovery_component = self.component
        self.project.save(update_fields=["branch_discovery_component"])

        with (
            patch(
                "weblate.trans.views.hooks.discover_component_branch.delay_on_commit"
            ) as project_discovery,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.notify_branch()

        self.assertContains(
            response, "Branch creation notification accepted", status_code=202
        )
        project_discovery.assert_not_called()
        target = self.project.component_set.get(branch="translations")
        self.assertEqual(target.secondary_language, self.component.secondary_language)
        self.assertEqual(
            target.change_set.filter(action=ActionEvents.CREATE_COMPONENT).count(), 1
        )

    def test_branch_must_match_template_files(self) -> None:
        # The translations branch has the Android files, but moves the PO files.
        source = self.use_app_repository(
            self.create_po(project=self.project, name="Gettext")
        )
        addon = BranchDiscoveryAddon.create(
            component=source, configuration={"match": "*"}, acting_user=self.user
        )
        parent = Path(source.full_path).parent
        before = set(parent.iterdir())
        staging = set(data_path("vcs").iterdir())
        with (
            patch.object(
                GitRepository, "has_remote_branch", return_value=True
            ) as remote,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.notify_branch()
        remote.assert_called_once()
        self.assertFalse(
            self.project.component_set.filter(branch="translations").exists()
        )
        activity = addon.instance.get_addon_activity_logs().get()
        self.assertEqual(activity.status, AddonActivityLogStatus.ERROR)
        self.assertSetEqual(set(parent.iterdir()), before)
        self.assertSetEqual(set(data_path("vcs").iterdir()), staging)

    def test_publication_failure_rolls_back_checkout(self) -> None:
        addon = self.install()
        parent = Path(self.component.full_path).parent
        before = set(parent.iterdir())
        with (
            patch.object(
                Component,
                "post_create",
                side_effect=DjangoValidationError("Failed to record creation"),
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.notify_branch()
        self.assertSetEqual(set(parent.iterdir()), before)
        self.assertFalse(
            self.project.component_set.filter(branch="translations").exists()
        )
        self.assertEqual(
            addon.instance.get_addon_activity_logs().get().status,
            AddonActivityLogStatus.ERROR,
        )

    def test_pull_request_branch_collision_across_categories(self) -> None:
        slug = f"{self.component.slug}-translations"
        other = self.use_app_repository(self.create_po(project=self.project, name=slug))
        self.install()
        with self.captureOnCommitCallbacks(execute=True):
            self.notify_branch()
        target = self.project.component_set.get(branch="translations")
        self.assertNotEqual(other.category, target.category)
        self.assertNotEqual(
            GitMergeRequestBase.get_component_fork_branch_name(other),
            GitMergeRequestBase.get_component_fork_branch_name(target),
        )
        self.assertTrue(target.slug.startswith(f"{slug}-"))

    def test_pull_request_branch_collision_with_explicit_push(self) -> None:
        slug = f"{self.component.slug}-translations"
        branch = f"weblate-{self.project.slug}-{slug}"
        other = self.create_po(project=self.project, name="Other")
        Component.objects.filter(pk=other.pk).update(
            push="git@github.com:Example/Example.git", push_branch=branch
        )
        self.install()
        with self.captureOnCommitCallbacks(execute=True):
            self.notify_branch()
        target = self.project.component_set.get(branch="translations")
        self.assertNotEqual(
            GitMergeRequestBase.get_component_fork_branch_name(target), branch
        )

    def test_pull_request_branch_collision_across_projects(self) -> None:
        other_project = self.create_project(
            name="Other",
            slug=f"{self.project.slug}-{self.component.slug}",
            workspace=self.project.workspace,
        )
        other = self.use_app_repository(
            self.create_po(project=other_project, name="Translations")
        )
        self.install()
        with self.captureOnCommitCallbacks(execute=True):
            self.notify_branch()
        target = self.project.component_set.get(branch="translations")
        self.assertNotEqual(
            GitMergeRequestBase.get_component_fork_branch_name(target),
            GitMergeRequestBase.get_component_fork_branch_name(other),
        )

    def test_slug_claimed_during_checkout_validation(self) -> None:
        addon = self.install()
        prefix = "release/" + "a" * COMPONENT_NAME_LENGTH
        first, second = f"{prefix}-1", f"{prefix}-2"
        remote = GitRepository(self.git_repo_path, local=True)
        with remote.lock:
            for branch in (first, second):
                remote.execute(["branch", branch, "translations"], remote_op="none")
        clean = Component.clean

        def finish_competing_discovery(target: Component) -> None:
            clean(target)
            if target.branch == first:
                BranchDiscovery(addon.user, addon).discover(
                    self.component,
                    branch_repository_scope(self.component),
                    second,
                    connection_id=self.installation.pk,
                )

        with (
            patch.object(
                Component,
                "clean",
                autospec=True,
                side_effect=finish_competing_discovery,
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.notify_branch(f"refs/heads/{first}")
        target = self.project.component_set.get(branch=first)
        other = self.project.component_set.get(branch=second)
        self.assertNotEqual(target.slug, other.slug)
        self.assertEqual(len(target.slug), COMPONENT_NAME_LENGTH)
        self.assertTrue(Path(other.full_path, "android").is_dir())
        self.assertTrue(Path(target.full_path, "android").is_dir())

    @modify_settings(INSTALLED_APPS={"append": "weblate.billing"})
    def test_workspace_exceeds_billing_limits_during_validation(self) -> None:
        billing = Billing.objects.create(
            workspace=self.installation.workspace,
            plan=Plan.objects.create(name="Discovery", slug="discovery"),
        )
        addon = self.install()
        validate = Component.validate_new_checkout

        def exceed_limit(target: Component, path: str) -> None:
            validate(target, path)
            Billing.objects.filter(pk=billing.pk).update(in_limits=False)

        parent = Path(self.component.full_path).parent
        before = set(parent.iterdir())
        with (
            patch.object(
                Component,
                "validate_new_checkout",
                autospec=True,
                side_effect=exceed_limit,
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.notify_branch()
        self.assertFalse(
            self.project.component_set.filter(branch="translations").exists()
        )
        self.assertSetEqual(set(parent.iterdir()), before)
        activity = addon.instance.get_addon_activity_logs().get()
        self.assertEqual(activity.status, AddonActivityLogStatus.ERROR)
        self.assertIn("billing", activity.details["result"])

    def test_existing_linked_translation_on_equivalent_remote(self) -> None:
        other_project = self.create_project(name="Other", slug="other")
        owner = self.create_po(project=other_project)
        link = self.create_android(project=self.project, name="Linked")
        Component.objects.filter(pk=link.pk).update(
            repo=owner.get_repo_link_url(),
            linked_component=owner,
            branch="",
            push="",
            push_branch="",
        )
        Component.objects.filter(pk=owner.pk).update(
            repo="git@github.com:Example/Example.git", branch="release"
        )
        addon = self.install()
        with patch.object(
            GitRepository, "has_remote_branch", return_value=False
        ) as remote:
            with self.captureOnCommitCallbacks(execute=True):
                self.notify_branch("refs/heads/release")
            remote.assert_not_called()
            activity = addon.instance.get_addon_activity_logs().get()
            self.assertEqual(
                activity.details["reason"], AddonActivityLogReason.NO_RELEVANT_CHANGES
            )

            # The owner in another project and a link translating other files
            # both leave this template eligible.
            Component.objects.filter(pk=link.pk).update(filemask="other/*.po")
            with self.captureOnCommitCallbacks(execute=True):
                self.notify_branch("refs/heads/release")
            remote.assert_called_once_with("release", timeout=15)

    def test_push_branch_uses_its_destination(self) -> None:
        fork = "https://github.com/other/fork.git"
        branch = "release-out"
        other = self.create_po(project=self.create_project(name="Other", slug="other"))
        Component.objects.filter(pk=other.pk).update(
            repo=self.repo, push=fork, push_branch=branch
        )
        self.install()
        with patch.object(
            GitRepository, "has_remote_branch", return_value=False
        ) as remote:
            with self.captureOnCommitCallbacks(execute=True):
                self.notify_branch(f"refs/heads/{branch}")
            remote.assert_called_once_with(branch, timeout=15)
            remote.reset_mock()
            Component.objects.filter(pk=other.pk).update(
                repo=fork, push=self.component.repo, push_branch=branch
            )
            with self.captureOnCommitCallbacks(execute=True):
                self.notify_branch(f"refs/heads/{branch}")
            remote.assert_not_called()

    def test_enterprise_repository_identity_for_existing_translation(self) -> None:
        self.component.repo = "https://enterprise.example.com/Org/Repo.git"
        other = self.create_android(project=self.project, name="Other")
        Component.objects.filter(pk=other.pk).update(
            branch="release", repo="git@enterprise.example.com:org/REPO.git"
        )
        self.assertTrue(
            already_translated_or_outgoing(
                self.component, "release", same_filemask=True
            )
        )
        Component.objects.filter(pk=other.pk).update(
            repo="ssh://git@enterprise.example.com:2222/org/repo.git"
        )
        self.assertFalse(
            already_translated_or_outgoing(
                self.component, "release", same_filemask=True
            )
        )

    def test_template_changed_during_validation(self) -> None:
        addon = self.install()
        depth = len(connection.atomic_blocks)
        parent = Path(self.component.full_path).parent
        before = set(parent.iterdir())

        def verify(branch: str, *, timeout: float) -> bool:
            self.assertEqual(len(connection.atomic_blocks), depth)
            return True

        def validate(target: Component, path: str) -> None:
            self.assertEqual(len(connection.atomic_blocks), depth)
            Path(path).mkdir()
            Component.objects.filter(pk=self.component.pk).update(restricted=False)

        with (
            patch.object(GitRepository, "has_remote_branch", side_effect=verify),
            patch.object(
                Component, "validate_new_checkout", autospec=True, side_effect=validate
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.notify_branch()
        self.assertSetEqual(set(parent.iterdir()), before)
        self.assertFalse(
            self.project.component_set.filter(branch="translations").exists()
        )
        activity = addon.instance.get_addon_activity_logs().get()
        self.assertEqual(activity.status, AddonActivityLogStatus.SKIPPED)

    def test_connection_removed_during_validation(self) -> None:
        addon = self.install()

        def replace_connection(target: Component, path: str) -> None:
            Path(path).mkdir()
            self.installation.delete()
            self.installation.save(force_insert=True)

        with (
            patch.object(
                Component,
                "validate_new_checkout",
                autospec=True,
                side_effect=replace_connection,
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.notify_branch()
        self.assertFalse(
            self.project.component_set.filter(branch="translations").exists()
        )
        activity = addon.instance.get_addon_activity_logs().get()
        self.assertEqual(activity.status, AddonActivityLogStatus.SKIPPED)
        self.assertEqual(
            activity.details["reason"], AddonActivityLogReason.TARGET_MISSING
        )

    def test_publication_requires_enabled_repository_membership(self) -> None:
        addon = self.install()
        target = build_branch_component(self.component, branch="translations")
        for update in ({"enabled": False}, {"enabled": True, "repositories": []}):
            with self.subTest(update=update):
                GitHubInstallation.objects.filter(pk=self.installation.pk).update(
                    **update
                )
                outcome = BranchDiscovery(addon.user, addon).publish(
                    self.component,
                    target,
                    branch_repository_scope(self.component),
                    Path(target.full_path),
                    connection_id=self.installation.pk,
                )
                self.assertEqual(outcome.reason, AddonActivityLogReason.TARGET_MISSING)

    @override_settings(CELERY_TASK_EAGER_PROPAGATES=False)
    def test_transient_remote_error_retries_original_notification(self) -> None:
        addon = self.install()
        with (
            patch.object(
                GitRepository,
                "has_remote_branch",
                side_effect=[RepositoryCommandError(0, "Timed out"), True],
            ) as remote,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.notify_branch()
        self.assertEqual(remote.call_count, 2)
        self.assertTrue(
            self.project.component_set.filter(branch="translations").exists()
        )
        self.assertEqual(
            addon.instance.get_addon_activity_logs().get().status,
            AddonActivityLogStatus.SUCCESS,
        )

    @override_settings(CELERY_TASK_EAGER_PROPAGATES=False)
    def test_transient_clone_and_fetch_failures_retry_with_clean_checkouts(
        self,
    ) -> None:
        addon = self.install()
        clone = GitRepository.clone_from
        fetch = GitRepository.update_remote
        checkouts: list[Path] = []
        failed_fetch = False

        def clone_from(repository: GitRepository, source: str) -> None:
            path = Path(repository.path)
            self.assertTrue(all(not checkout.exists() for checkout in checkouts))
            checkouts.append(path)
            if len(checkouts) == 1:
                path.mkdir(exist_ok=True)
                raise RepositoryCommandError(128, "Connection timed out")
            clone(repository, source)

        def update_remote(repository: GitRepository) -> None:
            nonlocal failed_fetch
            if not failed_fetch:
                failed_fetch = True
                raise RepositoryCommandError(
                    128, "The requested URL returned error: 503"
                )
            fetch(repository)

        with (
            patch.object(
                GitRepository, "clone_from", autospec=True, side_effect=clone_from
            ),
            patch.object(
                GitRepository, "update_remote", autospec=True, side_effect=update_remote
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.notify_branch()
        self.assertEqual(len(checkouts), 3)
        self.assertTrue(all(not checkout.exists() for checkout in checkouts))
        target = self.project.component_set.get(branch="translations")
        self.assertTrue(Path(target.full_path).is_dir())
        self.assertEqual(
            addon.instance.get_addon_activity_logs().get().status,
            AddonActivityLogStatus.SUCCESS,
        )

    @override_settings(CELERY_TASK_EAGER_PROPAGATES=False)
    def test_remote_error_exhausts_retries(self) -> None:
        addon = self.install()
        with (
            patch.object(
                GitRepository,
                "has_remote_branch",
                side_effect=RepositoryCommandError(0, "Timed out"),
            ) as remote,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.notify_branch()
        self.assertEqual(remote.call_count, 4)
        activity = addon.instance.get_addon_activity_logs().get()
        self.assertEqual(activity.status, AddonActivityLogStatus.ERROR)
        self.assertIn("translations", activity.details["result"])
        self.assertIn("4 attempts", activity.details["result"])
        self.assertIn("Timed out", activity.details["result"])

    @override_settings(
        WEBLATE_ADDONS=(*settings.WEBLATE_ADDONS, "weblate.addons.tests.NoOpAddon")
    )
    def test_project_subscriber_receives_branch_event(self) -> None:
        self.install(match="release/*")
        with (
            patch.object(NoOpAddon, "events", {AddonEvent.EVENT_BRANCH_CREATE}),
            patch.object(NoOpAddon, "repo_scope", True),
            patch.object(
                NoOpAddon, "branch_create", return_value={"handled": True}
            ) as handler,
            self.captureOnCommitCallbacks(execute=True),
        ):
            addon = NoOpAddon.create(project=self.project, acting_user=self.user)
            self.notify_branch()
        activity = addon.instance.get_addon_activity_logs().get()
        handler.assert_called_once_with(
            self.component,
            "translations",
            connection_id=self.installation.pk,
            activity_log_id=activity.pk,
        )
        self.assertEqual(activity.details["result"], {"handled": True})

    def test_schedule_only_matching_new_branches(self) -> None:
        with patch.object(dispatch_branch_create, "delay_on_commit") as schedule:
            response = self.notify_branch()
            self.assertEqual(response.json()["status"], "failure")
            self.project.branch_discovery_exclude = "release/private"
            self.project.save(update_fields=["branch_discovery_exclude"])
            addon = self.install(
                match="release/*", exclude="release/old\nrelease/*-preview"
            )
            for ref, flags in (
                ("refs/heads/release/v1", {"created": False}),
                ("refs/heads/release/v1", {"deleted": True}),
                ("refs/tags/release/v1", {}),
                ("refs/heads/feature", {}),
                ("refs/heads/release/v1-preview", {}),
                ("refs/heads/release/old", {}),
                ("refs/heads/release/private", {}),
            ):
                with self.subTest(ref=ref, flags=flags):
                    response = self.notify_branch(ref, **flags)
                    self.assertEqual(response.json()["status"], "failure")
            schedule.assert_not_called()
            self.notify_branch("refs/heads/release/v1")
            schedule.assert_called_once_with(
                self.component.pk,
                branch_repository_scope(self.component),
                "release/v1",
                [addon.instance.pk],
                connection_id=self.installation.pk,
            )
            schedule.reset_mock()
            self.project.enable_hooks = False
            self.project.save(update_fields=["enable_hooks"])
            self.notify_branch("refs/heads/release/v1")
            schedule.assert_not_called()

    def test_schedule_only_loads_owners_with_subscriptions(self) -> None:
        owners = Component.objects.bulk_create(
            [
                Component(
                    project=self.project,
                    name=f"Owner {index}",
                    slug=f"owner-{index}",
                    vcs="github-app",
                    repo=self.repo,
                    source_language_id=self.component.source_language_id,
                )
                for index in range(24)
            ]
        )
        addons = Addon.objects.bulk_create(
            [
                Addon(
                    component=owner,
                    name=BranchDiscoveryAddon.name,
                    repo_scope=True,
                    configuration={"match": "release/*"},
                )
                for owner in owners[::2]
            ]
        )
        Event.objects.bulk_create(
            [
                Event(addon=addon, event=AddonEvent.EVENT_BRANCH_CREATE)
                for addon in addons
            ]
        )
        with (
            patch.object(Component, "from_db", wraps=Component.from_db) as loaded,
            patch.object(dispatch_branch_create, "delay_on_commit") as dispatch,
            self.assertNumQueries(4),
        ):
            schedule_branch_create(
                Component.objects.filter(repo=self.repo),
                "other",
                {self.installation.workspace_id: self.installation.pk},
            )
        self.assertEqual(loaded.call_count, len(addons))
        dispatch.assert_not_called()

    @override_settings(
        WEBLATE_ADDONS=(*settings.WEBLATE_ADDONS, "weblate.addons.tests.NoOpAddon")
    )
    def test_schedule_includes_ancestor_and_sitewide_subscriptions(self) -> None:
        parent = self.component.category
        child = self.create_category(self.project, category=parent)
        leaf = self.create_category(self.project, category=child)
        with self.fixture_actor_context():
            self.component.category = leaf
            self.component.save(update_fields=["category"])
        with (
            patch.object(NoOpAddon, "events", {AddonEvent.EVENT_BRANCH_CREATE}),
            patch.object(NoOpAddon, "repo_scope", True),
            patch.object(dispatch_branch_create, "delay_on_commit") as dispatch,
        ):
            ancestor = NoOpAddon.create(
                category=parent, acting_user=self.user, run=False
            )
            self.notify_branch()
            self.assertEqual(dispatch.call_args.args[3], [ancestor.instance.pk])
            dispatch.reset_mock()
            sitewide = NoOpAddon.create(acting_user=self.user, run=False)
            self.notify_branch()
            self.assertCountEqual(
                dispatch.call_args.args[3], [ancestor.instance.pk, sitewide.instance.pk]
            )

    def test_missing_remote_branch_and_changed_repository(self) -> None:
        addon = self.install()
        scope = branch_repository_scope(self.component)
        with patch(
            "weblate.vcs.git.GitRepository.has_remote_branch", return_value=False
        ) as remote:
            with self.captureOnCommitCallbacks(execute=True):
                dispatch_branch_create(
                    self.component.pk,
                    scope,
                    "missing",
                    [addon.instance.pk],
                    connection_id=self.installation.pk,
                )
            Component.objects.filter(pk=self.component.pk).update(
                repo="https://example.org/other.git"
            )
            with self.captureOnCommitCallbacks(execute=True):
                dispatch_branch_create(
                    self.component.pk,
                    scope,
                    "missing",
                    [addon.instance.pk],
                    connection_id=self.installation.pk,
                )
        remote.assert_called_once_with("missing", timeout=15)
        self.assertFalse(self.project.component_set.filter(branch="missing").exists())
        activity = addon.instance.get_addon_activity_logs().get()
        self.assertEqual(activity.status, AddonActivityLogStatus.SKIPPED)
        self.assertEqual(
            activity.details["reason"], AddonActivityLogReason.TARGET_MISSING
        )


class HooksViewTest(ReusableViewTestCase):
    def setUp(self) -> None:
        super().setUp()
        # Avoid actual repository updates
        self.patcher = patch(
            "weblate.trans.models.component.Component.update_remote_branch"
        )
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    @override_settings(ENABLE_HOOKS=True)
    def test_hook_github_exists(self) -> None:
        # Adjust matching repo
        self.component.repo = "git://github.com/defunkt/github.git"
        self.component.save()
        response = self.client.post(
            reverse("webhook", kwargs={"service": "github"}),
            {"payload": GITHUB_PAYLOAD},
            headers={"x-github-event": "push"},
        )
        self.assertContains(response, "Update triggered")
        component_url = reverse(
            "api:component-detail",
            kwargs={
                "project__slug": self.component.project.slug,
                "slug": self.component.slug,
            },
        )
        self.assertEqual(
            response.json()["updated_components"],
            [f"http://example.com{component_url}"],
        )

        # Check change details display
        change = self.component.change_set.filter(action=ActionEvents.HOOK).get()
        self.assertIn("GitHub", change.get_details_display())
        self.assertIn("http://github.com/defunkt/github", change.get_details_display())
        self.assertIn("main", change.get_details_display())

    @override_settings(ENABLE_HOOKS=True)
    def test_hook_github_new(self) -> None:
        # Adjust matching repo
        self.component.repo = "git://github.com/defunkt/github.git"
        self.component.save()
        response = self.client.post(
            reverse("webhook", kwargs={"service": "github"}),
            {"payload": GITHUB_NEW_PAYLOAD},
            headers={"x-github-event": "push"},
        )
        self.assertContains(response, "Update triggered")

    @override_settings(ENABLE_HOOKS=True)
    def test_hook_gitea(self) -> None:
        # Adjust matching repo
        self.component.repo = "http://localhost:3000/gitea/webhooks.git"
        self.component.save()
        response = self.client.post(
            reverse("webhook", kwargs={"service": "gitea"}), {"payload": GITEA_PAYLOAD}
        )
        self.assertContains(response, "Update triggered")

    @override_settings(ENABLE_HOOKS=True)
    def test_hook_gitea_loopback_ssh_repo_variant(self) -> None:
        # Adjust matching repo
        self.component.repo = "ssh://gitea@localhost:2222/gitea/webhooks"
        self.component.save()
        response = self.client.post(
            reverse("webhook", kwargs={"service": "gitea"}), {"payload": GITEA_PAYLOAD}
        )
        self.assertContains(response, "Update triggered")

    @override_settings(ENABLE_HOOKS=True)
    def test_hook_gitea_malformed_repo_url_no_server_error(self) -> None:
        self.component.repo = "https://example.com/unrelated/project.git"
        self.component.save()
        payload = json.loads(GITEA_PAYLOAD)
        payload["repository"]["clone_url"] = "http://[::1"
        response = self.client.post(
            reverse("webhook", kwargs={"service": "gitea"}),
            {"payload": json.dumps(payload)},
        )
        self.assertContains(
            response, "No matching repositories found!", status_code=202
        )
        self.assertFalse(
            self.component.change_set.filter(action=ActionEvents.HOOK).exists()
        )

    @override_settings(ENABLE_HOOKS=True)
    def test_hook_forgejo(self) -> None:
        # Adjust matching repo
        self.component.repo = "http://localhost:3000/forgejo/webhooks.git"
        self.component.save()
        response = self.client.post(
            reverse("webhook", kwargs={"service": "forgejo"}),
            {"payload": FORGEJO_PAYLOAD},
        )
        self.assertContains(response, "Update triggered")

    @override_settings(ENABLE_HOOKS=True)
    def test_hook_forgejo_test_delivery_no_match(self) -> None:
        # fallback match removed in 2026.9
        self.component.repo = "https://example.com/forgejo/webhooks.git"
        self.component.save()
        response = self.client.post(
            reverse("webhook", kwargs={"service": "forgejo"}),
            {"payload": FORGEJO_PAYLOAD},
        )
        self.assertContains(
            response, "No matching repositories found!", status_code=202
        )
        self.assertFalse(
            self.component.change_set.filter(action=ActionEvents.HOOK).exists()
        )

    @override_settings(ENABLE_HOOKS=True)
    def test_hook_gitea_ssh_user_mismatch_requires_exact_url(self) -> None:
        self.component.repo = "ssh://git@git.example.com/gitea/webhooks.git"
        self.component.save()
        payload = json.loads(GITEA_PAYLOAD)
        payload["repository"]["clone_url"] = (
            "https://git.example.com/gitea/webhooks.git"
        )
        payload["repository"]["html_url"] = "https://git.example.com/gitea/webhooks"
        payload["repository"]["ssh_url"] = (
            "ssh://gitea@git.example.com/gitea/webhooks.git"
        )
        response = self.client.post(
            reverse("webhook", kwargs={"service": "gitea"}),
            {"payload": json.dumps(payload)},
        )
        self.assertContains(
            response, "No matching repositories found!", status_code=202
        )
        self.assertFalse(
            self.component.change_set.filter(action=ActionEvents.HOOK).exists()
        )

        self.component.repo = "https://git.example.com/gitea/webhooks.git"
        self.component.save()
        change_count = self.component.change_set.filter(
            action=ActionEvents.HOOK
        ).count()
        response = self.client.post(
            reverse("webhook", kwargs={"service": "gitea"}),
            {"payload": json.dumps(payload)},
        )
        self.assertContains(response, "Update triggered")
        self.assertEqual(
            change_count + 1,
            self.component.change_set.filter(action=ActionEvents.HOOK).count(),
        )

    @override_settings(ENABLE_HOOKS=True)
    def test_hook_gitea_spoofed_full_name_different_host_no_match(self) -> None:
        self.component.repo = "ssh://git@git.example.com/victim-private/frontend.git"
        self.component.save()
        payload = json.loads(GITEA_PAYLOAD)
        payload["repository"]["full_name"] = "victim-private/frontend"
        payload["repository"]["clone_url"] = (
            "https://attacker.example.net/victim-private/frontend.git"
        )
        payload["repository"]["html_url"] = (
            "https://attacker.example.net/victim-private/frontend"
        )
        payload["repository"]["ssh_url"] = (
            "ssh://git@attacker.example.net/victim-private/frontend.git"
        )
        response = self.client.post(
            reverse("webhook", kwargs={"service": "gitea"}),
            {"payload": json.dumps(payload)},
        )
        self.assertContains(
            response, "No matching repositories found!", status_code=202
        )
        self.assertEqual(response.json()["match_status"]["repository_matches"], 0)
        self.assertFalse(
            self.component.change_set.filter(action=ActionEvents.HOOK).exists()
        )

    @override_settings(ENABLE_HOOKS=True)
    def test_hook_gitee(self) -> None:
        # Adjust matching repo
        self.component.repo = "https://gitee.com/oschina/gitee.git"
        self.component.save()
        response = self.client.post(
            reverse("webhook", kwargs={"service": "gitee"}), {"payload": GITEE_PAYLOAD}
        )
        self.assertContains(response, "Update triggered")

    @override_settings(ENABLE_HOOKS=True)
    def test_hook_github_ping(self) -> None:
        response = self.client.post(
            reverse("webhook", kwargs={"service": "github"}),
            {"payload": '{"zen": "Approachable is better than simple."}'},
        )
        self.assertContains(response, "Hook working", status_code=201)

    @override_settings(ENABLE_HOOKS=True)
    def test_hook_github_ping_no_slash(self) -> None:
        response = self.client.post(
            "/hooks/github",
            {"payload": '{"zen": "Approachable is better than simple."}'},
        )
        self.assertContains(response, "Hook working", status_code=201)

    @override_settings(ENABLE_HOOKS=True)
    def test_hook_github_auth(self) -> None:
        # Adjust matching repo
        self.component.repo = (
            "https://user:pwd@github.com/defunkt/github.git"  # kingfisher:ignore
        )
        self.component.save()
        response = self.client.post(
            reverse("webhook", kwargs={"service": "github"}),
            {"payload": GITHUB_PAYLOAD},
            headers={"x-github-event": "push"},
        )
        self.assertContains(response, "Update triggered")

    @override_settings(ENABLE_HOOKS=True)
    def test_hook_github_path_is_not_userinfo(self) -> None:
        Component.objects.filter(pk=self.component.pk).update(
            repo="https://git.example.net/mirrors/@github.com/defunkt/github.git"
        )
        with patch("weblate.trans.views.hooks.perform_update.delay") as enqueue:
            response = self.client.post(
                reverse("webhook", kwargs={"service": "github"}),
                {"payload": GITHUB_NEW_PAYLOAD},
                headers={"x-github-event": "push"},
            )

        self.assertContains(
            response, "No matching repositories found!", status_code=202
        )
        self.assertNotContains(response, self.component.full_slug, status_code=202)
        self.assertEqual(
            response.json()["match_status"],
            {
                "repository_matches": 0,
                "branch_matches": 0,
                "enabled_hook_matches": 0,
            },
        )
        enqueue.assert_not_called()
        self.assertFalse(
            self.component.change_set.filter(action=ActionEvents.HOOK).exists()
        )

    def test_hook_repository_credential_variants(self) -> None:
        cases = (
            ("https://user%40team:p%2Fq@host.example:8443/org/a.git", True),
            ("https://user@other.example:8443/org/a.git", False),
            ("https://user@host.example/org/a.git", False),
            ("https://user@host.example:8443/org/b.git", False),
            ("https://other.example?repo=@host.example:8443/org/a.git", False),
            ("https://other.example#@host.example:8443/org/a.git", False),
        )
        target = "https://host.example:8443/org/a.git"
        component = Component.objects.filter(pk=self.component.pk)
        for configured, expected in cases:
            with self.subTest(configured=configured):
                component.update(repo=configured)
                self.assertEqual(
                    get_hook_components([target]).filter(pk=self.component.pk).exists(),
                    expected,
                )

        configured = "http://user@host.example/org/a.git"
        component.update(repo=configured)
        self.assertTrue(
            get_hook_components(["http://host.example/org/a.git"])
            .filter(pk=self.component.pk)
            .exists()
        )
        self.assertFalse(
            get_hook_components(["http://host.example/org/a.git"], exact_match=True)
            .filter(pk=self.component.pk)
            .exists()
        )
        self.assertTrue(
            get_hook_components([configured], exact_match=True)
            .filter(pk=self.component.pk)
            .exists()
        )

    def test_hook_repository_malformed_credential_variant(self) -> None:
        Component.objects.filter(pk=self.component.pk).update(repo="http://user@[::1")
        self.assertFalse(
            get_hook_components(["http://[::1"]).filter(pk=self.component.pk).exists()
        )

    @override_settings(ENABLE_HOOKS=True)
    def test_hook_github_trailing_slash(self) -> None:
        self.component.repo = "git://github.com/defunkt/github.git/"
        self.component.save()
        response = self.client.post(
            reverse("webhook", kwargs={"service": "github"}),
            {"payload": GITHUB_PAYLOAD},
            headers={"x-github-event": "push"},
        )
        self.assertContains(response, "Update triggered")

    @override_settings(ENABLE_HOOKS=True)
    def test_hook_github_disabled(self) -> None:
        # Adjust matching repo
        self.component.repo = "git://github.com/defunkt/github.git"
        self.component.save()
        self.project.enable_hooks = False
        self.project.save()
        response = self.client.post(
            reverse("webhook", kwargs={"service": "github"}),
            {"payload": GITHUB_PAYLOAD},
            headers={"x-github-event": "push"},
        )
        self.assertContains(
            response, "No matching repositories found!", status_code=202
        )

    @override_settings(ENABLE_HOOKS=True)
    def test_hook_github(self) -> None:
        response = self.client.post(
            reverse("webhook", kwargs={"service": "github"}),
            {"payload": GITHUB_PAYLOAD},
            headers={"x-github-event": "push"},
        )
        self.assertContains(
            response, "No matching repositories found!", status_code=202
        )

    @override_settings(ENABLE_HOOKS=True)
    def test_hook_gitlab(self) -> None:
        response = self.client.post(
            reverse("webhook", kwargs={"service": "gitlab"}),
            GITLAB_PAYLOAD,
            content_type="application/json",
        )
        self.assertContains(
            response, "No matching repositories found!", status_code=202
        )

    @override_settings(ENABLE_HOOKS=True)
    def test_hook_bitbucket_ping(self) -> None:
        response = self.client.post(
            reverse("webhook", kwargs={"service": "bitbucket"}),
            {"payload": '{"foo": "bar"}'},
            headers={"x-event-key": "diagnostics:ping"},
        )
        self.assertContains(response, "Hook working", status_code=201)

    @override_settings(ENABLE_HOOKS=True)
    def test_hook_bitbucket_git(self) -> None:
        response = self.client.post(
            reverse("webhook", kwargs={"service": "bitbucket"}),
            {"payload": BITBUCKET_PAYLOAD_GIT},
            headers={"x-event-key": "repo:push"},
        )
        self.assertContains(
            response, "No matching repositories found!", status_code=202
        )

    @override_settings(ENABLE_HOOKS=True)
    def test_hook_bitbucket_rejects_excess_clone_links(self) -> None:
        payload = json.loads(BITBUCKET_PAYLOAD_SERVER)
        payload["repository"]["links"]["clone"] = [
            {"href": f"https://example.invalid/{index}", "name": "http"}
            for index in range(HOOK_MAX_REPOSITORY_URLS + 1)
        ]
        with patch("weblate.trans.views.hooks.get_hook_components") as components:
            response = self.client.post(
                reverse("webhook", kwargs={"service": "bitbucket"}),
                {"payload": json.dumps(payload)},
                headers={"x-event-key": "repo:refs_changed"},
            )
        self.assertContains(response, "Too many repository URLs", status_code=400)
        components.assert_not_called()

    @override_settings(ENABLE_HOOKS=True)
    def test_hook_rejects_excess_repository_urls_from_handler(self) -> None:
        service_data = {
            "service_long_name": "Test",
            "repo_url": "https://example.invalid/repository",
            "repos": [
                f"https://example.invalid/{index}"
                for index in range(HOOK_MAX_REPOSITORY_URLS + 1)
            ],
            "branch": "main",
            "full_name": "example/repository",
        }
        with (
            patch.dict(HOOK_HANDLERS, {"github": lambda _data, _request: service_data}),
            patch("weblate.trans.views.hooks.get_hook_components") as components,
        ):
            response = self.client.post(
                reverse("webhook", kwargs={"service": "github"}),
                {"payload": GITHUB_PAYLOAD},
            )
        self.assertContains(response, "Too many repository URLs", status_code=400)
        components.assert_not_called()

    @override_settings(ENABLE_HOOKS=True)
    def test_hook_bitbucket_hg(self) -> None:
        response = self.client.post(
            reverse("webhook", kwargs={"service": "bitbucket"}),
            {"payload": BITBUCKET_PAYLOAD_HG},
            headers={"x-event-key": "repo:push"},
        )
        self.assertContains(
            response, "No matching repositories found!", status_code=202
        )

    @override_settings(ENABLE_HOOKS=True)
    def test_hook_bitbucket_hg_no_commit(self) -> None:
        response = self.client.post(
            reverse("webhook", kwargs={"service": "bitbucket"}),
            {"payload": BITBUCKET_PAYLOAD_HG_NO_COMMIT},
            headers={"x-event-key": "repo:push"},
        )
        self.assertContains(
            response, "No matching repositories found!", status_code=202
        )

    @override_settings(ENABLE_HOOKS=True)
    def test_hook_bitbucket_webhook(self) -> None:
        response = self.client.post(
            reverse("webhook", kwargs={"service": "bitbucket"}),
            {"payload": BITBUCKET_PAYLOAD_WEBHOOK},
            headers={"x-event-key": "repo:push"},
        )
        self.assertContains(
            response, "No matching repositories found!", status_code=202
        )

    @override_settings(ENABLE_HOOKS=True)
    def test_hook_bitbucket_hosted(self) -> None:
        response = self.client.post(
            reverse("webhook", kwargs={"service": "bitbucket"}),
            {"payload": BITBUCKET_PAYLOAD_HOSTED},
            headers={"x-event-key": "repo:push"},
        )
        self.assertContains(
            response, "No matching repositories found!", status_code=202
        )

    @override_settings(ENABLE_HOOKS=True)
    def test_hook_bitbucket_webhook_closed(self) -> None:
        response = self.client.post(
            reverse("webhook", kwargs={"service": "bitbucket"}),
            {"payload": BITBUCKET_PAYLOAD_WEBHOOK_CLOSED},
            headers={"x-event-key": "repo:push"},
        )
        self.assertContains(
            response, "No matching repositories found!", status_code=202
        )

    @override_settings(ENABLE_HOOKS=True)
    def test_hook_skips_linked_components(self) -> None:
        owner = self.component
        project = self.create_project(name="Linked project", slug="linked-project")
        linked = self.create_po(project=project, name="Linked")
        repo = owner.get_repo_link_url()
        Component.objects.filter(pk=linked.pk).update(
            repo=repo, linked_component=owner, branch="", push=""
        )
        service_data = {
            "service_long_name": "GitHub",
            "repo_url": repo,
            "repos": [repo],
            "branch": None,
            "full_name": owner.full_slug,
        }

        for vcs in ("git", "github-app"):
            with (
                self.subTest(vcs=vcs),
                patch.dict(
                    HOOK_HANDLERS, {"github": lambda _data, _request: service_data}
                ),
                patch("weblate.trans.views.hooks.perform_update.delay") as enqueue,
            ):
                Component.objects.filter(pk=owner.pk).update(vcs=vcs)
                response = self.client.post(
                    reverse("webhook", kwargs={"service": "github"}),
                    {"payload": GITHUB_PAYLOAD},
                )

                self.assertContains(
                    response, "No matching repositories found!", status_code=202
                )
                self.assertEqual(
                    response.json()["match_status"],
                    {
                        "repository_matches": 0,
                        "branch_matches": 0,
                        "enabled_hook_matches": 0,
                    },
                )
                enqueue.assert_not_called()
                self.assertFalse(
                    linked.change_set.filter(action=ActionEvents.HOOK).exists()
                )

    @override_settings(ENABLE_HOOKS=True)
    def test_unauthenticated_hooks_skip_github_app_components(self) -> None:
        hook_cases = [
            ("azure", AZURE_PAYLOAD_NEW, {}),
            ("bitbucket", BITBUCKET_PAYLOAD_GIT, {"x-event-key": "repo:push"}),
            ("forgejo", FORGEJO_PAYLOAD, {}),
            ("gitea", GITEA_PAYLOAD, {}),
            ("gitee", GITEE_PAYLOAD, {}),
            ("github", GITHUB_NEW_PAYLOAD, {"x-github-event": "push"}),
            ("gitlab", GITLAB_PAYLOAD, {}),
            ("pagure", PAGURE_PAYLOAD, {}),
        ]
        regular = self.component
        integrated = self.create_po(name="Integrated", project=self.project)

        for service, payload, headers in hook_cases:
            with self.subTest(service=service):
                service_data = HOOK_HANDLERS[service](json.loads(payload), None)
                self.assertIsNotNone(service_data)
                if service_data is None:
                    continue
                repo = service_data["repos"][0]
                branch = service_data["branch"] or "main"

                for component, vcs in ((integrated, "github-app"), (regular, "git")):
                    component.change_set.filter(action=ActionEvents.HOOK).delete()
                    type(component).objects.filter(pk=component.pk).update(
                        repo=repo, vcs=vcs, branch=branch
                    )
                    component.refresh_from_db()

                url = reverse("webhook", kwargs={"service": service})
                if service == "gitlab":
                    response = self.client.post(
                        url,
                        payload,
                        content_type="application/json",
                        headers=headers,
                    )
                else:
                    response = self.client.post(
                        url, {"payload": payload}, headers=headers
                    )

                self.assertEqual(response.status_code, 200)
                message = response.json()["message"]
                self.assertIn(regular.full_slug, message)
                self.assertNotIn(integrated.full_slug, message)
                self.assertTrue(
                    regular.change_set.filter(action=ActionEvents.HOOK).exists()
                )
                self.assertFalse(
                    integrated.change_set.filter(action=ActionEvents.HOOK).exists()
                )

    @override_settings(ENABLE_HOOKS=False)
    def test_disabled(self) -> None:
        """Test for hooks disabling."""
        response = self.client.post(
            reverse("webhook", kwargs={"service": "github"}),
            {"payload": GITHUB_PAYLOAD},
        )
        self.assertEqual(response.status_code, 405)
        response = self.client.post(
            reverse("webhook", kwargs={"service": "gitlab"}),
            GITLAB_PAYLOAD,
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 405)
        response = self.client.post(
            reverse("webhook", kwargs={"service": "bitbucket"}),
            {"payload": BITBUCKET_PAYLOAD_GIT},
        )
        self.assertEqual(response.status_code, 405)

    @override_settings(ENABLE_HOOKS=True)
    def test_wrong_payload_github(self) -> None:
        """Test for invalid payloads with github."""
        # missing
        response = self.client.post(reverse("webhook", kwargs={"service": "github"}))
        self.assertContains(response, "This field is required.", status_code=400)
        # wrong
        response = self.client.post(
            reverse("webhook", kwargs={"service": "github"}), {"payload": "XX"}
        )
        self.assertContains(response, "Value must be valid JSON.", status_code=400)
        # missing data
        response = self.client.post(
            reverse("webhook", kwargs={"service": "github"}), {"payload": "{}"}
        )
        self.assertContains(response, "Invalid data in json payload!", status_code=400)
        # wrong JSON type
        response = self.client.post(
            reverse("webhook", kwargs={"service": "github"}), {"payload": "[]"}
        )
        self.assertContains(response, "Invalid data in json payload!", status_code=400)
        # application/x-www-form-urlencoded
        response = self.client.post(
            reverse("webhook", kwargs={"service": "github"}),
            urlencode({"payload": "{}"}),
            content_type="application/x-www-form-urlencoded",
        )
        self.assertContains(response, "Invalid data in json payload!", status_code=400)

    @override_settings(ENABLE_HOOKS=True)
    def test_wrong_payload_gitlab(self) -> None:
        """Test for invalid payloads with gitlab."""
        # missing
        response = self.client.post(reverse("webhook", kwargs={"service": "gitlab"}))
        self.assertContains(response, "This field is required.", status_code=400)
        # missing content-type header
        response = self.client.post(
            reverse("webhook", kwargs={"service": "gitlab"}), {"payload": "anything"}
        )
        self.assertContains(response, "Value must be valid JSON.", status_code=400)
        # wrong
        response = self.client.post(
            reverse("webhook", kwargs={"service": "gitlab"}),
            "xx",
            content_type="application/json",
        )
        self.assertContains(response, "JSON parse error", status_code=400)
        # wrong JSON type
        response = self.client.post(
            reverse("webhook", kwargs={"service": "gitlab"}),
            "[42]",
            content_type="application/json",
        )
        self.assertContains(response, "Invalid data in json payload!", status_code=400)
        # missing params
        response = self.client.post(
            reverse("webhook", kwargs={"service": "gitlab"}),
            '{"other":42}',
            content_type="application/json",
        )
        self.assertContains(response, "Hook working", status_code=201)
        # missing data
        response = self.client.post(
            reverse("webhook", kwargs={"service": "gitlab"}),
            "{}",
            content_type="application/json",
        )
        self.assertContains(response, "Invalid data in json payload!", status_code=400)

    @override_settings(ENABLE_HOOKS=True)
    def test_hook_pagure(self) -> None:
        response = self.client.post(
            reverse("webhook", kwargs={"service": "pagure"}),
            {"payload": PAGURE_PAYLOAD},
        )
        self.assertContains(
            response, "No matching repositories found!", status_code=202
        )

        # missing data
        response = self.client.post(
            reverse("webhook", kwargs={"service": "gitlab"}),
            '{"msg": ""}',
            content_type="application/json",
        )
        self.assertContains(response, "Hook working", status_code=201)


class HookBackendTestCase(SimpleTestCase, ABC):
    hook: str = ""

    def assert_hook(self, payload, expected) -> None:
        handler = HOOK_HANDLERS[self.hook]
        result = handler(json.loads(payload), None)
        if result:
            result["repos"] = sorted(result["repos"])
        if expected:
            expected["repos"] = sorted(expected["repos"])
        self.maxDiff = None
        self.assertEqual(expected, result)

    @abstractmethod
    def test_git(self) -> None:
        raise NotImplementedError


class GitHubBackendTest(HookBackendTestCase):
    hook = "github"

    def test_git(self) -> None:
        self.assert_hook(
            GITHUB_NEW_PAYLOAD.replace("defunkt/github", "defunkt/git.hub"),
            {
                "branch": "main",
                "full_name": "defunkt/github",
                "repo_url": "http://github.com/defunkt/git.hub",
                "repos": [
                    "git://github.com/defunkt/git.hub.git",
                    "git://github.com/defunkt/git.hub",
                    "git@github.com:defunkt/git.hub.git",
                    "git@github.com:defunkt/git.hub",
                    "http://github.com/defunkt/git.hub",
                    "https://github.com/defunkt/git.hub",
                    "https://github.com/defunkt/git.hub.git",
                ],
                "service_long_name": "GitHub",
                "exclude_component_vcs": ["github-app"],
            },
        )


class BitbucketBackendTest(HookBackendTestCase):
    hook = "bitbucket"

    def test_git(self) -> None:
        self.assert_hook(
            BITBUCKET_PAYLOAD_GIT,
            {
                "branch": "main",
                "full_name": "marcus/project-x",
                "repo_url": "https://bitbucket.org/marcus/project-x/",
                "repos": [
                    "ssh://git@bitbucket.org/marcus/project-x.git",
                    "ssh://git@bitbucket.org/marcus/project-x",
                    "git@bitbucket.org:marcus/project-x.git",
                    "git@bitbucket.org:marcus/project-x",
                    "https://bitbucket.org/marcus/project-x.git",
                    "https://bitbucket.org/marcus/project-x",
                ],
                "service_long_name": "Bitbucket",
            },
        )

    def test_hg(self) -> None:
        self.assert_hook(
            BITBUCKET_PAYLOAD_HG,
            {
                "branch": "featureA",
                "full_name": "marcus/project-x",
                "repo_url": "https://bitbucket.org/marcus/project-x/",
                "repos": [
                    "https://bitbucket.org/marcus/project-x",
                    "ssh://hg@bitbucket.org/marcus/project-x",
                    "hg::ssh://hg@bitbucket.org/marcus/project-x",
                    "hg::https://bitbucket.org/marcus/project-x",
                ],
                "service_long_name": "Bitbucket",
            },
        )

    def test_hg_no_commit(self) -> None:
        self.assert_hook(
            BITBUCKET_PAYLOAD_HG_NO_COMMIT,
            {
                "branch": None,
                "full_name": "marcus/project-x",
                "repo_url": "https://bitbucket.org/marcus/project-x/",
                "repos": [
                    "https://bitbucket.org/marcus/project-x",
                    "ssh://hg@bitbucket.org/marcus/project-x",
                    "hg::ssh://hg@bitbucket.org/marcus/project-x",
                    "hg::https://bitbucket.org/marcus/project-x",
                ],
                "service_long_name": "Bitbucket",
            },
        )

    def test_webhook(self) -> None:
        self.assert_hook(
            BITBUCKET_PAYLOAD_WEBHOOK,
            {
                "branch": "name-of-branch",
                "full_name": "team_name/repo_name",
                "repo_url": "https://api.bitbucket.org/bitbucket/bitbucket",
                "repos": [
                    "ssh://git@api.bitbucket.org/team_name/repo_name.git",
                    "ssh://git@bitbucket.org/team_name/repo_name.git",
                    "git@api.bitbucket.org:team_name/repo_name.git",
                    "git@bitbucket.org:team_name/repo_name.git",
                    "https://api.bitbucket.org/team_name/repo_name.git",
                    "https://bitbucket.org/team_name/repo_name.git",
                    "ssh://git@api.bitbucket.org/team_name/repo_name",
                    "ssh://git@bitbucket.org/team_name/repo_name",
                    "git@api.bitbucket.org:team_name/repo_name",
                    "git@bitbucket.org:team_name/repo_name",
                    "https://api.bitbucket.org/team_name/repo_name",
                    "https://bitbucket.org/team_name/repo_name",
                    "https://api.bitbucket.org/team_name/repo_name",
                    "https://bitbucket.org/team_name/repo_name",
                    "ssh://hg@api.bitbucket.org/team_name/repo_name",
                    "ssh://hg@bitbucket.org/team_name/repo_name",
                    "hg::ssh://hg@api.bitbucket.org/team_name/repo_name",
                    "hg::ssh://hg@bitbucket.org/team_name/repo_name",
                    "hg::https://api.bitbucket.org/team_name/repo_name",
                    "hg::https://bitbucket.org/team_name/repo_name",
                ],
                "service_long_name": "Bitbucket",
            },
        )

    def test_hosted(self) -> None:
        self.assert_hook(
            BITBUCKET_PAYLOAD_HOSTED,
            {
                "branch": "develop",
                "full_name": "~DSNOECK/weblate-training",
                "repo_url": "https://example.com/weblate-training/browse",
                "repos": [
                    "ssh://git@bitbucket.org/~DSNOECK/weblate-training.git",
                    "ssh://git@example.com/~DSNOECK/weblate-training.git",
                    "git@bitbucket.org:~DSNOECK/weblate-training.git",
                    "git@example.com:~DSNOECK/weblate-training.git",
                    "https://bitbucket.org/~DSNOECK/weblate-training.git",
                    "https://example.com/~DSNOECK/weblate-training.git",
                    "ssh://git@bitbucket.org/~DSNOECK/weblate-training",
                    "ssh://git@example.com/~DSNOECK/weblate-training",
                    "git@bitbucket.org:~DSNOECK/weblate-training",
                    "git@example.com:~DSNOECK/weblate-training",
                    "https://bitbucket.org/~DSNOECK/weblate-training",
                    "https://example.com/~DSNOECK/weblate-training",
                    "https://bitbucket.org/~DSNOECK/weblate-training",
                    "https://example.com/~DSNOECK/weblate-training",
                    "ssh://hg@bitbucket.org/~DSNOECK/weblate-training",
                    "ssh://hg@example.com/~DSNOECK/weblate-training",
                    "hg::ssh://hg@bitbucket.org/~DSNOECK/weblate-training",
                    "hg::ssh://hg@example.com/~DSNOECK/weblate-training",
                    "hg::https://bitbucket.org/~DSNOECK/weblate-training",
                    "hg::https://example.com/~DSNOECK/weblate-training",
                ],
                "service_long_name": "Bitbucket",
            },
        )

    def test_merge(self) -> None:
        self.assert_hook(
            BITBUCKET_PAYLOAD_MERGED,
            {
                "service_long_name": "Bitbucket",
                "repo_url": "https://api.bitbucket.org/bitbucket/bitbucket",
                "repos": [
                    "git@api.bitbucket.org:team_name/repo_name",
                    "git@api.bitbucket.org:team_name/repo_name.git",
                    "git@bitbucket.org:team_name/repo_name",
                    "git@bitbucket.org:team_name/repo_name.git",
                    "hg::https://api.bitbucket.org/team_name/repo_name",
                    "hg::https://bitbucket.org/team_name/repo_name",
                    "hg::ssh://hg@api.bitbucket.org/team_name/repo_name",
                    "hg::ssh://hg@bitbucket.org/team_name/repo_name",
                    "https://api.bitbucket.org/team_name/repo_name",
                    "https://api.bitbucket.org/team_name/repo_name",
                    "https://api.bitbucket.org/team_name/repo_name.git",
                    "https://bitbucket.org/team_name/repo_name",
                    "https://bitbucket.org/team_name/repo_name",
                    "https://bitbucket.org/team_name/repo_name.git",
                    "ssh://git@api.bitbucket.org/team_name/repo_name",
                    "ssh://git@api.bitbucket.org/team_name/repo_name.git",
                    "ssh://git@bitbucket.org/team_name/repo_name",
                    "ssh://git@bitbucket.org/team_name/repo_name.git",
                    "ssh://hg@api.bitbucket.org/team_name/repo_name",
                    "ssh://hg@bitbucket.org/team_name/repo_name",
                ],
                "branch": "target",
                "full_name": "team_name/repo_name",
            },
        )

    def test_merge_server(self) -> None:
        self.assert_hook(
            BITBUCKET_PAYLOAD_SERVER_MERGED,
            {
                "service_long_name": "Bitbucket",
                "repo_url": "https://example.com/projects/WLT/repos/locre/browse",
                "repos": [
                    "https://example.com/scm/wlt/locre.git",
                    "ssh://git@example.com:7999/wlt/locre.git",
                ],
                "branch": None,
                "full_name": "WLT/locre",
            },
        )

    def test_webhook_closed(self) -> None:
        self.assert_hook(
            BITBUCKET_PAYLOAD_WEBHOOK_CLOSED,
            {
                "branch": "name-of-branch",
                "full_name": "team_name/repo_name",
                "repo_url": "https://api.bitbucket.org/bitbucket/bitbucket",
                "repos": [
                    "ssh://git@api.bitbucket.org/team_name/repo_name.git",
                    "ssh://git@bitbucket.org/team_name/repo_name.git",
                    "git@api.bitbucket.org:team_name/repo_name.git",
                    "git@bitbucket.org:team_name/repo_name.git",
                    "https://api.bitbucket.org/team_name/repo_name.git",
                    "https://bitbucket.org/team_name/repo_name.git",
                    "ssh://git@api.bitbucket.org/team_name/repo_name",
                    "ssh://git@bitbucket.org/team_name/repo_name",
                    "git@api.bitbucket.org:team_name/repo_name",
                    "git@bitbucket.org:team_name/repo_name",
                    "https://api.bitbucket.org/team_name/repo_name",
                    "https://bitbucket.org/team_name/repo_name",
                    "https://api.bitbucket.org/team_name/repo_name",
                    "https://bitbucket.org/team_name/repo_name",
                    "ssh://hg@api.bitbucket.org/team_name/repo_name",
                    "ssh://hg@bitbucket.org/team_name/repo_name",
                    "hg::ssh://hg@api.bitbucket.org/team_name/repo_name",
                    "hg::ssh://hg@bitbucket.org/team_name/repo_name",
                    "hg::https://api.bitbucket.org/team_name/repo_name",
                    "hg::https://bitbucket.org/team_name/repo_name",
                ],
                "service_long_name": "Bitbucket",
            },
        )

    def test_server(self) -> None:
        self.assert_hook(
            BITBUCKET_PAYLOAD_SERVER,
            {
                "branch": "main",
                "full_name": "SANDPIT/my-repo",
                "repo_url": "https://example.com/projects/SANDPIT/repos/my-repo/browse",
                "repos": [
                    "https://example.com/scm/sandpit/my-repo.git",
                    "ssh://git@example.com:7999/sandpit/my-repo.git",
                ],
                "service_long_name": "Bitbucket",
            },
        )


class AzureBackendTest(HookBackendTestCase):
    hook = "azure"

    def test_ping(self) -> None:
        self.assert_hook('{"diagnostics": "ping"}', None)

    def test_git_old(self) -> None:
        url = "https://My-Org2.visualstudio.com/c/_git/ATEST"
        self.assert_hook(
            AZURE_PAYLOAD_OLD,
            {
                "branch": "main",
                "full_name": "ATEST",
                "repo_url": url,
                "repos": [
                    "https://dev.azure.com/My-Org2/c/_git/ATEST",
                    (
                        "https://dev.azure.com/My-Org2/be9b3917-87e6-42a4-a549-2bc06a7a878f/"
                        "_git/278d5cd2-584d-4b63-824a-2ba458937249"
                    ),
                    "git@ssh.dev.azure.com:v3/My-Org2/c/ATEST",
                    url,
                    "My-Org2@vs-ssh.visualstudio.com:v3/My-Org2/c/ATEST",
                ],
                "service_long_name": "Azure",
            },
        )

    def test_git(self) -> None:
        self.assert_hook(
            AZURE_PAYLOAD_NEW,
            {
                "branch": "feat/localization",
                "full_name": "ATEST",
                "repo_url": "https://dev.azure.com/f/p/_git/ATEST",
                "repos": [
                    "https://dev.azure.com/f/p/_git/ATEST",
                    (
                        "https://dev.azure.com/f/be9b3917-87e6-42a4-a549-2bc06a7a878f/"
                        "_git/278d5cd2-584d-4b63-824a-2ba458937249"
                    ),
                    "git@ssh.dev.azure.com:v3/f/p/ATEST",
                    "https://f.visualstudio.com/p/_git/ATEST",
                    "f@vs-ssh.visualstudio.com:v3/f/p/ATEST",
                ],
                "service_long_name": "Azure",
            },
        )

    def test_git_spaces(self) -> None:
        self.assert_hook(
            AZURE_PAYLOAD_SPACES,
            {
                "branch": "dev",
                "full_name": "My-Fe-App",
                "repo_url": "https://dev.azure.com/MyOrg/My%20Special%20Shop/_git/My-Fe-App",
                "repos": [
                    "MyOrg@vs-ssh.visualstudio.com:v3/MyOrg/NextGen B2B Shop/My-Fe-App",
                    "MyOrg@vs-ssh.visualstudio.com:v3/MyOrg/NextGen%20B2B%20Shop/My-Fe-App",
                    "git@ssh.dev.azure.com:v3/MyOrg/NextGen B2B Shop/My-Fe-App",
                    "git@ssh.dev.azure.com:v3/MyOrg/NextGen%20B2B%20Shop/My-Fe-App",
                    "https://MyOrg.visualstudio.com/NextGen B2B Shop/_git/My-Fe-App",
                    "https://MyOrg.visualstudio.com/NextGen%20B2B%20Shop/_git/My-Fe-App",
                    "https://dev.azure.com/MyOrg/8efced88-c100-41a3-96ca-ee29eb1f877a/_git/8efced88-c100-41a3-96ca-ee29eb1f877a",
                    "https://dev.azure.com/MyOrg/8efced88-c100-41a3-96ca-ee29eb1f877a/_git/8efced88-c100-41a3-96ca-ee29eb1f877a",
                    "https://dev.azure.com/MyOrg/NextGen B2B Shop/_git/My-Fe-App",
                    "https://dev.azure.com/MyOrg/NextGen%20B2B%20Shop/_git/My-Fe-App",
                ],
                "service_long_name": "Azure",
            },
        )

    def test_git_fallback(self) -> None:
        http_url = "https://devops.azure.com/f/p/_git/ATEST"
        self.assert_hook(
            AZURE_PAYLOAD_FALLBACK,
            {
                "branch": "feat/localization",
                "full_name": "ATEST",
                "repo_url": http_url,
                "repos": [http_url],
                "service_long_name": "Azure",
            },
        )


class ValidateFullNameTest(SimpleTestCase):
    """Test the validate_full_name function."""

    def test_validate_full_name_valid(self) -> None:
        """Test valid full_name formats."""
        self.assertTrue(validate_full_name("owner/repo"))
        self.assertTrue(validate_full_name("organization/project"))
        self.assertTrue(validate_full_name("user/repository-name"))
        self.assertTrue(validate_full_name("long-owner/long-repo-name"))
        self.assertTrue(validate_full_name("a/bcd"))
        self.assertTrue(validate_full_name("/owner/repo/"))

    def test_validate_full_name_too_short(self) -> None:
        """Test full_name with short repository name."""
        self.assertFalse(validate_full_name("a/b"))  # 3 chars
        self.assertFalse(validate_full_name("ab/c"))  # 4 chars
        self.assertFalse(validate_full_name("owner/a"))
        self.assertFalse(validate_full_name("owner/ab"))
        self.assertFalse(validate_full_name("owner/a.git"))

    def test_validate_full_name_no_slash(self) -> None:
        """Test full_name without slash."""
        self.assertFalse(validate_full_name("noslash"))
        self.assertFalse(validate_full_name("repository"))
        self.assertFalse(validate_full_name("/repository/"))

    def test_validate_full_name_empty(self) -> None:
        """Test empty full_name."""
        self.assertFalse(validate_full_name(""))

    def test_validate_full_name_none(self) -> None:
        """Test missing full_name."""
        self.assertFalse(validate_full_name(None))

    def test_validate_full_name_multiple_slashes(self) -> None:
        """Test full_name with multiple slashes (still valid)."""
        self.assertTrue(validate_full_name("org/project/repo"))
        self.assertTrue(validate_full_name("user/sub/project"))
        self.assertFalse(validate_full_name("org//repo"))


class GiteaLikeRepoVariantsTest(SimpleTestCase):
    """Test exact repository URL variants for Gitea-like payloads."""

    def test_gitea_like_repo_variants_include_same_host_ssh_forms(self) -> None:
        repos = gitea_like_repo_variants(
            "http://localhost:3000/forgejo/webhooks.git",
            "ssh://forgejo@git.example.com/forgejo/webhooks.git",
            "http://localhost:3000/forgejo/webhooks",
            "forgejo/webhooks",
        )

        self.assertIn("forgejo@git.example.com:forgejo/webhooks.git", repos)
        self.assertIn("forgejo@git.example.com:forgejo/webhooks", repos)
        self.assertIn("ssh://forgejo@git.example.com/forgejo/webhooks.git", repos)
        self.assertIn("ssh://forgejo@git.example.com/forgejo/webhooks", repos)
        self.assertNotIn("git@localhost:forgejo/webhooks.git", repos)
        self.assertNotIn("git@git.example.com:forgejo/webhooks.git", repos)
        self.assertNotIn("forgejo@localhost:forgejo/webhooks.git", repos)
        self.assertEqual(len(repos), len(set(repos)))

    def test_gitea_like_repo_variants_preserve_ssh_port(self) -> None:
        repos = gitea_like_repo_variants(
            "http://localhost:3000/forgejo/webhooks.git",
            "ssh://forgejo@localhost:2222/forgejo/webhooks.git",
            "http://localhost:3000/forgejo/webhooks",
            "forgejo/webhooks",
        )

        self.assertIn("ssh://forgejo@localhost:2222/forgejo/webhooks.git", repos)
        self.assertIn("ssh://forgejo@localhost:2222/forgejo/webhooks", repos)
        self.assertNotIn("forgejo@localhost:forgejo/webhooks.git", repos)

    def test_gitea_like_repo_variants_skip_mismatched_path(self) -> None:
        repos = gitea_like_repo_variants(
            "http://localhost:3000/forgejo/webhooks.git",
            "ssh://forgejo@git.example.com/other/project.git",
            "http://localhost:3000/forgejo/webhooks",
            "forgejo/webhooks",
        )

        self.assertNotIn("forgejo@git.example.com:forgejo/webhooks.git", repos)
        self.assertNotIn("ssh://forgejo@git.example.com/forgejo/webhooks.git", repos)

    def test_gitea_like_repo_variants_skip_invalid_full_name(self) -> None:
        repos = gitea_like_repo_variants(
            "http://localhost:3000/webhooks.git",
            "ssh://forgejo@localhost:2222/webhooks.git",
            "http://localhost:3000/webhooks",
            "webhooks",
        )

        self.assertEqual(
            repos,
            [
                "http://localhost:3000/webhooks.git",
                "ssh://forgejo@localhost:2222/webhooks.git",
                "http://localhost:3000/webhooks",
            ],
        )

    def test_gitea_like_repo_variants_skip_malformed_urls(self) -> None:
        repos = gitea_like_repo_variants(
            "http://[::1",
            "ssh://[::1",
            "http://[::1",
            "forgejo/webhooks",
        )

        self.assertEqual(
            repos,
            [
                "http://[::1",
                "ssh://[::1",
            ],
        )


class NormalizeBranchRefTest(SimpleTestCase):
    """Test branch ref normalization."""

    def test_normalize_branch_ref(self) -> None:
        """Test standard branch ref normalization."""
        self.assertEqual(normalize_branch_ref("refs/heads/main"), "main")

    def test_normalize_branch_ref_none(self) -> None:
        """Test missing branch ref."""
        with self.assertRaises(HookPayloadError) as cm:
            normalize_branch_ref(None)
        self.assertIn("Missing ref in payload", str(cm.exception))

    def test_normalize_branch_ref_invalid_type(self) -> None:
        """Test invalid branch ref type."""
        with self.assertRaises(HookPayloadError) as cm:
            normalize_branch_ref(123)  # type: ignore[arg-type]
        self.assertIn("Missing ref in payload", str(cm.exception))


class HookSerializerTest(SimpleTestCase):
    """Test serializer-backed webhook payload validation."""

    def test_extract_payload_parses_json_object(self) -> None:
        payload = QueryDict("payload=%7B%22ref%22%3A+%22main%22%7D")
        self.assertEqual(
            extract_payload(payload),
            {"ref": "main"},
        )

    def test_extract_payload_rejects_invalid_json(self) -> None:
        payload = QueryDict("payload=%5B")
        with self.assertRaises(ParseError) as cm:
            extract_payload(payload)
        self.assertIn("Value must be valid JSON.", str(cm.exception))

    def test_extract_request_data_keeps_json_payload(self) -> None:
        payload = {"ref": "refs/heads/main"}
        self.assertEqual(
            extract_request_data("application/json", payload),
            payload,
        )

    def test_extract_request_data_keeps_json_payload_with_parameters(self) -> None:
        payload = {"ref": "refs/heads/main"}
        self.assertEqual(
            extract_request_data("application/json; charset=utf-8", payload),
            payload,
        )

    def test_extract_request_data_uses_payload_for_form(self) -> None:
        payload = QueryDict("payload=%7B%22ref%22%3A+%22main%22%7D")
        self.assertEqual(
            extract_request_data("application/x-www-form-urlencoded", payload),
            {"ref": "main"},
        )

    def test_request_serializer_rejects_non_mapping(self) -> None:
        serializer = HookRequestSerializer(data=[42])
        self.assertFalse(serializer.is_valid())
        self.assertEqual(
            serializer.errors["non_field_errors"][0],
            "Invalid data in json payload!",
        )

    def test_request_serializer_rejects_empty_mapping(self) -> None:
        serializer = HookRequestSerializer(data={})
        self.assertFalse(serializer.is_valid())
        self.assertEqual(
            serializer.errors["non_field_errors"][0],
            "Invalid data in json payload!",
        )


class RequireMappingTest(SimpleTestCase):
    """Test payload mapping validation."""

    def test_require_mapping(self) -> None:
        """Test valid mapping."""
        payload: JSONDict = {"html_url": "https://example.invalid/repo"}
        self.assertEqual(require_mapping(payload, "repository"), payload)

    def test_require_mapping_none(self) -> None:
        """Test missing mapping."""
        with self.assertRaises(HookPayloadError) as cm:
            require_mapping(None, "repository")
        self.assertIn("Invalid repository in payload", str(cm.exception))


class InvalidBackendTest(SimpleTestCase):
    """Test invalid payloads at the backend handler level."""

    def test_github_missing_owner_login(self) -> None:
        """Test GitHub handler with missing owner login/name."""
        handler = HOOK_HANDLERS["github"]
        payload = json.loads(GITHUB_PAYLOAD)
        # GitHub handler checks 'login' first, falls back to 'name'
        # GITHUB_PAYLOAD has only 'name', so deleting it leaves no valid field
        del payload["repository"]["owner"]["name"]
        with self.assertRaises(HookPayloadError) as cm:
            handler(payload, None)
        self.assertIn("Invalid repository.owner.name in payload", str(cm.exception))

    def test_github_missing_repository_name(self) -> None:
        """Test GitHub handler with missing repository name."""
        handler = HOOK_HANDLERS["github"]
        payload = json.loads(GITHUB_PAYLOAD)
        del payload["repository"]["name"]
        with self.assertRaises(HookPayloadError) as cm:
            handler(payload, None)
        self.assertIn("Invalid repository.name in payload", str(cm.exception))

    def test_github_missing_ref(self) -> None:
        """Test GitHub handler with missing ref."""
        handler = HOOK_HANDLERS["github"]
        payload = json.loads(GITHUB_PAYLOAD)
        del payload["ref"]
        with self.assertRaises(HookPayloadError) as cm:
            handler(payload, None)
        self.assertIn("Missing ref in payload", str(cm.exception))

    def test_bitbucket_no_full_name_components(self) -> None:
        """Test Bitbucket handler when full_name cannot be determined."""
        handler = HOOK_HANDLERS["bitbucket"]
        payload = json.loads(BITBUCKET_PAYLOAD_GIT)
        # Remove all fields that could be used to determine full_name
        del payload["repository"]["owner"]
        del payload["repository"]["slug"]
        with self.assertRaises(ValueError) as cm:
            handler(payload, None)
        self.assertIn("Could not determine repository full name", str(cm.exception))

    def test_bitbucket_no_repo_url_components(self) -> None:
        """Test Bitbucket handler when repo URL cannot be determined."""
        handler = HOOK_HANDLERS["bitbucket"]
        payload = json.loads(BITBUCKET_PAYLOAD_GIT)
        # Remove fields that could be used to determine repo URL
        del payload["canon_url"]
        del payload["repository"]["absolute_url"]
        with self.assertRaises(ValueError) as cm:
            handler(payload, None)
        self.assertIn("Could not determine repository URL", str(cm.exception))

    def test_bitbucket_invalid_full_name_no_repos(self) -> None:
        """Test Bitbucket handler with invalid full_name resulting in no repos."""
        handler = HOOK_HANDLERS["bitbucket"]
        payload = json.loads(BITBUCKET_PAYLOAD_GIT)
        # Set full_name to empty string (too short, will skip repo construction)
        payload["repository"]["owner"] = ""
        payload["repository"]["slug"] = ""
        with self.assertRaises(ValueError) as cm:
            handler(payload, None)
        self.assertIn("unsupported repository", str(cm.exception))

    def test_gitea_missing_full_name(self) -> None:
        """Test Gitea handler with missing full_name."""
        handler = HOOK_HANDLERS["gitea"]
        payload = json.loads(GITEA_PAYLOAD)
        del payload["repository"]["full_name"]
        result = handler(payload, None)
        if result is None:
            self.fail("Expected Gitea handler to return hook data")
        self.assertIsNone(result["full_name"])

    def test_gitea_null_ref(self) -> None:
        """Test Gitea handler with null ref."""
        handler = HOOK_HANDLERS["gitea"]
        payload = json.loads(GITEA_PAYLOAD)
        payload["ref"] = None
        with self.assertRaises(HookPayloadError) as cm:
            handler(payload, None)
        self.assertIn("Missing ref in payload", str(cm.exception))

    def test_gitea_missing_ref(self) -> None:
        """Test Gitea handler with missing ref."""
        handler = HOOK_HANDLERS["gitea"]
        payload = json.loads(GITEA_PAYLOAD)
        del payload["ref"]
        with self.assertRaises(HookPayloadError) as cm:
            handler(payload, None)
        self.assertIn("Missing ref in payload", str(cm.exception))

    def test_gitea_invalid_ref_type(self) -> None:
        """Test Gitea handler with non-string ref."""
        handler = HOOK_HANDLERS["gitea"]
        payload = json.loads(GITEA_PAYLOAD)
        payload["ref"] = 123
        with self.assertRaises(HookPayloadError) as cm:
            handler(payload, None)
        self.assertIn("Missing ref in payload", str(cm.exception))

    def test_gitea_null_repository(self) -> None:
        """Test Gitea handler with null repository."""
        handler = HOOK_HANDLERS["gitea"]
        payload = json.loads(GITEA_PAYLOAD)
        payload["repository"] = None
        with self.assertRaises(HookPayloadError) as cm:
            handler(payload, None)
        self.assertIn("Invalid repository in payload", str(cm.exception))

    def test_forgejo_missing_full_name(self) -> None:
        """Test Forgejo handler with missing full_name."""
        handler = HOOK_HANDLERS["forgejo"]
        payload = json.loads(FORGEJO_PAYLOAD)
        del payload["repository"]["full_name"]
        result = handler(payload, None)
        if result is None:
            self.fail("Expected Forgejo handler to return hook data")
        self.assertIsNone(result["full_name"])

    def test_forgejo_null_ref(self) -> None:
        """Test Forgejo handler with null ref."""
        handler = HOOK_HANDLERS["forgejo"]
        payload = json.loads(FORGEJO_PAYLOAD)
        payload["ref"] = None
        with self.assertRaises(HookPayloadError) as cm:
            handler(payload, None)
        self.assertIn("Missing ref in payload", str(cm.exception))

    def test_forgejo_missing_ref(self) -> None:
        """Test Forgejo handler with missing ref."""
        handler = HOOK_HANDLERS["forgejo"]
        payload = json.loads(FORGEJO_PAYLOAD)
        del payload["ref"]
        with self.assertRaises(HookPayloadError) as cm:
            handler(payload, None)
        self.assertIn("Missing ref in payload", str(cm.exception))

    def test_forgejo_invalid_ref_type(self) -> None:
        """Test Forgejo handler with non-string ref."""
        handler = HOOK_HANDLERS["forgejo"]
        payload = json.loads(FORGEJO_PAYLOAD)
        payload["ref"] = 123
        with self.assertRaises(HookPayloadError) as cm:
            handler(payload, None)
        self.assertIn("Missing ref in payload", str(cm.exception))

    def test_forgejo_null_repository(self) -> None:
        """Test Forgejo handler with null repository."""
        handler = HOOK_HANDLERS["forgejo"]
        payload = json.loads(FORGEJO_PAYLOAD)
        payload["repository"] = None
        with self.assertRaises(HookPayloadError) as cm:
            handler(payload, None)
        self.assertIn("Invalid repository in payload", str(cm.exception))

    def test_gitee_missing_path_with_namespace(self) -> None:
        """Test Gitee handler with missing path_with_namespace."""
        handler = HOOK_HANDLERS["gitee"]
        payload = json.loads(GITEE_PAYLOAD)
        del payload["repository"]["path_with_namespace"]
        with self.assertRaises(KeyError):
            handler(payload, None)

    def test_gitlab_missing_path_with_namespace(self) -> None:
        """Test GitLab handler with missing path_with_namespace."""
        handler = HOOK_HANDLERS["gitlab"]
        payload = json.loads(GITLAB_PAYLOAD)
        del payload["project"]["path_with_namespace"]
        with self.assertRaises(KeyError):
            handler(payload, None)

    def test_pagure_missing_project_fullname(self) -> None:
        """Test Pagure handler with missing project_fullname."""
        handler = HOOK_HANDLERS["pagure"]
        payload = json.loads(PAGURE_PAYLOAD)
        del payload["msg"]["project_fullname"]
        with self.assertRaises(KeyError):
            handler(payload, None)

    def test_azure_missing_repository_name(self) -> None:
        """Test Azure handler with missing repository name."""
        handler = HOOK_HANDLERS["azure"]
        payload = json.loads(AZURE_PAYLOAD_NEW)
        del payload["resource"]["repository"]["name"]
        with self.assertRaises(KeyError):
            handler(payload, None)


class InvalidPayloadTest(ReusableViewTestCase):
    """Test invalid webhook payloads with various full_name issues."""

    def setUp(self) -> None:
        super().setUp()
        # Avoid actual repository updates
        self.patcher = patch(
            "weblate.trans.models.component.Component.update_remote_branch"
        )
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    @override_settings(ENABLE_HOOKS=True)
    def test_bitbucket_invalid_full_name_empty(self) -> None:
        """Test Bitbucket webhook with empty full_name."""
        payload = json.loads(BITBUCKET_PAYLOAD_GIT)
        # Set empty full_name
        payload["repository"]["owner"] = ""
        payload["repository"]["slug"] = ""
        response = self.client.post(
            reverse("webhook", kwargs={"service": "bitbucket"}),
            {"payload": json.dumps(payload)},
            headers={"x-event-key": "repo:push"},
        )
        self.assertContains(response, "Invalid data in json payload!", status_code=400)

    @override_settings(ENABLE_HOOKS=True)
    def test_bitbucket_invalid_full_name_no_slash(self) -> None:
        """Test Bitbucket webhook with full_name without slash."""
        payload = json.loads(BITBUCKET_PAYLOAD_GIT)
        # Set full_name without slash
        payload["repository"]["owner"] = "onlyowner"
        del payload["repository"]["slug"]
        response = self.client.post(
            reverse("webhook", kwargs={"service": "bitbucket"}),
            {"payload": json.dumps(payload)},
            headers={"x-event-key": "repo:push"},
        )
        self.assertContains(response, "Invalid data in json payload!", status_code=400)

    @override_settings(ENABLE_HOOKS=True)
    def test_bitbucket_invalid_full_name_too_short(self) -> None:
        """Test Bitbucket webhook with full_name that's too short."""
        payload = json.loads(BITBUCKET_PAYLOAD_GIT)
        # Set very short full_name (a/b is only 3 chars, needs > 5)
        payload["repository"]["owner"] = "a"
        payload["repository"]["slug"] = "b"
        response = self.client.post(
            reverse("webhook", kwargs={"service": "bitbucket"}),
            {"payload": json.dumps(payload)},
            headers={"x-event-key": "repo:push"},
        )
        # Payload is valid but full_name "a/b" fails validate_full_name
        # so no repository matches are generated
        self.assertContains(response, "Invalid data in json payload!", status_code=400)

    @override_settings(ENABLE_HOOKS=True)
    def test_github_invalid_full_name_empty_owner(self) -> None:
        """Test GitHub webhook with empty owner."""
        payload = json.loads(GITHUB_PAYLOAD)
        payload["repository"]["owner"]["name"] = ""
        response = self.client.post(
            reverse("webhook", kwargs={"service": "github"}),
            {"payload": json.dumps(payload)},
            headers={"x-github-event": "push"},
        )
        # GitHub constructs full_name from owner/slug, so empty owner leads to "/slug"
        self.assertContains(
            response, "No matching repositories found!", status_code=202
        )

    @override_settings(ENABLE_HOOKS=True)
    def test_github_invalid_full_name_empty_slug(self) -> None:
        """Test GitHub webhook with empty repository name."""
        payload = json.loads(GITHUB_PAYLOAD)
        payload["repository"]["name"] = ""
        response = self.client.post(
            reverse("webhook", kwargs={"service": "github"}),
            {"payload": json.dumps(payload)},
            headers={"x-github-event": "push"},
        )
        # GitHub constructs full_name from owner/slug, so empty slug leads to "owner/"
        self.assertContains(
            response, "No matching repositories found!", status_code=202
        )

    @override_settings(ENABLE_HOOKS=True)
    def test_gitea_invalid_full_name_empty(self) -> None:
        """Test Gitea webhook with empty full_name."""
        payload = json.loads(GITEA_PAYLOAD)
        payload["repository"]["full_name"] = ""
        response = self.client.post(
            reverse("webhook", kwargs={"service": "gitea"}),
            {"payload": json.dumps(payload)},
        )
        self.assertContains(
            response, "No matching repositories found!", status_code=202
        )

    @override_settings(ENABLE_HOOKS=True)
    def test_gitea_invalid_full_name_no_slash(self) -> None:
        """Test Gitea webhook with full_name without slash."""
        payload = json.loads(GITEA_PAYLOAD)
        payload["repository"]["full_name"] = "invalidname"
        response = self.client.post(
            reverse("webhook", kwargs={"service": "gitea"}),
            {"payload": json.dumps(payload)},
        )
        self.assertContains(
            response, "No matching repositories found!", status_code=202
        )

    @override_settings(ENABLE_HOOKS=True)
    def test_gitea_invalid_full_name_none(self) -> None:
        """Test Gitea webhook with null full_name."""
        payload = json.loads(GITEA_PAYLOAD)
        payload["repository"]["full_name"] = None
        response = self.client.post(
            reverse("webhook", kwargs={"service": "gitea"}),
            {"payload": json.dumps(payload)},
        )
        self.assertContains(
            response, "No matching repositories found!", status_code=202
        )

    @override_settings(ENABLE_HOOKS=True)
    def test_gitea_invalid_ref_none(self) -> None:
        """Test Gitea webhook with null ref."""
        payload = json.loads(GITEA_PAYLOAD)
        payload["ref"] = None
        response = self.client.post(
            reverse("webhook", kwargs={"service": "gitea"}),
            {"payload": json.dumps(payload)},
        )
        self.assertContains(
            response,
            "Invalid data in json payload: Missing ref in payload",
            status_code=400,
        )

    @override_settings(ENABLE_HOOKS=True)
    def test_gitea_invalid_repository_none(self) -> None:
        """Test Gitea webhook with null repository."""
        payload = json.loads(GITEA_PAYLOAD)
        payload["repository"] = None
        response = self.client.post(
            reverse("webhook", kwargs={"service": "gitea"}),
            {"payload": json.dumps(payload)},
        )
        self.assertContains(
            response,
            "Invalid data in json payload: Invalid repository in payload",
            status_code=400,
        )

    @override_settings(ENABLE_HOOKS=True)
    def test_forgejo_invalid_full_name_empty(self) -> None:
        """Test Forgejo webhook with empty full_name."""
        payload = json.loads(FORGEJO_PAYLOAD)
        payload["repository"]["full_name"] = ""
        response = self.client.post(
            reverse("webhook", kwargs={"service": "forgejo"}),
            {"payload": json.dumps(payload)},
        )
        self.assertContains(
            response, "No matching repositories found!", status_code=202
        )

    @override_settings(ENABLE_HOOKS=True)
    def test_forgejo_invalid_full_name_no_slash(self) -> None:
        """Test Forgejo webhook with full_name without slash."""
        payload = json.loads(FORGEJO_PAYLOAD)
        payload["repository"]["full_name"] = "invalidname"
        response = self.client.post(
            reverse("webhook", kwargs={"service": "forgejo"}),
            {"payload": json.dumps(payload)},
        )
        self.assertContains(
            response, "No matching repositories found!", status_code=202
        )

    @override_settings(ENABLE_HOOKS=True)
    def test_forgejo_invalid_full_name_none(self) -> None:
        """Test Forgejo webhook with null full_name."""
        payload = json.loads(FORGEJO_PAYLOAD)
        payload["repository"]["full_name"] = None
        response = self.client.post(
            reverse("webhook", kwargs={"service": "forgejo"}),
            {"payload": json.dumps(payload)},
        )
        self.assertContains(
            response, "No matching repositories found!", status_code=202
        )

    @override_settings(ENABLE_HOOKS=True)
    def test_forgejo_invalid_ref_none(self) -> None:
        """Test Forgejo webhook with null ref."""
        payload = json.loads(FORGEJO_PAYLOAD)
        payload["ref"] = None
        response = self.client.post(
            reverse("webhook", kwargs={"service": "forgejo"}),
            {"payload": json.dumps(payload)},
        )
        self.assertContains(
            response,
            "Invalid data in json payload: Missing ref in payload",
            status_code=400,
        )

    @override_settings(ENABLE_HOOKS=True)
    def test_forgejo_invalid_repository_none(self) -> None:
        """Test Forgejo webhook with null repository."""
        payload = json.loads(FORGEJO_PAYLOAD)
        payload["repository"] = None
        response = self.client.post(
            reverse("webhook", kwargs={"service": "forgejo"}),
            {"payload": json.dumps(payload)},
        )
        self.assertContains(
            response,
            "Invalid data in json payload: Invalid repository in payload",
            status_code=400,
        )

    @override_settings(ENABLE_HOOKS=True)
    def test_forgejo_missing_repository_key(self) -> None:
        """Test Forgejo webhook with missing repository key."""
        payload = json.loads(FORGEJO_PAYLOAD)
        del payload["repository"]
        response = self.client.post(
            reverse("webhook", kwargs={"service": "forgejo"}),
            {"payload": json.dumps(payload)},
        )
        self.assertContains(
            response,
            "Invalid data in json payload: Invalid repository in payload",
            status_code=400,
        )

    @override_settings(ENABLE_HOOKS=True)
    def test_gitee_invalid_full_name_empty(self) -> None:
        """Test Gitee webhook with empty path_with_namespace."""
        payload = json.loads(GITEE_PAYLOAD)
        payload["repository"]["path_with_namespace"] = ""
        response = self.client.post(
            reverse("webhook", kwargs={"service": "gitee"}),
            {"payload": json.dumps(payload)},
        )
        self.assertContains(
            response, "No matching repositories found!", status_code=202
        )

    @override_settings(ENABLE_HOOKS=True)
    def test_gitee_invalid_full_name_no_slash(self) -> None:
        """Test Gitee webhook with path_with_namespace without slash."""
        payload = json.loads(GITEE_PAYLOAD)
        payload["repository"]["path_with_namespace"] = "noslash"
        response = self.client.post(
            reverse("webhook", kwargs={"service": "gitee"}),
            {"payload": json.dumps(payload)},
        )
        self.assertContains(
            response, "No matching repositories found!", status_code=202
        )

    @override_settings(ENABLE_HOOKS=True)
    def test_gitlab_invalid_full_name_empty(self) -> None:
        """Test GitLab webhook with empty path_with_namespace."""
        payload = json.loads(GITLAB_PAYLOAD)
        payload["project"]["path_with_namespace"] = ""
        response = self.client.post(
            reverse("webhook", kwargs={"service": "gitlab"}),
            json.dumps(payload),
            content_type="application/json",
        )
        self.assertContains(
            response, "No matching repositories found!", status_code=202
        )

    @override_settings(ENABLE_HOOKS=True)
    def test_gitlab_invalid_full_name_no_slash(self) -> None:
        """Test GitLab webhook with path_with_namespace without slash."""
        payload = json.loads(GITLAB_PAYLOAD)
        payload["project"]["path_with_namespace"] = "noslash"
        response = self.client.post(
            reverse("webhook", kwargs={"service": "gitlab"}),
            json.dumps(payload),
            content_type="application/json",
        )
        self.assertContains(
            response, "No matching repositories found!", status_code=202
        )

    @override_settings(ENABLE_HOOKS=True)
    def test_pagure_invalid_full_name_empty(self) -> None:
        """Test Pagure webhook with empty project_fullname."""
        payload = json.loads(PAGURE_PAYLOAD)
        payload["msg"]["project_fullname"] = ""
        response = self.client.post(
            reverse("webhook", kwargs={"service": "pagure"}),
            {"payload": json.dumps(payload)},
        )
        self.assertContains(
            response, "No matching repositories found!", status_code=202
        )

    @override_settings(ENABLE_HOOKS=True)
    def test_pagure_invalid_full_name_no_slash(self) -> None:
        """Test Pagure webhook with project_fullname without slash."""
        payload = json.loads(PAGURE_PAYLOAD)
        payload["msg"]["project_fullname"] = "noslash"
        response = self.client.post(
            reverse("webhook", kwargs={"service": "pagure"}),
            {"payload": json.dumps(payload)},
        )
        self.assertContains(
            response, "No matching repositories found!", status_code=202
        )

    @override_settings(ENABLE_HOOKS=True)
    def test_bitbucket_webhook_invalid_full_name_missing(self) -> None:
        """Test Bitbucket webhook payload with missing full_name field."""
        payload = json.loads(BITBUCKET_PAYLOAD_WEBHOOK)
        # Remove full_name field entirely
        del payload["repository"]["full_name"]
        response = self.client.post(
            reverse("webhook", kwargs={"service": "bitbucket"}),
            {"payload": json.dumps(payload)},
            headers={"x-event-key": "repo:push"},
        )
        self.assertContains(response, "Invalid data in json payload!", status_code=400)

    @override_settings(ENABLE_HOOKS=True)
    def test_bitbucket_server_invalid_full_name_missing_project(self) -> None:
        """Test Bitbucket Server webhook with missing project key."""
        payload = json.loads(BITBUCKET_PAYLOAD_SERVER)
        # Remove project key which is used to construct full_name
        del payload["repository"]["project"]["key"]
        response = self.client.post(
            reverse("webhook", kwargs={"service": "bitbucket"}),
            {"payload": json.dumps(payload)},
            headers={"x-event-key": "repo:refs_changed"},
        )
        self.assertContains(response, "Invalid data in json payload!", status_code=400)

    @override_settings(ENABLE_HOOKS=True)
    def test_azure_invalid_repository_name_empty(self) -> None:
        """Test Azure webhook with empty repository name."""
        payload = json.loads(AZURE_PAYLOAD_NEW)
        payload["resource"]["repository"]["name"] = ""
        response = self.client.post(
            reverse("webhook", kwargs={"service": "azure"}),
            json.dumps(payload),
            content_type="application/json",
        )
        # Azure uses repository name as full_name, empty should not match
        self.assertContains(
            response, "No matching repositories found!", status_code=202
        )

    @override_settings(ENABLE_HOOKS=True)
    def test_github_missing_repository_key(self) -> None:
        """Test GitHub webhook with missing repository key."""
        payload = json.loads(GITHUB_PAYLOAD)
        del payload["repository"]
        response = self.client.post(
            reverse("webhook", kwargs={"service": "github"}),
            {"payload": json.dumps(payload)},
            headers={"x-github-event": "push"},
        )
        self.assertContains(
            response,
            "Invalid data in json payload: Invalid repository in payload",
            status_code=400,
        )

    @override_settings(ENABLE_HOOKS=True)
    def test_github_minimal_repository_payload(self) -> None:
        """Test GitHub webhook with incomplete repository data."""
        payload = {
            "repository": {
                "clone_url": "https://github.com/EURid/eurid-translations.git",
                "full_name": "EURid/eurid-translations",
            }
        }
        response = self.client.post(
            reverse("webhook", kwargs={"service": "github"}),
            {"payload": json.dumps(payload)},
            headers={"x-github-event": "push"},
        )
        self.assertContains(
            response,
            "Invalid data in json payload: Invalid repository.owner in payload",
            status_code=400,
        )

    @override_settings(ENABLE_HOOKS=True)
    def test_github_missing_repository_url(self) -> None:
        """Test GitHub webhook with missing repository URL."""
        payload = json.loads(GITHUB_PAYLOAD)
        del payload["repository"]["url"]
        response = self.client.post(
            reverse("webhook", kwargs={"service": "github"}),
            {"payload": json.dumps(payload)},
            headers={"x-github-event": "push"},
        )
        self.assertContains(
            response,
            "Invalid data in json payload: Invalid repository.url in payload",
            status_code=400,
        )

    @override_settings(ENABLE_HOOKS=True)
    def test_gitlab_missing_project_key(self) -> None:
        """Test GitLab webhook with missing project key."""
        payload = json.loads(GITLAB_PAYLOAD)
        del payload["project"]
        response = self.client.post(
            reverse("webhook", kwargs={"service": "gitlab"}),
            json.dumps(payload),
            content_type="application/json",
        )
        self.assertContains(response, "Invalid data in json payload!", status_code=400)

    @override_settings(ENABLE_HOOKS=True)
    def test_gitea_missing_repository_key(self) -> None:
        """Test Gitea webhook with missing repository key."""
        payload = json.loads(GITEA_PAYLOAD)
        del payload["repository"]
        response = self.client.post(
            reverse("webhook", kwargs={"service": "gitea"}),
            {"payload": json.dumps(payload)},
        )
        self.assertContains(
            response,
            "Invalid data in json payload: Invalid repository in payload",
            status_code=400,
        )

    @override_settings(ENABLE_HOOKS=True)
    def test_gitee_missing_repository_key(self) -> None:
        """Test Gitee webhook with missing repository key."""
        payload = json.loads(GITEE_PAYLOAD)
        del payload["repository"]
        response = self.client.post(
            reverse("webhook", kwargs={"service": "gitee"}),
            {"payload": json.dumps(payload)},
        )
        self.assertContains(response, "Invalid data in json payload!", status_code=400)

    @override_settings(ENABLE_HOOKS=True)
    def test_pagure_missing_msg_key(self) -> None:
        """Test Pagure webhook with missing msg key."""
        payload = json.loads(PAGURE_PAYLOAD)
        del payload["msg"]
        response = self.client.post(
            reverse("webhook", kwargs={"service": "pagure"}),
            {"payload": json.dumps(payload)},
        )
        # Pagure handler returns None when msg is missing (see pagure_hook_helper)
        # which is treated as a ping/test event, returning 201 "Hook working"
        self.assertContains(response, "Hook working", status_code=201)

    @override_settings(ENABLE_HOOKS=True)
    def test_bitbucket_old_format_missing_owner(self) -> None:
        """Test Bitbucket old format payload with missing owner."""
        payload = json.loads(BITBUCKET_PAYLOAD_GIT)
        del payload["repository"]["owner"]
        del payload["repository"]["slug"]
        response = self.client.post(
            reverse("webhook", kwargs={"service": "bitbucket"}),
            {"payload": json.dumps(payload)},
            headers={"x-event-key": "repo:push"},
        )
        self.assertContains(response, "Invalid data in json payload!", status_code=400)

    @override_settings(ENABLE_HOOKS=True)
    def test_github_invalid_owner_structure(self) -> None:
        """Test GitHub webhook with invalid owner structure."""
        payload = json.loads(GITHUB_PAYLOAD)
        # Remove both 'name' and 'login' from owner
        payload["repository"]["owner"] = {}
        response = self.client.post(
            reverse("webhook", kwargs={"service": "github"}),
            {"payload": json.dumps(payload)},
            headers={"x-github-event": "push"},
        )
        self.assertContains(
            response,
            "Invalid data in json payload: Invalid repository.owner.name in payload",
            status_code=400,
        )

    @override_settings(ENABLE_HOOKS=True)
    def test_azure_missing_resource_key(self) -> None:
        """Test Azure webhook with missing resource key."""
        payload = json.loads(AZURE_PAYLOAD_NEW)
        del payload["resource"]
        response = self.client.post(
            reverse("webhook", kwargs={"service": "azure"}),
            json.dumps(payload),
            content_type="application/json",
        )
        self.assertContains(response, "Invalid data in json payload!", status_code=400)
