.. _vcs:

Version control integration
===========================

Weblate currently supports :ref:`vcs-git` (with extended support for
:ref:`code-hosting-github-pull-requests`,
:ref:`code-hosting-gitlab-merge-requests`,
:ref:`code-hosting-gitea-pull-requests`, :ref:`code-hosting-gerrit`,
:ref:`vcs-git-svn`, :ref:`code-hosting-bitbucket-cloud-pull-requests`,
:ref:`code-hosting-bitbucket-data-center-pull-requests`, and
:ref:`code-hosting-azure-devops-pull-requests`) and :ref:`vcs-mercurial` as
version control back-ends.

For provider-specific setup steps that combine repository access, incoming
notifications, and pushing translations back, see :doc:`/admin/code-hosting`.

.. _vcs-repos:

Accessing repositories
----------------------

The VCS repository you want to use has to be accessible to Weblate. With a
publicly available repository you just need to enter the correct URL (for
example ``https://github.com/WeblateOrg/weblate.git``), but for private
repositories or for push URLs the setup is more complex and requires
authentication.

.. _vcs-repository-url-troubleshooting:

Troubleshooting repository URLs
+++++++++++++++++++++++++++++++

Weblate validates repository and push URLs before connecting. HTTPS and SSH
are permitted by default; instance administrators can adjust this using
:setting:`VCS_ALLOW_SCHEMES`.

Repository hostnames have to resolve from the Weblate server. When
:setting:`VCS_RESTRICT_PRIVATE` is enabled, Weblate also rejects destinations
which resolve to internal or otherwise non-public addresses. Use a publicly
reachable repository URL where possible. For an intentionally private
repository on a trusted network, ask the instance administrator to add its
hostname to :setting:`VCS_ALLOW_HOSTS`.

Git over HTTPS and SSH can bind connections to addresses approved during
validation. Backends which cannot do this safely, including Mercurial and
Subversion, require the trusted repository hostname in
:setting:`VCS_ALLOW_HOSTS` while private-address restrictions are enabled.

Configure the final repository URL directly when possible. Weblate can
automatically accept a permanent HTTP redirect only when it stays on the same
host and the target is successfully validated. Redirects to another host or
protocol have to be configured manually.

When a component is created or its repository settings change, VCS commands
used for validation share a 60-second deadline. This includes Git clone and
fetch commands and SSH host-key scans. Later background updates use their
usual timeouts.

.. _hosted-push:

Accessing repositories from Hosted Weblate
++++++++++++++++++++++++++++++++++++++++++

.. note::

   This section applies **only** to Hosted Weblate (hosted.weblate.org). If you are
   running your own self-hosted Weblate instance, please see
   :ref:`the next section <vcs-repos-code-hosting>` instead.

For GitHub repositories on Hosted Weblate, use the
`Hosted Weblate app <https://github.com/apps/hosted-weblate>`_ from Weblate's
:guilabel:`Connect GitHub account` flow whenever possible. The App grants
repository access, receives incoming notifications, pushes translation
branches, and creates pull requests without inviting the Hosted Weblate
:guilabel:`weblate` user. See :ref:`code-hosting-github-repositories` for the
full setup.

For direct SSH access outside the GitHub App workflow, and for Bitbucket,
Codeberg, and GitLab repositories, Hosted Weblate has a dedicated push user
(with the username :guilabel:`weblate`, e-mail ``hosted@weblate.org``, and a
name or profile description :guilabel:`Weblate push user`).

.. hint::

   There can be more Weblate users on the platforms, designated for other Weblate instances.
   Searching by e-mail ``hosted@weblate.org`` is recommended to find the correct
   user for Hosted Weblate.

You need to add this user as a collaborator and give it appropriate permissions to your
repository (read-only is okay for cloning, write is required for pushing).
Depending on the service and your organization’s settings, this happens immediately,
or requires confirmation on the Weblate side.

The :guilabel:`weblate` user on GitHub accepts invitations automatically within
five minutes when you intentionally use direct SSH access there. Manual
processing might be needed on the other services, so please be patient.

For this direct SSH-user setup, once the :guilabel:`weblate` user is added to
your repository, you can configure :ref:`component-repo` and
:ref:`component-push` using the SSH protocol, for example
``git@example.com:group/project.git``.

.. _vcs-repos-code-hosting:

Accessing repositories on code-hosting sites (GitHub, GitLab, Bitbucket, Azure DevOps, ...)
+++++++++++++++++++++++++++++++++++++++++++++++++++++++++++++++++++++++++++++++++++++++++++

.. note::

   This section applies to **self-hosted** Weblate instances. If you are using
   Hosted Weblate (hosted.weblate.org), see :ref:`hosted-push` instead.

For self-hosted Weblate, a single private repository is often easiest to set
up using an HTTPS repository URL with an access token, see
:doc:`/admin/code-hosting`.

For multiple repositories, create a dedicated code-hosting user associated
with a Weblate SSH key (see :ref:`weblate-ssh-key`). This way you associate
Weblate SSH key with a single user, because platforms frequently enforce
single use of an SSH key. Grant this user access to the repositories, and use
SSH URLs to access them (see :ref:`ssh-repos`).

.. _ssh-repos:

SSH repositories
++++++++++++++++

One common method to access private repositories is based on SSH.
Authorize the public Weblate SSH key (see :ref:`weblate-ssh-key`) to access the upstream
repository this way.

.. warning::

    On GitHub, each key can only be used once, see
    :ref:`code-hosting-github-repositories` and :ref:`hosted-push`.

Weblate also stores the host key fingerprint upon first connection, and fails to
connect to the host should it be changed later (see :ref:`verify-ssh`).

In case adjustment is needed, do so from the Weblate admin interface:

.. image:: /screenshots/ssh-keys.webp


.. _weblate-ssh-key:

Weblate SSH key
~~~~~~~~~~~~~~~

.. versionchanged:: 4.17

   Weblate now generates both RSA and Ed25519 SSH keys. Using Ed25519 is recommended for new setups.

The Weblate public key is visible to all users browsing the :guilabel:`About` page.

Admins can generate or display the public key currently used by Weblate in the connection
(from :guilabel:`SSH keys`) on the admin interface landing page.

.. note::

    The corresponding private SSH key can not currently have a password, so ensure it is
    well protected.

.. hint::

   Make a backup of the generated private Weblate SSH key.

.. _verify-ssh:

Verifying SSH host keys
~~~~~~~~~~~~~~~~~~~~~~~

Weblate automatically stores the SSH host keys on first access and remembers
them for further use.

When Git connects without address pinning, the initial clone and default branch
lookup use the effective SSH hostname and port to scan the host key.
If the connection specifies ``HostKeyAlias``, Weblate stores the key under
that alias.

When :setting:`VCS_RESTRICT_PRIVATE` requires address pinning, Weblate resolves
and validates the repository host before scanning its key and connects
``ssh-keyscan`` only to the approved addresses. The stored key remains associated
with the original hostname.

For Git connections, Weblate also applies ``HostName`` and ``Port`` from
:file:`DATA_DIR/ssh/config` before validating and pinning the effective
destination. SSH configuration and :setting:`SSH_EXTRA_ARGS` are trusted
administrator-controlled inputs. They can alter connection routing, and
:setting:`SSH_EXTRA_ARGS` can override Weblate's address pinning;
administrators are responsible for their effects.

In case you want to verify the key fingerprint before connecting to the
repository, add the SSH host keys of the servers you are going to access in
:guilabel:`Add host key`, from the same section of the admin interface. Enter
the hostname you are going to access (e.g. ``gitlab.com``), and press
:guilabel:`Submit`. Verify its fingerprint matches the server you added.

The added keys with fingerprints are shown in the confirmation message:

.. image:: /screenshots/ssh-keys-added.webp

Connecting to legacy SSH servers
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Weblate suppresses the OpenSSH warning about connections without post-quantum
key exchange so that it does not obscure repository errors. This does not change
algorithm negotiation: post-quantum key exchange is still used when supported
by both the client and server. Other SSH warnings remain enabled. Upgrade or
configure the SSH server to support post-quantum key exchange to protect against
"store now, decrypt later" attacks.

Recent OpenSSH releases (for example the one used in Weblate Docker container)
disable RSA signatures using the SHA-1 hash algorithm by default. This change
has been made as the SHA-1 hash algorithm is cryptographically broken, and it
is possible to create chosen-prefix hash collisions for <USD$50K.

For most users, this change should be invisible and there is no need to replace
ssh-rsa keys. OpenSSH has supported RFC8332 RSA/SHA-256/512 signatures since
release 7.2 and existing ssh-rsa keys will automatically use the stronger
algorithm where possible.

Incompatibility is more likely when connecting to older SSH implementations
that have not been upgraded or have not closely tracked improvements in the SSH
protocol. The SSH connection to such server will fail with:

.. code-block:: text

   no matching host key type found. Their offer: ssh-rsa

For these cases, it may be necessary to selectively re-enable RSA/SHA1 to allow
connection and/or user authentication via the HostkeyAlgorithms and
PubkeyAcceptedAlgorithms options. For example, the following stanza in
:file:`DATA_DIR/ssh/config` will enable RSA/SHA1 for host and user
authentication for a single destination host:

.. code-block:: text

   Host legacy-host
      HostkeyAlgorithms +ssh-rsa
      PubkeyAcceptedAlgorithms +ssh-rsa

We recommend enabling RSA/SHA1 only as a stopgap measure until legacy
implementations can be upgraded or reconfigured with another key type (such as
ECDSA or Ed25519).

.. _vcs-repos-github:

GitHub repositories
+++++++++++++++++++

Detailed GitHub repository access is covered in
:ref:`code-hosting-github-repositories`.

.. _vcs-repos-gitlab:

GitLab repositories
+++++++++++++++++++

With the :ref:`gitlab-integration` backend (``gitlab-integration``), enabling
:guilabel:`Create merge requests` makes Weblate push a separate branch
to the upstream project and open a merge request. Otherwise, Weblate
pushes directly to the configured branch.
A Developer group token usually cannot push directly to a protected branch.
Keep :guilabel:`Create merge requests` enabled in that case.

Existing ``gitlab`` components continue using :setting:`GITLAB_CREDENTIALS`.
Detailed GitLab repository access is covered in
:ref:`code-hosting-gitlab-repositories`.

.. _internal-urls:

Weblate internal URLs
+++++++++++++++++++++

Share one repository setup between different components by referring to its
placement as ``weblate://project/component`` in other (linked) components. This
way linked components use the VCS repository configuration of the
main (referenced) component.

.. warning::

   Removing main component also removes linked components.

   Linked components share the complete repository checkout; the link does not
   isolate them to particular files or directories. Users allowed to administer
   a linked component can configure operations affecting files anywhere in the
   shared checkout. For example, they can change file masks, formats, and
   templates, or install and configure add-ons that read, generate, or modify
   repository files. Weblate can commit and push resulting changes using the
   main component's repository configuration.

   Only link components when the repository owner trusts the administrators of
   every linked component with the complete checkout. Use separate repositories
   when components require file-level isolation.

Weblate automatically adjusts the repository URL when creating a component if it
finds a component with a matching repository setup. You can override this in
the last step of the component configuration.

Reasons to use this:

* Saves disk space on the server, the repository is stored just once.
* Makes the updates faster, only one repository is updated.
* There is just single exported repository with Weblate translations (see :ref:`git-exporter`).
* Some add-ons can operate on multiple components sharing one repository, for example :ref:`addon-weblate.git.squash`.


HTTPS repositories
++++++++++++++++++

.. seealso::

   * :ref:`code-hosting-github-repositories`
   * :ref:`code-hosting-gitlab-repositories`

To access protected HTTPS repositories, include the username and password
in the URL. Don't worry, Weblate will strip this info when the URL is shown
to users (if even allowed to see the repository URL at all).

For example the GitHub URL with authentication added might look like:
``https://user:your_access_token@github.com/WeblateOrg/weblate.git``.

In case you don't provide credentials in the URL and the repository requires it, Git will fail with an error:

.. code-block:: text

   fatal: could not read Username for 'https://github.com': terminal prompts disabled

.. versionchanged:: 5.10.2

   Weblate uses proactive authentication with Git 2.46.0 and newer when HTTP
   credentials are supplied.

   This makes it possible to access Azure DevOps repositories and makes access
   to authenticated repositories faster.

.. note::

    If your username or password contains special characters, those have to be
    URL encoded, for example
    ``https://user%40example.com:%24password%23@bitbucket.org/…``.

Using proxy
+++++++++++

If you need to access Git repositories over HTTPS using a proxy server,
configure the per-protocol environment variables described in :ref:`http-proxy`.

.. _vcs_params:

Version control parameters
--------------------------

.. versionadded:: 2026.9

Version control parameters tune how a component interacts with its repository
without having to choose a different version control system. They are
configured per component in :ref:`component-vcs_params`, and only the
parameters applicable to the selected :ref:`component-vcs` are offered.

List of version control parameters
++++++++++++++++++++++++++++++++++

.. include:: /snippets/vcs-parameters.rst

.. _vcs-git:

Git
---

.. hint::

   Weblate needs Git 2.46 or newer.

.. note::

   Weblate validates permanent HTTP redirects which stay on the repository
   hostname and automatically stores the canonical repository URL. The change
   is recorded in the component history as repository maintenance. Redirects
   to another hostname have to be configured manually.

.. seealso::

    See :ref:`vcs-repos` for info on how to access different kinds of repositories.

.. _git-lfs:

Git LFS
+++++++

Weblate does not support files tracked by Git LFS as translation files. It does
not download or upload Git LFS objects. Git LFS smudging and pre-push uploads
are disabled for Weblate-managed repositories, so LFS-tracked files remain
pointer files. This behavior applies to every Git hosting provider.

A repository can use Git LFS for files that Weblate does not need to read or
modify. The upstream repository remains the authoritative source for these LFS
objects. Clone from upstream when you need the actual files rather than their
pointers because repositories served by Weblate do not include LFS objects.

For the GitLab merge request workflow, Weblate disables Git LFS in its managed
fork. This prevents GitLab from rejecting pointer-only translation branches
when the upstream repository added LFS objects after the fork was created.
Existing managed forks are reconfigured on their next push. This does not
change the Git LFS configuration of the upstream project.

.. _git-submodules:

Git submodules
++++++++++++++

Weblate does not populate Git submodules when cloning repositories. It does
not initialize or update submodules, and it does not recurse into submodule
repositories during file discovery or translation updates. Files stored inside
a submodule are therefore not available to file masks when Weblate is connected
to the parent repository.

If translation files live in a submodule, add the submodule repository to
Weblate as its own component instead of reaching it through the parent
repository. Weblate can then clone, update, commit, and push to the repository
that actually stores the translation files. The parent repository only records
the submodule commit pointer, so updating that pointer has to happen outside
Weblate, for example in your normal development workflow or CI.

.. _vcs-git-force-push:

Force pushing
+++++++++++++

Turn on the ``git_force_push`` :ref:`version control parameter <vcs_params>` to
make Weblate always force push. This is intended only in the case of using a
separate repository for translations.

.. warning::

    Use with caution, as this easily leads to lost commits in your
    upstream repository.

.. versionchanged:: 2026.9

   This used to be a separate :guilabel:`Git with force push` version control
   system. Existing components were migrated to Git with the ``git_force_push``
   parameter turned on.

Customizing Git configuration
+++++++++++++++++++++++++++++

Weblate invokes all VCS commands with ``HOME=$DATA_DIR/home`` (see
:setting:`DATA_DIR`), therefore editing the user configuration needs to be done
in ``DATA_DIR/home/.git``.

.. _vcs-github:
.. _github-push:

GitHub pull requests
--------------------

Detailed GitHub pull request setup is covered in
:ref:`code-hosting-github-pull-requests`.

.. _vcs-gitlab:
.. _gitlab-push:

GitLab merge requests
---------------------

Detailed GitLab merge request setup is covered in
:ref:`code-hosting-gitlab-merge-requests`.

.. _vcs-gitea:
.. _gitea-push:

Gitea pull requests
-------------------

Detailed Gitea pull request setup is covered in
:ref:`code-hosting-gitea-pull-requests`.

.. _vcs-bitbucket-server:
.. _vcs-bitbucket-data-center:
.. _bitbucket-server-push:

Bitbucket Data Center pull requests
-----------------------------------

Detailed Bitbucket Data Center pull request setup is covered in
:ref:`code-hosting-bitbucket-data-center-pull-requests`.

.. _vcs-bitbucket-cloud:
.. _bitbucket-cloud-push:

Bitbucket Cloud pull requests
-----------------------------

Detailed Bitbucket Cloud pull request setup is covered in
:ref:`code-hosting-bitbucket-cloud-pull-requests`.

.. _vcs-pagure:
.. _pagure-push:

Pagure merge requests
---------------------

Detailed Pagure merge request setup is covered in
:ref:`code-hosting-pagure-merge-requests`.

.. _vcs-gerrit:

Gerrit
------

Detailed Gerrit review request setup is covered in
:ref:`code-hosting-gerrit`.

.. _vcs-azure-devops:
.. _azure-devops-push:

Azure DevOps pull requests
--------------------------

Detailed Azure DevOps pull request setup is covered in
:ref:`code-hosting-azure-devops-pull-requests`.

.. _vcs-mercurial:

Mercurial
---------

Mercurial is another VCS you can use directly in Weblate.

Mercurial subrepositories are disabled for all repository operations. A revision
which uses :file:`.hgsub` can fail to clone, update, or commit. Convert these
repositories to avoid subrepositories, or manage their contents outside Weblate.

Mercurial's automatically loaded ``git``, ``largefiles``, and ``lfs`` extensions
are disabled for Weblate-managed repositories. Repositories requiring these
extensions cannot be used until their storage is converted.

The repository's :file:`.hgignore` is not used in Weblate-managed checkouts,
because it can include files outside the checkout. Files it would ignore are
treated as untracked and can be removed during repository cleanup.

Mercurial repository and push URLs must use a supported remote URL scheme.
Internal ``local:`` and ``weblate:`` values are not accepted as Mercurial paths.

Weblate rejects checkouts that contain both :file:`.hg` and :file:`.git` at
the root. In valid Mercurial checkouts, Weblate removes nested :file:`.hg` and
:file:`.git` metadata under the repository lock and preserves the main
:file:`.hg` directory and working files. Project backups omit nested VCS
metadata as well.

.. note::

    It should work with any Mercurial version, but there are sometimes
    incompatible changes to the command-line interface which breaks Weblate
    integration.

.. seealso::

    See :ref:`vcs-repos` for info on how to access different kinds of
    repositories.

.. _vcs-git-svn:

Subversion
----------

Weblate uses `git-svn`_ to interact with `subversion`_ repositories. It is
a Perl script that lets subversion be used by a Git client, enabling
users to maintain a full clone of the internal repository and commit locally.

.. note::

    Weblate tries to detect Subversion repository layout automatically - it
    supports both direct URLs for branch or repositories with standard layout
    (branches/, tags/ and trunk/). More info about this is to be found in the
    `git-svn documentation <https://git-scm.com/docs/git-svn#Documentation/git-svn.txt---stdlayout>`_.
    If your repository does not have a standard layout and you encounter errors,
    try including the branch name in the repository URL and leaving branch empty.

.. _git-svn: https://git-scm.com/docs/git-svn

.. _subversion: https://subversion.apache.org/

Subversion credentials
++++++++++++++++++++++

Weblate expects you to have accepted the certificate up-front (and your
credentials if needed). It will look to insert them into the :setting:`DATA_DIR`
directory. Accept the certificate by using `svn` once with the `$HOME`
environment variable set to the :setting:`DATA_DIR`:

.. code-block:: sh

    # Use DATA_DIR as configured in Weblate settings.py, it is /app/data in the Docker
    HOME=${DATA_DIR}/home svn co https://svn.example.com/example

.. seealso::

    :setting:`DATA_DIR`


.. _vcs-local:

Local files
-----------

.. hint::

   Underneath, this uses :ref:`vcs-git`. It requires Git installed and allows
   you to switch to using Git natively with full history of your translations.

Weblate can also operate without a remote VCS. The initial translations are
imported by uploading them. Later you can replace individual files by file upload,
or add translation strings directly from Weblate (currently available only for
monolingual translations).

In the background Weblate creates a Git repository for you and all changes are
tracked in. In case you later decide to use a VCS to store the translations,
you already have a repository within Weblate can base your integration on.
