# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import re
from codecs import BOM_UTF8
from hashlib import sha256
from io import BytesIO
from pathlib import Path

from django.core.exceptions import ValidationError
from django.utils.translation import gettext
from lxml import etree

from weblate.utils.validators import validate_filename

GETTEXT_DATA_DIR = Path(__file__).resolve().parent / "extractors" / "gettext"
ITS_NAMESPACE = "http://www.w3.org/2005/11/its"
GETTEXT_NAMESPACE = "https://www.gnu.org/s/gettext/ns/its/extensions/1.0"

# Repository-provided rules are validated in web and Celery processes, so keep
# their parsing and XPath compilation resource usage predictably bounded.
MAX_RULE_FILE_SIZE = 1024 * 1024
MAX_RULES_TOTAL_SIZE = 10 * MAX_RULE_FILE_SIZE
MAX_RULE_FILES = 100
MAX_RULE_ELEMENTS = 10_000
MAX_RULE_XPATHS = 1_000
MAX_RULE_XPATH_LENGTH = 4_096
MAX_RULE_NAMESPACES = 100
MAX_RULE_NAMESPACE_URI_LENGTH = 1_024
MAX_RULE_ATTRIBUTES = 10_000

# Encoding from the XML declaration, optionally preceded by a UTF-8 BOM.
RULE_ENCODING_RE = re.compile(
    rb"""\A(?:\xef\xbb\xbf)?<\?xml\s[^>]*?encoding\s*=\s*["']([^"']*)["']"""
)


def validate_rule_file_size(filename: Path) -> None:
    if filename.stat().st_size > MAX_RULE_FILE_SIZE:
        raise ValidationError(gettext("ITS rule file is too large."))


def validate_rule_encoding(content: bytes) -> None:
    """
    Reject rules declaring an encoding other than UTF-8.

    xgettext makes libxml2 read the rules as UTF-8 regardless of the XML
    declaration. Refuse conflicting declarations instead of relying on lxml
    and xgettext, which may use different libxml2 builds, resolving the
    conflict the same way.
    """
    declared = RULE_ENCODING_RE.match(content)
    if declared and declared[1].lower() not in {b"utf-8", b"utf8"}:
        raise ValidationError(gettext("ITS rules must be encoded in UTF-8."))


def validate_rule_xpath(value: str, count: int) -> None:
    if count > MAX_RULE_XPATHS:
        raise ValidationError(
            gettext("ITS rule file contains too many XPath expressions.")
        )
    if len(value) > MAX_RULE_XPATH_LENGTH:
        raise ValidationError(gettext("ITS XPath expression is too long."))
    # Prefixes are resolved when the expression is evaluated by xgettext.
    # Passing every in-scope namespace here only makes syntax checking costly.
    etree.XPath(value)


def validate_rule_namespaces(root: etree._Element) -> None:
    for count, (_, namespace) in enumerate(
        etree.iterwalk(root, events=("start-ns",)), start=1
    ):
        if count > MAX_RULE_NAMESPACES:
            raise ValidationError(
                gettext("ITS rule file contains too many namespace declarations.")
            )
        if namespace is None:
            continue
        if len(namespace[1]) > MAX_RULE_NAMESPACE_URI_LENGTH:
            raise ValidationError(gettext("ITS rule namespace URI is too long."))


def validate_rule_attributes(root: etree._Element) -> None:
    count = 0
    for element in root.iter():
        count += len(element.attrib)
        if count > MAX_RULE_ATTRIBUTES:
            raise ValidationError(
                gettext("ITS rule file contains too many attributes.")
            )


def validate_rule_collection(file_count: int, total_size: int) -> None:
    if file_count > MAX_RULE_FILES:
        raise ValidationError(gettext("Too many ITS rule files."))
    if total_size > MAX_RULES_TOTAL_SIZE:
        raise ValidationError(gettext("ITS rule files are too large."))


def is_rule_file(filename: Path) -> bool:
    """
    Check whether gettext can load the file as an ITS rule.

    gettext matches the end of the filename, while Path.suffix is empty for
    names such as "..loc" where only dots precede the extension.
    """
    return filename.name.endswith((".its", ".loc"))


def get_bundled_rules_fingerprint(directory: Path) -> str:
    """Fingerprint the bundled rules, including their locating filenames."""
    digest = sha256()
    for path in sorted((directory / "its").iterdir()):
        if is_rule_file(path) and path.is_file():
            digest.update(path.name.encode("utf-8"))
            digest.update(b"\0")
            digest.update(sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def validate_data_dirs(value: object) -> list[str]:
    """Validate the serialized configuration, including at runtime."""
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValidationError(gettext("ITS directories must be a list of strings."))
    for name in value:
        if not name or ":" in name or "\\" in name or ".." in Path(name).parts:
            raise ValidationError(gettext("Invalid ITS directory path."))
        if name != ".":
            validate_filename(name)
    return value


def validate_rule_file(filename: Path) -> None:
    """Check rules without loading DTDs, entities, or external resources."""
    validate_rule_file_size(filename)
    content = filename.read_bytes()
    validate_rule_encoding(content)
    parser = etree.XMLParser(
        # Decode the rules the same way as xgettext does
        encoding="utf-8",
        resolve_entities=False,
        load_dtd=False,
        no_network=True,
        remove_comments=True,
        remove_pis=True,
    )
    # libxml2 on macOS rejects a UTF-8 BOM when its encoding is forced.
    tree = etree.parse(BytesIO(content.removeprefix(BOM_UTF8)), parser)
    if tree.docinfo.doctype:
        raise ValidationError(gettext("ITS rules must not contain a document type."))
    root = tree.getroot()
    is_locating = filename.name.endswith(".loc")
    expected = "locatingRules" if is_locating else f"{{{ITS_NAMESPACE}}}rules"
    if root.tag != expected:
        raise ValidationError(gettext("Invalid ITS rule document root."))
    validate_rule_namespaces(root)
    validate_rule_attributes(root)
    xpath_count = 0
    for element_count, element in enumerate(root.iter(), start=1):
        if element_count > MAX_RULE_ELEMENTS:
            raise ValidationError(gettext("ITS rule file contains too many elements."))
        if not isinstance(element.tag, str):
            raise ValidationError(gettext("Unsupported ITS rule content."))
        tag = etree.QName(element)
        if is_locating:
            if tag.namespace or tag.localname not in {
                "locatingRules",
                "locatingRule",
                "documentRule",
            }:
                raise ValidationError(gettext("Unsupported ITS locating rule."))
            if tag.localname == "locatingRule" and not element.get("pattern"):
                raise ValidationError(gettext("ITS locating rules require a pattern."))
            if (
                tag.localname == "locatingRule"
                and not element.get("target")
                and element.find("documentRule") is None
            ):
                raise ValidationError(
                    gettext("ITS locating rules require a target or a document rule.")
                )
            if tag.localname == "documentRule" and not element.get("target"):
                raise ValidationError(gettext("ITS document rules require a target."))
        elif tag.namespace not in {ITS_NAMESPACE, GETTEXT_NAMESPACE}:
            raise ValidationError(gettext("Unsupported ITS rule namespace."))
        for attribute, value in element.attrib.items():
            name = etree.QName(attribute).localname
            if name in {"href", "base", "schemaLocation", "noNamespaceSchemaLocation"}:
                raise ValidationError(
                    gettext("External ITS rule references are not allowed.")
                )
            if name == "target":
                validate_rule_target(filename, value)
            if name == "selector" or name.endswith("Pointer"):
                xpath_count += 1
                validate_rule_xpath(value, xpath_count)


def validate_rule_target(filename: Path, value: str) -> None:
    if (
        not value.endswith(".its")
        or "/" in value
        or "\\" in value
        or ":" in value
        or value.startswith(".")
    ):
        raise ValidationError(
            gettext("ITS targets must name a rule in the same directory.")
        )
    target = filename.parent / value
    if target.is_symlink() or not target.is_file():
        raise ValidationError(gettext("ITS target is missing or is a symbolic link."))


def resolve_data_dirs(root: Path, names: object) -> list[Path]:
    """Resolve and validate repository-local gettext data directories."""
    result = []
    file_count = total_size = 0
    for name in validate_data_dirs(names):
        relative = Path(name) / "its"
        directory = root
        for part in relative.parts:
            directory /= part
            if directory.is_symlink():
                raise ValidationError(
                    gettext("ITS directories must not contain symbolic links.")
                )
        if not directory.is_dir():
            raise ValidationError(
                gettext("ITS directory does not exist: %(path)s"),
                params={"path": relative},
            )
        for filename in sorted(directory.iterdir()):
            if not is_rule_file(filename):
                continue
            if filename.is_symlink() or not filename.is_file():
                raise ValidationError(
                    gettext("ITS rules must be regular files, not symbolic links.")
                )
            try:
                file_count += 1
                total_size += filename.stat().st_size
                validate_rule_collection(file_count, total_size)
                validate_rule_file(filename)
            except ValidationError as error:
                raise ValidationError(
                    gettext("Invalid ITS rule %(path)s: %(error)s"),
                    params={
                        "path": filename.relative_to(root),
                        "error": " ".join(error.messages),
                    },
                ) from error
            except (OSError, etree.LxmlError) as error:
                raise ValidationError(
                    gettext("Could not parse ITS rule: %(path)s"),
                    params={"path": filename.relative_to(root)},
                ) from error
        result.append(directory.parent)
    return result
