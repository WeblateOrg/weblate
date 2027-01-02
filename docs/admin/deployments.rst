.. _deployments:

Weblate deployments
===================

Weblate can be easily installed in your cloud. Please find detailed guide for your platform:

* :doc:`install/docker`
* :doc:`install/openshift`
* :doc:`install/kubernetes`

Third-party deployments for Weblate
+++++++++++++++++++++++++++++++++++

.. note::

   Following deployments are not developed or supported by Weblate team. Parts
   of the setup might vary from what is described in this documentation.

Weblate Cloudron Package
------------------------

`Cloudron <https://www.cloudron.io/>`_ is a platform for self-hosting web applications.
Weblate installed with Cloudron will be automatically kept up-to-date.
The package is maintained by the Cloudron team; see the `Weblate package documentation <https://docs.cloudron.io/packages/weblate/>`_.

.. image:: /images/cloudron.png
   :alt: Install Weblate with Cloudron
   :target: https://www.cloudron.io/button.html?app=org.weblate.cloudronapp

Weblate in YunoHost
-------------------

The self-hosting project `YunoHost <https://yunohost.org/>`_ provides a package
for Weblate. Once you have your YunoHost installation, you may install Weblate
as any other application. It will provide you with a fully working stack with backup
and restoration, but you may still have to edit your settings file for specific
usages.

You may use your administration interface, or this button (it will bring you to your server):

.. image:: /images/install-with-yunohost.png
   :alt: Install Weblate with YunoHost
   :target: https://apps.yunohost.org/app/weblate

It also is possible to use the command-line interface:

.. code-block:: sh

    yunohost app install weblate

Weblate with MASH
-----------------

The `MASH <https://github.com/mother-of-all-self-hosting/mash-playbook>`_ Ansible
playbook can install Weblate as a Docker container, together with the
PostgreSQL, Valkey, and Traefik services it depends on. See the
`Weblate page in the MASH documentation
<https://github.com/mother-of-all-self-hosting/mash-playbook/blob/main/components/weblate/README.md>`_
for the configuration to add to your inventory.

Weblate on Appdonia
-------------------

`Appdonia <https://appdonia.com/>`_ installs open-source applications on a
server you own. It deploys Weblate from the official Docker image, together
with the PostgreSQL database and Valkey cache it depends on, and sets up the
domain and HTTPS certificate. See the `Weblate page on Appdonia
<https://appdonia.com/self-host/weblate>`_ to install it.
