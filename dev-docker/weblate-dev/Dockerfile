# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

FROM node:26.15.1-bookworm-slim@sha256:91800df00693b328158b9ed5ed77eb28d63afdba500fed37789eed57dc17e214 AS node
# Yarn Classic matches client/yarn.lock; recent Node images omit Yarn.
RUN npm install --global yarn@1.22.22

FROM weblate/weblate:2026.12.2.0@sha256:16900ec3e38ca194e097cb68af140a04a40b803b85f81f83db29a6e641d2bf39 AS common

##########
# WARNING!
# This dockerfile is meant to be used in the development process
# and WILL perform very poorly in production.
#
# For production-ready dockerfile see:
# https://github.com/WeblateOrg/docker
#########

#WORKDIR /srv

ARG USER_ID=1000
ARG GROUP_ID=1000

USER root
ENV PATH=/app/venv/bin:/usr/local/bin:/usr/bin:/bin:/sbin:/usr/sbin
ENV UV_CACHE_DIR=/app/data/uv-cache
ENV UV_LINK_MODE=copy
# Make sure user exists in the container
RUN if ! getent group "${GROUP_ID}"; then \
            groupadd --gid "${GROUP_ID}" developer; \
        fi \
    &&  if ! getent passwd "${USER_ID}"; then \
            useradd --gid "${GROUP_ID}" --uid "${USER_ID}" --groups root,tty,weblate --shell /bin/bash developer; \
        fi
# Following should match what dev container in docker-base repo includes
RUN apt-get update --error-on=any && apt-get install -y \
    pkg-config \
    make \
    gcc \
    g++ \
    libicu-dev \
    libxml2-dev \
    libacl1-dev \
    liblz4-dev \
    libzstd-dev \
    libxxhash-dev \
    libmariadb-dev \
    libxmlsec1-dev \
    libsasl2-dev \
    libldap2-dev \
    libssl-dev \
    libffi-dev \
    libpq-dev \
    zlib1g-dev \
    libjpeg62-dev

# Ubuntu's Chromium packages use Snap. XtraDeb supplies native packages on
# amd64 and arm64. Keep APT packages unpinned, matching the other system tools;
# chromium-driver depends on the matching Chromium version.
RUN curl --fail --location --output /etc/apt/keyrings/xtradeb.asc \
        'https://keyserver.ubuntu.com/pks/lookup?op=get&search=0x5301FA4FD93244FBC6F6149982BB6851C64F6880' \
    && gpg --show-keys --with-colons /etc/apt/keyrings/xtradeb.asc \
        | cut -d : -f 10 | grep -Fx '5301FA4FD93244FBC6F6149982BB6851C64F6880'
RUN printf '%s\n' \
        'deb [signed-by=/etc/apt/keyrings/xtradeb.asc] https://ppa.launchpadcontent.net/xtradeb/apps/ubuntu resolute main' \
        > /etc/apt/sources.list.d/xtradeb.list \
    && printf '%s\n' \
        'Package: chromium chromium-common chromium-driver chromium-sandbox' \
        'Pin: release o=LP-PPA-xtradeb-apps' \
        'Pin-Priority: 700' '' \
        'Package: *' \
        'Pin: release o=LP-PPA-xtradeb-apps' \
        'Pin-Priority: -1' \
        > /etc/apt/preferences.d/xtradeb \
    && apt-get update --error-on=any \
    && apt-get install -y --no-install-recommends chromium chromium-driver
ENV WEBLATE_TEST_CHROME_BINARY=/usr/bin/chromium
ENV WEBLATE_TEST_CHROMEDRIVER=/usr/bin/chromedriver

# List should match weblate/weblate
RUN chown -R "${USER_ID}:${GROUP_ID}" /etc/nginx/sites-available/ /var/log/nginx/ /var/lib/nginx /app/data /app/cache /run /home/weblate /etc/localtime /etc/supervisor/conf.d /tmp /home

# Start with fresh venv
# Using the original would work, but chown on it is super slow, see https://github.com/docker/for-linux/issues/388
RUN rm -rf /app/venv && mkdir /app/venv && chown "${USER_ID}:${GROUP_ID}" /app/venv

# uv stores Python in a version- and architecture-specific directory. Keep it
# available on PATH even before the application virtual environment is created.
# Do not create root-owned files in the runtime user's uv cache.
RUN ln -sf "$(uv --no-cache python find --system --managed-python --no-python-downloads "${PYVERSION}")" /usr/local/bin/python3 \
    && /usr/bin/env python3 --version


# Compose selects this target with the existing small development context.
FROM common AS development
COPY start-dev /app/bin/
COPY --from=node /usr/local/ /opt/node/
ENV PATH=/app/venv/bin:/opt/node/bin:/usr/local/bin:/usr/bin:/bin:/sbin:/usr/sbin
# Ubuntu's gh 2.46 lacks the attestation command used by Kingfisher.
ARG GH_VERSION=2.108.0
RUN arch="$(dpkg --print-architecture)" \
    && case "$arch" in \
        amd64) checksum=76a64c047e63e296c7dc193ec56918dd852b6da8f1dbeeab5e60eb1faed01b7f ;; \
        arm64) checksum=dc79baf37de1cd59e48ea51176ab2e2f86822da14fc1f7aec7a9c5f6792843ac ;; \
        *) echo "Unsupported GitHub CLI architecture: $arch" >&2; exit 1 ;; \
    esac \
    && curl --fail --location --output /tmp/gh.deb \
        "https://github.com/cli/cli/releases/download/v${GH_VERSION}/gh_${GH_VERSION}_linux_${arch}.deb" \
    && echo "$checksum  /tmp/gh.deb" | sha256sum --check - \
    && apt-get update --error-on=any \
    && apt-get install -y --no-install-recommends /tmp/gh.deb graphviz \
    && rm /tmp/gh.deb \
    && node --version && npm --version && yarn --version
# The small development build context contains this Dockerfile. Diagnostics
# compare it with the mounted checkout to detect an image needing a rebuild.
COPY Dockerfile /usr/local/share/weblate-dev.Dockerfile

ENTRYPOINT ["/app/bin/start-dev"]
CMD ["runserver"]


FROM development AS migration
ENV UV_PYTHON_INSTALL_DIR=/opt/python
RUN apt-get update --error-on=any \
    && apt-get install -y --no-install-recommends \
        libgirepository-2.0-dev libcairo-dev gir1.2-rsvg-2.0 gir1.2-pango-1.0 \
    && uv --no-cache python install --install-dir /opt/python 3.11 3.13 \
    && ln -s "$(uv --no-cache python find --managed-python --no-python-downloads 3.11)" /usr/local/bin/python3.11 \
    && ln -s "$(uv --no-cache python find --managed-python --no-python-downloads 3.13)" /usr/local/bin/python3.13


# OSS Scanner builds the final target with the repository root as context.
# No application entrypoint or mounted checkout is needed at audit time.
FROM common AS scanner
USER root
ENV DEBIAN_FRONTEND=noninteractive
# The inherited PGDG source targets noble; use this image's Ubuntu packages.
# Keep the PostgreSQL major version in sync with .oss-scanner/start-services.
RUN rm -f /etc/apt/sources.list.d/pgdg.list \
    && printf '%s\n' 'Package: postgresql*' 'Pin: release o=Ubuntu' 'Pin-Priority: 1001' \
        > /etc/apt/preferences.d/oss-scanner-postgresql \
    && apt-get update --error-on=any \
    && apt-get install -y --no-install-recommends --allow-downgrades postgresql-18 valkey-server \
    && rm -rf /var/lib/apt/lists/*

# Keep prepared files outside the base image's /app/data and /app/cache volumes.
ENV DJANGO_SETTINGS_MODULE=weblate.settings_test \
    CI_DB_HOST=127.0.0.1 \
    CI_DB_PORT=5432 \
    CI_DB_NAME=weblate \
    CI_DB_USER=weblate \
    CI_REDIS_HOST=127.0.0.1 \
    CI_REDIS_PORT=6379 \
    CI_BASE_DIR=/opt/oss-scanner/tests \
    UV_PROJECT_ENVIRONMENT=/opt/oss-scanner/venv \
    VIRTUAL_ENV=/opt/oss-scanner/venv \
    UV_CACHE_DIR=/opt/oss-scanner/uv-cache \
    UV_PYTHON_DOWNLOADS=never \
    PATH=/opt/oss-scanner/venv/bin:/usr/local/bin:/usr/bin:/bin:/sbin:/usr/sbin

COPY . /src
WORKDIR /src
RUN ./ci/pip-install latest \
    && mkdir -p "$CI_BASE_DIR" \
    && uv run --offline --no-sync ./manage.py compilemessages \
    && uv run --offline --no-sync ./manage.py collectstatic --noinput --verbosity 0 \
    && uv run --offline --no-sync ./manage.py shell -c \
        'from weblate.screenshots.ocr import prepare_tesseract_models; prepare_tesseract_models("eng")'

# The scanner replaces ENTRYPOINT; helpers must work when called from bash.
HEALTHCHECK NONE
ENTRYPOINT []
CMD ["bash"]
