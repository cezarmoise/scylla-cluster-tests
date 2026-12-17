# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation; either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.
#
# See LICENSE for more details.
#
# Copyright (c) 2022 ScyllaDB
import logging
import pprint
import re
from contextlib import suppress
from functools import partial

from azure.core.exceptions import ResourceNotFoundError as AzureResourceNotFoundError
from azure.mgmt.compute.models import CommunityGalleryImageVersion, GalleryImageVersion

from sdcm.provision.network_configuration import azure_network_interfaces
from sdcm.utils.azure_utils import API_VERSIONS, AzureService
from sdcm.utils.scylla_sha import scylla_version_matches_sha, sha_selector
from sdcm.utils.version_utils import (
    SCYLLA_VERSION_GROUPED_RE,
    ComparableScyllaVersion,
    FullVersionTag,
    parse_scylla_version_tag,
)
from sdcm.utils.vm_arch import VmArch

LOGGER = logging.getLogger(__name__)

# The private gallery scylla-pkg publishes its builds to
PRIVATE_GALLERY_RESOURCE_GROUP = "SCYLLA-IMAGES"
PRIVATE_GALLERY_NAME = "scylladb_dev"

# Regex to detect ARM architecture from Azure instance type name.
# Azure ARM instances have a 'p' immediately after the vCPU digit(s),
# e.g. Standard_D8ps_v5, Standard_E4ps_v5, Standard_D2pds_v5
_AZURE_ARM_RE = re.compile(r"^Standard_[A-Z]+\d+p")


def azure_provisioner_config(params) -> dict:
    """Backend configuration an AzureProvisioner needs, derived from the test configuration.

    Shared by every code path that creates a provisioner so they cannot drift apart.
    """
    return {
        "azure_provision_stuck_vm_timeout": params.get("azure_provision_stuck_vm_timeout"),
        "azure_provision_stuck_vm_recreate_attempts": params.get("azure_provision_stuck_vm_recreate_attempts"),
        "azure_provision_stuck_vm_total_timeout": params.get("azure_provision_stuck_vm_total_timeout"),
        "azure_network_interfaces": azure_network_interfaces(params),
        "enterprise_disable_kms": bool(params.get("enterprise_disable_kms")),
    }


def get_arch_from_azure_instance_type(instance_type: str) -> VmArch:
    """Detect CPU architecture from Azure instance type name.

    Azure ARM instances use a 'p' suffix after the vCPU count digit(s)
    to denote Ampere Altra (ARM64) processors.

    Examples:
        Standard_D8ps_v5  -> ARM (has 'p' after '8')
        Standard_L8s_v3   -> X86 (no 'p' after '8')
        Standard_E4ps_v5  -> ARM
        Standard_D2pds_v5 -> ARM
    """
    if instance_type and _AZURE_ARM_RE.match(instance_type):
        return VmArch.ARM
    return VmArch.X86


def vmarch_to_azure(arch: VmArch) -> str:
    """Convert VmArch enum to Azure architecture format.

    Args:
        arch: VmArch enum value

    Returns:
        Azure architecture string (x64 or Arm64)

    Raises:
        ValueError: If architecture is not supported
    """
    if arch is VmArch.X86:
        return "x64"
    elif arch is VmArch.ARM:
        return "Arm64"
    else:
        raise ValueError(f"Unsupported architecture: {arch}")


def gallery_branch_of_build(version_tag: FullVersionTag) -> str:
    """Branch whose private gallery image definitions hold a build.

    scylla-pkg publishes dev builds under `master` and the builds of a release branch under
    `branch-<year>.<minor>`, e.g. `2026.1.18-0.20261213.897799b69020` under `branch-2026.1`.
    """
    if "dev" in version_tag.base_version:
        return "master"
    year, minor = version_tag.base_version.split(".")[:2]
    return f"branch-{year}.{minor}"


def gallery_image_names_of_branch(branch: str, arch: VmArch) -> tuple[str, str]:
    """Image definition names a branch's images may have: `<branch>-<arch>` (current) and `<branch>` (older)."""
    return f"{branch}-{vmarch_to_azure(arch)}", branch


def list_gallery_image_versions(azure_service: AzureService, gallery_image_name: str) -> list[GalleryImageVersion]:
    """Image versions of one image definition of the private gallery, or none if the definition does not exist."""
    with suppress(AzureResourceNotFoundError):
        return list(
            azure_service.compute.gallery_image_versions.list_by_gallery_image(
                resource_group_name=PRIVATE_GALLERY_RESOURCE_GROUP,
                gallery_name=PRIVATE_GALLERY_NAME,
                gallery_image_name=gallery_image_name,
            )
        )
    return []


def list_branch_gallery_image_versions(
    azure_service: AzureService, branch: str, arch: VmArch
) -> list[GalleryImageVersion]:
    """Image versions of a branch, from the first of its image definition names that has any."""
    for gallery_image_name in gallery_image_names_of_branch(branch, arch):
        if gallery_image_versions := list_gallery_image_versions(azure_service, gallery_image_name):
            return gallery_image_versions
    return []


def list_other_gallery_image_versions(
    azure_service: AzureService, searched_image_names: tuple[str, ...]
) -> list[GalleryImageVersion]:
    """Image versions of every image definition of the private gallery except the ones already searched."""
    gallery_image_versions = []
    with suppress(AzureResourceNotFoundError):
        for gallery_image in azure_service.compute.gallery_images.list_by_gallery(
            resource_group_name=PRIVATE_GALLERY_RESOURCE_GROUP, gallery_name=PRIVATE_GALLERY_NAME
        ):
            if gallery_image.name not in searched_image_names:
                gallery_image_versions += list_gallery_image_versions(azure_service, gallery_image.name)
    return gallery_image_versions


def filter_gallery_image_versions(
    gallery_image_versions: list[GalleryImageVersion], region_name: str, tags_to_search: dict
) -> tuple[list[GalleryImageVersion], list[str]]:
    """Non-debug image versions in the region whose tags match, and the matches whose Scylla version is unparsable."""
    matching = []
    unparsable_scylla_versions = []
    for image in gallery_image_versions:
        if image.location != region_name or image.tags.get("name", "").startswith("debug-"):
            continue
        image.tags["scylla_version"] = image.tags.get("scylla_version", image.tags.get("ScyllaVersion"))
        # Filter by tags; dev builds are tagged with a ~ separator (e.g. "2027.1.0~dev-0.20261216.054a1f49be25"),
        # which is compared as - like in the full version tag searched for
        for tag_name, expected_value in tags_to_search.items():
            actual_value = image.tags.get(tag_name)
            if isinstance(actual_value, str):
                actual_value = actual_value.replace("~", "-")
            if callable(expected_value):
                if not expected_value(actual_value):
                    break
            elif expected_value != actual_value:
                break
        else:
            if SCYLLA_VERSION_GROUPED_RE.match(image.tags.get("scylla_version")):
                matching.append(image)
            else:
                unparsable_scylla_versions.append(f"{image.name}: {image.tags.get('scylla_version')}")
    return matching, unparsable_scylla_versions


def get_scylla_images_private_galleries(
    scylla_version: str, region_name: str, arch: VmArch = VmArch.X86, azure_service: AzureService = AzureService()
) -> list[GalleryImageVersion]:
    """Images of the private gallery for a full version tag or a `branch:selector` spec, newest build first.

    A full version tag is looked up in the image definitions of the branch that builds it
    (see `gallery_branch_of_build`), and in all the other image definitions of the gallery
    when that branch does not have it.
    """
    version_bucket = scylla_version.split(":", 1)
    only_latest = False
    search_whole_gallery = False
    tags_to_search = {"arch": arch.value}

    # Check if this is a full version tag (e.g., "2024.2.5-0.20250221.cb9e2a54ae6d-1")
    if version_tag := parse_scylla_version_tag(scylla_version):
        # For full version tags, use exact matching with normalized version
        # Azure tags use ~ separator which gets normalized to - for matching
        tags_to_search["scylla_version"] = scylla_version.replace("~", "-")
        branch = gallery_branch_of_build(version_tag)
        search_whole_gallery = True
    elif len(version_bucket) == 1:
        return []
    else:
        # Branched version, like master:latest
        branch, selector = version_bucket
        tags_to_search["branch"] = branch
        only_latest = selector != "all"
        if sha := sha_selector(selector):
            tags_to_search["scylla_version"] = partial(scylla_version_matches_sha, sha=sha)

    output, unparsable_scylla_versions = filter_gallery_image_versions(
        list_branch_gallery_image_versions(azure_service, branch, arch), region_name, tags_to_search
    )
    if not output and search_whole_gallery:
        output, unparsable_scylla_versions = filter_gallery_image_versions(
            list_other_gallery_image_versions(azure_service, gallery_image_names_of_branch(branch, arch)),
            region_name,
            tags_to_search,
        )
    if unparsable_scylla_versions:
        LOGGER.warning("Couldn't parse scylla version from images: %s", str(unparsable_scylla_versions))
    output.sort(key=lambda img: int(SCYLLA_VERSION_GROUPED_RE.match(img.tags.get("scylla_version")).group("date")))

    if only_latest:
        return output[-1:]
    return output[::-1]


def get_scylla_images(
    scylla_version: str, region_name: str, arch: VmArch = VmArch.X86, azure_service: AzureService = AzureService()
) -> list[GalleryImageVersion]:
    version_bucket = scylla_version.split(":", 1)
    only_latest = False
    tags_to_search = {"arch": arch.value}
    if output := get_scylla_images_private_galleries(
        scylla_version=scylla_version, region_name=region_name, arch=arch, azure_service=azure_service
    ):
        return output

    # Check if this is a full version tag (e.g., "2024.2.5-0.20250221.cb9e2a54ae6d-1")
    if parse_scylla_version_tag(scylla_version):
        # For full version tags, use exact matching with normalized version
        # Azure tags use ~ separator which gets normalized to - for matching
        tags_to_search["scylla_version"] = scylla_version.replace("~", "-")
    elif len(version_bucket) == 1:
        if "." in scylla_version:
            # Plain version, like 4.5.0
            tags_to_search["scylla_version"] = lambda ver: (
                ver and ver.replace("~", "-").startswith(scylla_version) and "-dev" not in ver
            )
        else:
            # commit id
            tags_to_search["scylla_version"] = lambda ver: ver and scylla_version[:9] in ver
    else:
        # Branched version, like master:latest
        branch, selector = version_bucket
        tags_to_search["branch"] = branch
        only_latest = selector != "all"
        if sha := sha_selector(selector):
            tags_to_search["scylla_version"] = partial(scylla_version_matches_sha, sha=sha)
    output = []
    unparsable_scylla_versions = []
    with suppress(AzureResourceNotFoundError):
        gallery_image_versions = azure_service.compute.images.list_by_resource_group(
            resource_group_name="SCYLLA-IMAGES",
        )
        for image in gallery_image_versions:
            if image.location != region_name or image.name.startswith("debug-"):
                continue
            image.tags["scylla_version"] = image.tags.get("scylla_version", image.tags.get("ScyllaVersion"))
            # Filter by tags
            for tag_name, expected_value in tags_to_search.items():
                actual_value = image.tags.get(tag_name).replace("~", "-")
                if callable(expected_value):
                    if not expected_value(actual_value):
                        break
                elif expected_value != actual_value:
                    break
            else:
                if SCYLLA_VERSION_GROUPED_RE.match(image.tags.get("scylla_version")):
                    output.append(image)
                else:
                    unparsable_scylla_versions.append(f"{image.name}: {image.tags.get('scylla_version')}")
    if unparsable_scylla_versions:
        LOGGER.warning("Couldn't parse scylla version from images: %s", str(unparsable_scylla_versions))
    output.sort(key=lambda img: int(SCYLLA_VERSION_GROUPED_RE.match(img.tags.get("scylla_version")).group("date")))

    if only_latest:
        return output[-1:]
    return output[::-1]


def get_released_scylla_images(
    scylla_version: str, region_name: str, arch: VmArch = VmArch.X86, azure_service: AzureService = AzureService()
) -> list[CommunityGalleryImageVersion]:
    if arch != VmArch.X86:
        LOGGER.warning("--arch option not implemented currently for Azure machine images.")
    branch_version = ".".join(scylla_version.split(".")[:2])
    if ComparableScyllaVersion(branch_version) < "2025.1.0":
        gallery_image_name = f"scylla-enterprise-{branch_version}"
    else:
        gallery_image_name = f"scylla-{branch_version}"
    community_gallery_images = azure_service.compute.community_gallery_image_versions.list(
        location=region_name,
        gallery_image_name=gallery_image_name,
        public_gallery_name="scylladb-7e8d8a04-23db-487d-87ec-0e175c0615bb",
        api_version=API_VERSIONS["Microsoft.Compute/locations/communityGalleries"],
    )
    community_gallery_images: list[CommunityGalleryImageVersion] = list(community_gallery_images)
    community_gallery_images.sort(key=lambda x: x.properties.published_date, reverse=True)

    # a specific version was asked, return only that version
    if branch_version != scylla_version:
        specific_version = [image for image in community_gallery_images if image.name == scylla_version]
        assert specific_version, f"`{scylla_version}` wasn't found in:\n{pprint.pformat(community_gallery_images)}"
        return specific_version

    return community_gallery_images


IMAGE_URL_REGEX = re.compile(
    r".*/resourceGroups/(?P<resource_group_name>.*)/providers/Microsoft.Compute/images/(?P<image_name>.*)"
)


COMMUNITY_IMAGE_URL_REGEX = re.compile(
    r".*/CommunityGalleries/(?P<public_gallery_name>.*)/Images/(?P<gallery_image_name>.*)/Versions/(?P<version>.*)"
)


PRIVATE_GALLERY_IMAGE_URL_REGEX = re.compile(
    r".*/subscriptions/([^/]+)/resourceGroups/(?P<resource_group_name>[^/]+)/providers/Microsoft.Compute/galleries/(?P<gallery_name>[^/]+)/images/(?P<gallery_image_name>[^/]+)/versions/(?P<gallery_image_version_name>[^/]+)"
)


MARKETPLACE_URN_REGEX = re.compile(
    r"^(?P<publisher>[^:/\s]+):(?P<offer>[^:/\s]+):(?P<sku>[^:/\s]+):(?P<version>[^:/\s]+)$"
)


def get_image_tags(link: str) -> dict:
    if match := IMAGE_URL_REGEX.search(link):
        params = match.groupdict()
        azure_image: GalleryImageVersion = AzureService.real_cloud().compute.images.get(**params)
        return azure_image.tags
    elif match := PRIVATE_GALLERY_IMAGE_URL_REGEX.search(link):
        params = match.groupdict()
        azure_image: GalleryImageVersion = AzureService.real_cloud().compute.gallery_image_versions.get(**params)
        return azure_image.tags
    elif match := COMMUNITY_IMAGE_URL_REGEX.search(link):
        params = match.groupdict()
        return dict(scylla_version=params.get("version"), user_data_format_version="3")
    elif match := MARKETPLACE_URN_REGEX.match(link):
        version = match.group("version")
        if version == "latest":
            return dict(user_data_format_version="3")
        return dict(scylla_version=version, user_data_format_version="3")
    return {}
