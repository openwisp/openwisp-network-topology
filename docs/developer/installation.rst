Installation Instructions
=========================

.. include:: ../partials/developer-docs.rst

The following diagram illustrates the role of the Network Topology module
within the OpenWISP architecture.

.. figure:: ../images/architecture-v2-openwisp-network-topology.png
    :target: ../../_images/architecture-v2-openwisp-network-topology.png
    :align: center
    :alt: OpenWISP Architecture: Network Topology module

    **OpenWISP Architecture: highlighted network topology module**

.. important::

    For an enhanced viewing experience, open the image above in a new
    browser tab.

    Refer to :doc:`/general/architecture` for more information.

.. contents:: **Table of contents**:
    :depth: 2
    :local:

Dependencies
------------

- Python >= 3.11 (Django >= 6.0 requires Python >= 3.12)
- Django >= 5.2, < 6.2

Installing for Development
--------------------------

Install the system dependencies:

.. code-block:: shell

    sudo apt install -y sqlite3 libsqlite3-dev
    # Install system dependencies for spatialite which is required
    # to run tests for openwisp-network-topology integrations with
    # openwisp-network-topology and openwisp-monitoring.
    sudo apt install libspatialite-dev libsqlite3-mod-spatialite

Fork the `openwisp-network-topology repository
<https://github.com/openwisp/openwisp-network-topology>`_ on GitHub, then
clone your fork. Replace ``YOUR_GITHUB_USERNAME`` with your GitHub
username:

.. code-block:: shell

    git clone git@github.com:YOUR_GITHUB_USERNAME/openwisp-network-topology.git

Navigate into the cloned repository:

.. code-block:: shell

    cd openwisp-network-topology/

Start InfluxDB and Redis using Docker (required by the test project to run
tests for :ref:`WiFi Mesh Integration
<OPENWISP_NETWORK_TOPOLOGY_WIFI_MESH_INTEGRATION>`):

.. code-block:: shell

    docker compose up -d influxdb redis

Setup and activate a virtual-environment (we'll be using `virtualenv
<https://pypi.org/project/virtualenv/>`_):

.. code-block:: shell

    python -m virtualenv env
    source env/bin/activate

Make sure that your base python packages are up to date before moving to
the next step:

.. code-block:: shell

    pip install -U pip wheel setuptools

Install development dependencies:

.. code-block:: shell

    pip install -e .
    pip install -r requirements-test.txt

Create database:

.. code-block:: shell

    cd tests/
    ./manage.py migrate
    ./manage.py createsuperuser

You can access the admin interface at ``http://127.0.0.1:8000/admin/``.

From the repository root, run tests with:

.. code-block:: shell

    ./runtests

To run a focused Django test, pass its dotted module, class, or method
path to ``./runtests``. Run sample app tests separately because they use
different models. Websocket labels run through pytest; run them separately
from Django labels. Set ``WIFI_MESH=1`` for focused WiFi mesh integration
tests.

Run QA checks:

.. code-block:: shell

    ./run-qa-checks

Alternative Sources
-------------------

Pypi
~~~~

To install the latest Pypi:

.. code-block:: shell

    pip install openwisp-network-topology

Github
~~~~~~

To install the latest development version tarball via HTTPs:

.. code-block:: shell

    pip install https://github.com/openwisp/openwisp-network-topology/tarball/master

Alternatively you can install the latest development version from Git:

.. code-block:: shell

    pip install -e git+https://github.com/openwisp/openwisp-network-topology#egg=openwisp_network-topology

Upgrading Standalone Deployments
--------------------------------

If you are upgrading an existing standalone deployment, ensure
``"openwisp_notifications"`` is added before
``"openwisp_utils.admin_theme"`` in ``INSTALLED_APPS`` in your
``settings.py``, add
``"openwisp_notifications.context_processors.notification_api_settings"``
to the ``context_processors`` list in ``TEMPLATES``, and include
``openwisp_notifications.urls`` in your root ``urls.py``:

.. code-block:: python

    path("", include("openwisp_notifications.urls")),

If your project extends ``AbstractTopology`` with a custom swappable app,
generate a migration for your custom app before running ``migrate``:

.. code-block:: shell

    python manage.py makemigrations <custom_app>
    python manage.py migrate

If you use the default ``openwisp_network_topology`` app directly, run
``python manage.py migrate`` to apply the bundled migrations.
