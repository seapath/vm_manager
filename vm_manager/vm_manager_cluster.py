#!/usr/bin/env python3
# Copyright (C) 2021, RTE (http://www.rte-france.com)
# Copyright (C) 2024 Savoir-faire Linux Inc.
# SPDX-License-Identifier: Apache-2.0

import os
import sys
import logging
import re
import datetime
from errno import ENOENT
import xml.etree.ElementTree as ElementTree
import configparser
import subprocess
import json

from .helpers.rbd_manager import RbdManager
from .helpers.pacemaker import Pacemaker
from .helpers.libvirt import LibVirtManager
from .xml_utils import prepare_xml_base, check_uuid_conflict

XML_PACEMAKER_PATH = "/etc/pacemaker"

CEPH_CONF = "/etc/ceph/ceph.conf"
POOL_NAME = "rbd"
NAMESPACE = ""

RESERVED_NAMES = ["xml"]
OS_DISK_PREFIX = "system_"
DATA_DISK_PREFIX = "data_"

# Host names stored in RBD metadata and later reused by root-run cluster
# paths. Keep this strict: the value is persisted on a shared image and
# re-read on every node that acts on the VM.
HOST_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

logger = logging.getLogger(__name__)

"""
A module to manage VMs in Seapath cluster.
"""


def _additional_disk_name(index, vm_name):
    """Return the Ceph image name for an additional disk."""
    return DATA_DISK_PREFIX + vm_name + "_" + str(index)


def list_all_uuids():
    """
    Return dict mapping UUID strings to VM names by reading XML
    metadata from each VM's system disk in the RBD cluster.
    """
    uuids = {}
    with RbdManager(CEPH_CONF, POOL_NAME, NAMESPACE) as rbd:
        for vm_name in rbd.list_groups():
            disk_name = OS_DISK_PREFIX + vm_name
            try:
                xml_str = rbd.get_image_metadata(disk_name, "xml")
                xml_root = ElementTree.fromstring(xml_str)
                vm_uuid = xml_root.findtext("uuid")
                if vm_uuid:
                    uuids[vm_uuid] = vm_name
            except Exception:
                logger.warning(
                    "Could not read UUID for VM %s, skipping",
                    vm_name,
                )
    return uuids


def _check_name(name):
    """
    Raise ValueError if name is an empty string, contains special
    characters or is inside the RESERVED_NAMES list.
    """
    if name in RESERVED_NAMES:
        raise ValueError("Parameter " + name + " is a reserved word")
    if (
        not name
        or not isinstance(name, str)
        or not bool(re.match("^[a-zA-Z0-9]*$", name))
    ):
        raise ValueError("Parameter must not contain spaces or special chars")


def _check_host(host):
    """
    Raise ValueError if host is not a valid host name.

    Valid host names start with an alphanumeric character and only contain
    alphanumerics, dots, hyphens and underscores.
    """
    if not isinstance(host, str) or not HOST_PATTERN.fullmatch(host):
        raise ValueError(f"Invalid host name: {host!r}")


def _create_vm_group(vm_name, force=False):
    """
    Create vm_name group and check its creation. Group can be
    overwritten if force is set to True.
    """
    with RbdManager(CEPH_CONF, POOL_NAME, NAMESPACE) as rbd:

        # Check if VM already exists and overwrite it if force is enabled
        if rbd.group_exists(vm_name):
            if force:
                remove(vm_name)
            else:
                raise Exception("VM " + vm_name + " already exists")

        # Group creation
        rbd.create_group(vm_name)
        if not rbd.group_exists(vm_name):
            raise Exception("Could not create group " + vm_name)

    logger.info("VM group " + vm_name + " created successfully")


def _get_ceph_hosts_xml(port=6789):
    """
    Runs 'ceph orch host ls' to retrieve hostnames and returns
    them as XML lines in a single string.

    :param port: Port number to include in the XML (default 6789)
    :return: str - XML lines
    """
    cmd = [
        "bash",
        "-c",
        "ceph orch host ls -f json-pretty | jq -r '.[].hostname'",
    ]

    result = subprocess.run(cmd, capture_output=True, text=True, check=True)
    hostnames = [
        line.strip() for line in result.stdout.splitlines() if line.strip()
    ]

    xml_lines = "\n".join(
        f'<host name="{h}" port="{port}" />' for h in hostnames
    )
    return xml_lines


def _create_xml(xml, vm_name, target_disk_bus="virtio", additional_disks=None):
    """
    Creates a libvirt configuration file according to xml and
    disk_name parameters.

    :param xml: the base libvirt XML string to be used as template for the VM
                configuration
    :param vm_name: the VM name to be set in the libvirt XML configuration
    :param: target_disk_bus: bus type of the VM system disk inside the VM.
            Should be a valid type recognized by libvirt, see https://libvirt.org/formatdomain.html#devices.
            Default: virtio
    :param: additional_disks: optional list of Ceph image names.
        Each entry produces an additional RBD disk element.
    """
    disk_name = OS_DISK_PREFIX + vm_name
    xml_root = prepare_xml_base(xml, vm_name)
    rbd_secret = None
    hosts_list = _get_ceph_hosts_xml()
    with LibVirtManager() as libvirt_manager:
        libvirt_secrets = libvirt_manager.get_virsh_secrets()
        for secret, secret_value in libvirt_secrets.items():
            if secret == "client.libvirt secret":
                rbd_secret = secret_value
    if not rbd_secret:
        raise Exception("Can't found rbd secret")
    disk_xml = ElementTree.fromstring(
        """
<disk type="network" device="disk">
  <driver name="qemu" type="raw" cache="writeback" />
  <auth username="libvirt">
    <secret type="ceph" uuid="{}" />
  </auth>
  <source protocol="rbd" name="{}/{}">
    {}
  </source>
  <target dev="vda" bus="{}" />
</disk>
""".format(
            rbd_secret, POOL_NAME, disk_name, hosts_list, target_disk_bus
        )
    )
    xml_root.find("devices").append(disk_xml)

    # Append additional RBD disks
    if additional_disks:
        for i, ceph_image in enumerate(additional_disks):
            dev_letter = chr(ord("b") + i)
            extra_disk_xml = ElementTree.fromstring(
                """
<disk type="network" device="disk">
  <driver name="qemu" type="raw" cache="writeback" />
  <auth username="libvirt">
    <secret type="ceph" uuid="{}" />
  </auth>
  <source protocol="rbd" name="{}/{}">
    {}
  </source>
  <target dev="vd{}" bus="{}" />
</disk>
""".format(
                    rbd_secret,
                    POOL_NAME,
                    ceph_image,
                    hosts_list,
                    dev_letter,
                    target_disk_bus,
                )
            )
            xml_root.find("devices").append(extra_disk_xml)

    ElementTree.indent(xml_root, space="  ")
    return ElementTree.tostring(xml_root, encoding="unicode")


def _configure_vm(vm_options):
    """
    Configure VM vm_name: set initial metadata, define libvirt xml
    configuration and add it on Pacemaker if enable is set to True.
    """

    # Validate placement constraints before writing anything to the shared
    # RBD metadata, where a bad value would outlive this call.
    for host_option in ("pinned_host", "preferred_host"):
        if host_option in vm_options:
            _check_host(vm_options[host_option])

    # Build list of additional Ceph disk names for XML generation
    additional_count = vm_options.get(
        "_known_additional_count",
        len(vm_options.get("additional_disks", [])),
    )
    additional_ceph_disks = [
        _additional_disk_name(i, vm_options["name"])
        for i in range(additional_count)
    ]

    xml = _create_xml(
        vm_options["base_xml"],
        vm_options["name"],
        vm_options["disk_bus"],
        additional_disks=additional_ceph_disks or None,
    )

    # Add to group and set initial metadata
    with RbdManager(CEPH_CONF, POOL_NAME, NAMESPACE) as rbd:
        disk_name = OS_DISK_PREFIX + vm_options["name"]
        rbd.add_image_to_group(disk_name, vm_options["name"])
        logger.info(
            "Image " + disk_name + " added to group " + vm_options["name"]
        )

        # Add additional disks to the group
        for ceph_name in additional_ceph_disks:
            rbd.add_image_to_group(ceph_name, vm_options["name"])
            logger.info(
                "Image " + ceph_name + " added to group " + vm_options["name"]
            )

        rbd.set_image_metadata(disk_name, "vm_name", vm_options["name"])
        rbd.set_image_metadata(disk_name, "xml", xml)
        rbd.set_image_metadata(disk_name, "_base_xml", vm_options["base_xml"])
        if vm_options.get("live_migration"):
            rbd.set_image_metadata(disk_name, "_live_migration", "true")
        if "migration_user" in vm_options:
            rbd.set_image_metadata(
                disk_name, "_migration_user", vm_options["migration_user"]
            )
        if "stop_timeout" in vm_options:
            rbd.set_image_metadata(
                disk_name, "_stop_timeout", vm_options["stop_timeout"]
            )
        if "migrate_to_timeout" in vm_options:
            rbd.set_image_metadata(
                disk_name,
                "_migrate_to_timeout",
                vm_options["migrate_to_timeout"],
            )
        if "migration_downtime" in vm_options:
            rbd.set_image_metadata(
                disk_name,
                "_migration_downtime",
                vm_options["migration_downtime"],
            )
        if "pinned_host" in vm_options:
            rbd.set_image_metadata(
                disk_name, "_pinned_host", vm_options["pinned_host"]
            )
        elif "preferred_host" in vm_options:
            rbd.set_image_metadata(
                disk_name, "_preferred_host", vm_options["preferred_host"]
            )
        if "crm_config_cmd" in vm_options:
            vm_options["crm_config_cmd_multiline"] = """{}""".format(
                "\n".join(vm_options["crm_config_cmd"])
            )
            rbd.set_image_metadata(
                disk_name,
                "_crm_config_cmd",
                vm_options["crm_config_cmd_multiline"],
            )
        if "priority" in vm_options:
            rbd.set_image_metadata(
                disk_name, "_priority", vm_options["priority"]
            )
        if "metadata" in vm_options:
            for name, data in vm_options["metadata"].items():
                rbd.set_image_metadata(disk_name, name, data)
        rbd.set_image_metadata(disk_name, "_disk_bus", vm_options["disk_bus"])
        for pacemaker_arg in (
            "pacemaker_meta",
            "pacemaker_params",
            "pacemaker_utilization",
        ):
            if pacemaker_arg in vm_options:
                rbd.set_image_metadata(
                    disk_name,
                    f"_{pacemaker_arg}",
                    json.dumps(vm_options[pacemaker_arg]),
                )

        # Store additional disk count as metadata on the system disk
        if additional_ceph_disks:
            rbd.set_image_metadata(
                disk_name,
                "_additional_disks",
                json.dumps(len(additional_ceph_disks)),
            )
        if "seapath_alloc" in vm_options:
            rbd.set_image_metadata(
                disk_name,
                "_seapath_alloc",
                vm_options["seapath_alloc"],
            )

    logger.info("Image " + disk_name + " initial metadata set")

    # Define libvirt xml configuration
    with LibVirtManager() as lvm:
        lvm.define(xml)
        lvm.undefine(vm_options["name"])
    logger.info("libvirt xml config defined for VM " + vm_options["name"])

    # Enable on Pacemaker
    if "enable" not in vm_options or (
        "enable" in vm_options and vm_options["enable"]
    ):
        if "nostart" not in vm_options:
            vm_options["nostart"] = False
        enable_vm(vm_options["name"], vm_options["nostart"])


def _get_observer_host():
    """
    Get the observer host stored in /etc/cluster.conf
    """
    parser = configparser.ConfigParser()
    with open("/etc/cluster.conf", "r") as fd:
        parser.read_file(fd)
    if "observer" in parser["machines"]:
        return parser["machines"]["observer"]
    else:
        return None


def _get_remote_nodes():
    """
    Get the remote nodes from the crm_mon xml
    """
    pacemaker_xml = ElementTree.fromstring(
        subprocess.getoutput("crm_mon --output-as xml")
    )
    nodes = pacemaker_xml.find("nodes")

    remote_nodes = []
    for node in nodes:
        if node.get("type") == "remote":
            remote_nodes.append(node.get("name"))
    return remote_nodes


def list_vms(enabled=False):
    """
    Return a list of the VMs.

    :param enabled: if True only list enabled VMs, otherwise list all of them
    :return: the VM list
    """
    if enabled:
        return Pacemaker.list_resources()
    else:
        with RbdManager(CEPH_CONF, POOL_NAME, NAMESPACE) as rbd:
            return rbd.list_groups()


def create(vm_options_with_nones):
    """
    Create a new VM

    The VM will never switch to another host
    """
    # Validate parameters and required files
    vm_options = {
        k: v for k, v in vm_options_with_nones.items() if v is not None
    }
    _check_name(vm_options["name"])

    if "metadata" in vm_options:
        if not isinstance(vm_options["metadata"], dict):
            raise ValueError("metadata parameter must be a dictionary")

        for name, value in vm_options["metadata"].items():
            _check_name(name)

    for pacemaker_arg in (
        "pacemaker_meta",
        "pacemaker_params",
        "pacemaker_utilization",
    ):
        if pacemaker_arg in vm_options:
            if not isinstance(vm_options[pacemaker_arg], dict):
                raise ValueError(
                    f"{pacemaker_arg} parameter must be a dictionary"
                )

    files_to_check = [CEPH_CONF, vm_options["image"]]
    files_to_check.extend(vm_options.get("additional_disks", []))
    for f in files_to_check:
        if not os.path.isfile(f):
            raise IOError(ENOENT, "Could not find file", f)

    if "pinned_host" in vm_options:
        _check_host(vm_options["pinned_host"])
    if "preferred_host" in vm_options:
        _check_host(vm_options["preferred_host"])

    if "pinned_host" in vm_options and not Pacemaker.is_valid_host(
        vm_options["pinned_host"]
    ):
        pinned_host = vm_options["pinned_host"]
        raise Exception(f"{pinned_host} is not valid hypervisor")
    if "preferred_host" in vm_options and not Pacemaker.is_valid_host(
        vm_options["preferred_host"]
    ):
        preferred_host = vm_options["preferred_host"]
        raise Exception(f"{preferred_host} is not a valid hypervisor")

    try:
        progress = vm_options["progress"]
    except KeyError:
        progress = False

    # Check for UUID collision before importing the disk
    xml = _create_xml(
        vm_options["base_xml"],
        vm_options["name"],
        vm_options.get("disk_bus", "virtio"),
    )
    check_uuid_conflict(xml, list_all_uuids)

    # Create VM group
    if "force" not in vm_options:
        vm_options["force"] = False
    _create_vm_group(vm_options["name"], vm_options["force"])

    with RbdManager(CEPH_CONF, POOL_NAME, NAMESPACE) as rbd:

        try:
            # Overwrite image if necessary
            disk_name = OS_DISK_PREFIX + vm_options["name"]
            if rbd.image_exists(disk_name):
                rbd.remove_image(disk_name)

            # Import qcow2 system disk
            logger.info("Import qcow2 disk")
            rbd.import_qcow2(vm_options["image"], disk_name, progress)
            if not rbd.image_exists(disk_name):
                raise RuntimeError(
                    "Could not import qcow2: " + vm_options["image"]
                )

            # Import additional disks
            for i, filepath in enumerate(
                vm_options.get("additional_disks", [])
            ):
                add_disk_name = _additional_disk_name(i, vm_options["name"])
                if rbd.image_exists(add_disk_name):
                    rbd.remove_image(add_disk_name)
                logger.info(
                    "Import additional disk %s as %s", filepath, add_disk_name
                )
                rbd.import_qcow2(filepath, add_disk_name, progress)
                if not rbd.image_exists(add_disk_name):
                    raise RuntimeError("Could not import qcow2: " + filepath)
            # Configure VM
            vm_options["disk_name"] = disk_name
            if "disk_bus" not in vm_options:
                vm_options["disk_bus"] = "virtio"
            _configure_vm(vm_options)

        except Exception as err:
            remove(vm_options["name"])
            raise err

    logger.info("VM " + vm_options["name"] + " created successfully")


def add_to_cluster(vm_options_with_nones):
    """
    Add an existing libvirt VM to the cluster.

    Retrieves the VM XML from libvirt, strips its disk devices, and calls
    create() to register it in Ceph/Pacemaker.

    :param vm_options_with_nones: dict with the following keys:

        - **name**: existing libvirt VM name (required)
        - **image**: path to the disk image to import into Ceph (optional,
          defaults to the disk path from the libvirt VM definition)
        - **new_name**: optional new VM name (if omitted, keeps original name)
        - plus all optional ``create()`` args (disable, force, metadata, ...)
    """
    vm_options = {
        k: v for k, v in vm_options_with_nones.items() if v is not None
    }
    src_name = vm_options["name"]
    target_name = vm_options.get("new_name", src_name)
    _check_name(target_name)

    with LibVirtManager() as lvm:
        if src_name not in lvm.list():
            raise Exception("VM " + src_name + " does not exist in libvirt")
        xml = lvm._conn.lookupByName(src_name).XMLDesc(0)

    # Strip existing disk devices so _create_xml can add the Ceph RBD disk
    # and extract the disk path if not provided
    xml_root = ElementTree.fromstring(xml)
    devices = xml_root.find("devices")
    if devices is not None:
        disks = devices.findall("disk")
        if len(disks) > 1:
            raise Exception(
                "VM "
                + src_name
                + " has more than one disk, which is not"
                + " supported in cluster mode"
            )
        for disk in disks:
            if "image" not in vm_options:
                source = disk.find("source")
                if source is not None:
                    disk_path = source.get("file") or source.get("dev")
                    if disk_path:
                        vm_options["image"] = disk_path
            devices.remove(disk)
    if "image" not in vm_options:
        raise Exception(
            "Could not determine disk image path from VM " + src_name
        )
    # Remove UUID when renaming to avoid conflicts with the source VM
    if target_name != src_name:
        existing_uuid = xml_root.find("uuid")
        if existing_uuid is not None:
            xml_root.remove(existing_uuid)

    clean_xml = ElementTree.tostring(xml_root, encoding="unicode")

    # If keeping the same name, remove from libvirt first to avoid conflicts
    if target_name == src_name:
        with LibVirtManager() as lvm:
            domain = lvm._conn.lookupByName(src_name)
            if domain.isActive():
                domain.destroy()
            lvm.undefine(src_name)

    vm_options["name"] = target_name
    vm_options["base_xml"] = clean_xml
    create(vm_options)
    logger.info("VM " + src_name + " imported as " + target_name)


def remove(vm_name):
    """
    Remove a VM from cluster

    :param vm_name: the VM name to be removed
    """

    # Disable from Pacemaker
    disable_vm(vm_name)

    # Undefine configuration from libvirt
    with LibVirtManager() as lvm:
        if vm_name in lvm.list():
            lvm.undefine(vm_name)

    # Remove group and all images from RBD cluster
    with RbdManager(CEPH_CONF, POOL_NAME, NAMESPACE) as rbd:

        disk_name = OS_DISK_PREFIX + vm_name

        # Collect all images in the group before removing the group
        all_images = []
        if rbd.group_exists(vm_name):
            all_images = rbd.list_group_images(vm_name)
            rbd.remove_group(vm_name)

        # Ensure system disk is in the removal list
        if disk_name not in all_images:
            all_images.append(disk_name)

        # Remove all images
        for img in all_images:
            if rbd.image_exists(img):
                rbd.remove_image(img)

        if rbd.group_exists(vm_name):
            raise Exception("Could not remove group " + vm_name)

        for img in all_images:
            if rbd.image_exists(img):
                raise RuntimeError("Could not remove image " + img)

    logger.info("VM " + vm_name + " removed")


def enable_vm(vm_name, nostart=False):
    """
    Enable a VM in Pacemaker

    :param vm_name: the VM name to be enabled
    """

    with Pacemaker(vm_name) as p:

        if vm_name not in p.list_resources():
            xml_path = os.path.join(XML_PACEMAKER_PATH, vm_name + ".xml")
            disk_name = OS_DISK_PREFIX + vm_name
            preferred_host = None
            pinned_host = None
            crm_config_cmd = None
            priority = "0"
            live_migration = "false"
            migration_user = "root"
            stop_timeout = "30"
            migrate_to_timeout = "120"
            migration_downtime = "0"
            remote_node = None
            remote_node_address = None
            remote_node_port = None
            remote_node_timeout = None
            custom_meta = {}
            custom_params = {}
            custom_utilization = {}

            with RbdManager(CEPH_CONF, POOL_NAME, NAMESPACE) as rbd:
                try:
                    preferred_host = rbd.get_image_metadata(
                        disk_name, "_preferred_host"
                    )
                except KeyError:
                    pass
                try:
                    pinned_host = rbd.get_image_metadata(
                        disk_name, "_pinned_host"
                    )
                except KeyError:
                    pass
                try:
                    live_migration_str = rbd.get_image_metadata(
                        disk_name, "_live_migration"
                    )
                    if live_migration_str == "true":
                        live_migration = "true"
                except KeyError:
                    pass
                try:
                    migration_user = rbd.get_image_metadata(
                        disk_name, "_migration_user"
                    )
                except KeyError:
                    pass
                try:
                    stop_timeout = rbd.get_image_metadata(
                        disk_name, "_stop_timeout"
                    )
                except KeyError:
                    pass
                try:
                    migrate_to_timeout = rbd.get_image_metadata(
                        disk_name, "_migrate_to_timeout"
                    )
                except KeyError:
                    pass
                try:
                    migration_downtime = rbd.get_image_metadata(
                        disk_name, "_migration_downtime"
                    )
                except KeyError:
                    pass
                try:
                    crm_config_cmd_multi = rbd.get_image_metadata(
                        disk_name, "_crm_config_cmd"
                    )
                    crm_config_cmd = crm_config_cmd_multi.split("\n")
                except KeyError:
                    pass
                try:
                    priority = rbd.get_image_metadata(disk_name, "_priority")
                except KeyError:
                    pass
                try:
                    remote_node = rbd.get_image_metadata(
                        disk_name, "_remote_node"
                    )
                except KeyError:
                    pass
                try:
                    remote_node_address = rbd.get_image_metadata(
                        disk_name, "_remote_node_address"
                    )
                except KeyError:
                    pass
                try:
                    remote_node_port = rbd.get_image_metadata(
                        disk_name, "_remote_node_port"
                    )
                except KeyError:
                    pass
                try:
                    remote_node_timeout = rbd.get_image_metadata(
                        disk_name, "_remote_node_timeout"
                    )
                except KeyError:
                    pass
                try:
                    custom_meta = json.loads(
                        rbd.get_image_metadata(disk_name, "_pacemaker_meta")
                    )
                except KeyError:
                    pass
                if type(custom_meta) is not dict:
                    raise ValueError("Custom metadata must be a dictionary")
                try:
                    custom_params = json.loads(
                        rbd.get_image_metadata(disk_name, "_pacemaker_params")
                    )
                except KeyError:
                    pass
                if type(custom_params) is not dict:
                    raise ValueError("Custom params must be a dictionary")
                try:
                    custom_utilization = json.loads(
                        rbd.get_image_metadata(
                            disk_name, "_pacemaker_utilization"
                        )
                    )
                except KeyError:
                    pass
                if type(custom_utilization) is not dict:
                    raise ValueError("Custom utilization must be a dictionary")

            # Metadata comes from the shared image: validate it again before
            # it is handed to the root-run placement helpers.
            if pinned_host is not None:
                _check_host(pinned_host)
            if preferred_host is not None:
                _check_host(preferred_host)
            if pinned_host and not Pacemaker.is_valid_host(pinned_host):
                raise Exception(f"{pinned_host} is not valid hypervisor")
            if preferred_host and not Pacemaker.is_valid_host(preferred_host):
                raise Exception(f"{preferred_host} is not valid hypervisor")
            vm_options = {
                "xml": xml_path,
                "start_timeout": "120",
                "stop_timeout": stop_timeout,
                "monitor_timeout": "60",
                "monitor_interval": "10",
                "migrate_from_timeout": "60",
                "migrate_to_timeout": migrate_to_timeout,
                "migration_downtime": migration_downtime,
                "is_managed": False,
                "force_stop": False,
                "seapath_managed": True,
                "live_migration": live_migration,
                "migration_user": migration_user,
                "priority": priority,
                "pacemaker_remote": remote_node,
                "pacemaker_remote_addr": remote_node_address,
                "pacemaker_remote_port": remote_node_port,
                "pacemaker_remote_timeout": remote_node_timeout,
                "custom_meta": custom_meta,
                "custom_params": custom_params,
                "custom_utilization": custom_utilization,
            }
            p.add_vm(vm_options, nostart)

            if vm_name not in p.list_resources():
                raise Exception(
                    "Could not add VM " + vm_name + " to the cluster"
                )
            observer = _get_observer_host()
            remote_nodes = _get_remote_nodes()
            if observer:
                p.disable_location(observer)
            for remote_node in remote_nodes:
                p.disable_location(remote_node)
            if pinned_host:
                p.pin_location(pinned_host)
            elif preferred_host:
                p.default_location(preferred_host)
            if crm_config_cmd:
                for cmd in crm_config_cmd:
                    p.run_crm_cmd(cmd)
            p.manage()
            if not nostart:
                p.wait_for("Started")

        else:
            logger.warning("VM " + vm_name + " is already on the cluster")

    logger.info("VM " + vm_name + " enabled on the cluster")


def disable_vm(vm_name):
    """
    Stop and disable a VM in Pacemaker without removing it

    :param vm_name: the VM name to be disabled
    """
    with Pacemaker(vm_name) as p:

        if vm_name in p.list_resources():
            if p.show().split(" ")[0] == "FAILED":
                logger.info(
                    "VM "
                    + vm_name
                    + " is in FAILED state, clean and force delete"
                )
                p.delete(force=True, clean=True)
            elif p.show().split(" ")[0] != "Stopped":
                logger.info("VM " + vm_name + " is running, force delete")
                p.delete(force=True, clean=False)
            else:
                logger.info("VM " + vm_name + " is stopped, delete")
                p.delete(force=False, clean=False)

            if vm_name in p.list_resources():
                raise Exception(
                    "Could not remove VM " + vm_name + " from the cluster"
                )

        else:
            logger.warning("VM " + vm_name + " is not on the cluster")

    logger.info("VM " + vm_name + " disabled from the cluster")


def start(vm_name):
    """
    Start or resume a stopped or paused VM
    The VM must enabled before being started

    :param vm_name: the VM to be started
    """

    with Pacemaker(vm_name) as p:

        if vm_name in p.list_resources():
            state = p.show()
            if state != "Started":
                logger.info("Start " + vm_name)
                p.start()
                p.wait_for("Started")
                logger.info("VM " + vm_name + " started")
            else:
                logger.info("VM " + vm_name + " is already started")
        else:
            raise Exception("VM " + vm_name + " is not on the cluster")


def is_enabled(vm_name):
    """
    Ask if the VM is enabled in Pacemaker

    :param vm_name: the vm_name to be checked
    :return: True if the VM is enabled, False otherwise
    """
    return vm_name in Pacemaker.list_resources()


def status(vm_name):
    """
    Get the VM status

    :param vm_name: the VM for which the status must be checked
    :return: the status of the VM, among Starting, Started, Paused,
             Stopped, Stopping, Disabled, Undefined and FAILED
    """
    with RbdManager(CEPH_CONF, POOL_NAME, NAMESPACE) as rbd:
        if not rbd.group_exists(vm_name):
            return "Undefined"

    with Pacemaker(vm_name) as p:
        if vm_name in p.list_resources():
            return p.show()
        else:
            return "Disabled"


def stop(vm_name, force=False):
    """
    Stop a VM

    :param vm_name: the VM to be stopped
    """
    with Pacemaker(vm_name) as p:

        if vm_name in p.list_resources():
            state = p.show()
            if state != "Stopped (disabled)":
                logger.info("Stop " + vm_name)
                if force:
                    logger.info(
                        "The option --force isn't implemented yet for cluster "
                        "mode"
                    )
                p.stop()
                p.wait_for("Stopped (disabled)")
                logger.info("VM " + vm_name + " stopped")
            else:
                logger.info("VM " + vm_name + " is already stopped")
        else:
            raise Exception("VM " + vm_name + " is not on the cluster")


def clone(vm_options_with_nones):
    """
    Create a new VM from another
    """
    vm_options = {
        k: v for k, v in vm_options_with_nones.items() if v is not None
    }
    src_vm_name = vm_options["name"]
    dst_vm_name = vm_options["dst_name"]
    if src_vm_name == dst_vm_name:
        raise ValueError(
            "Source and destination images cannot have the same name "
            + src_vm_name
        )

    _check_name(dst_vm_name)

    if "metadata" in vm_options:
        if not isinstance(vm_options["metadata"], dict):
            raise ValueError("metadata parameter must be a dictionary")

        for name, value in vm_options["metadata"].items():
            _check_name(name)

    if "pacemaker_meta" in vm_options:
        if not isinstance(vm_options["pacemaker_meta"], dict):
            raise ValueError("pacemaker_meta parameter must be a dictionary")

    if "pacemaker_params" in vm_options:
        if not isinstance(vm_options["pacemaker_params"], dict):
            raise ValueError("pacemaker_params parameter must be a dictionary")

    if "pacemaker_utilization" in vm_options:
        if not isinstance(vm_options["pacemaker_utilization"], dict):
            raise ValueError(
                "pacemaker_utilization parameter must be a dictionary"
            )

    src_disk = OS_DISK_PREFIX + src_vm_name
    dst_disk = OS_DISK_PREFIX + dst_vm_name

    if "base_xml" not in vm_options:
        with RbdManager(CEPH_CONF, POOL_NAME, NAMESPACE) as rbd:
            try:
                vm_options["base_xml"] = rbd.get_image_metadata(
                    src_disk, "_base_xml"
                )
            except KeyError as e:
                logger.error(
                    f"Could not get xml libvirt configuration, {src_disk} has no _base_xml metadata"
                )
                raise e
    if (
        "clear_constraint" not in vm_options
        and "preferred_host" not in vm_options
        and "pinned_host" not in vm_options
    ):
        with RbdManager(CEPH_CONF, POOL_NAME, NAMESPACE) as rbd:
            try:
                vm_options["preferred_host"] = rbd.get_image_metadata(
                    src_disk, "_preferred_host"
                )
            except KeyError:
                pass
            try:
                vm_options["pinned_host"] = rbd.get_image_metadata(
                    src_disk, "_pinned_host"
                )
            except KeyError:
                pass
    # Values inherited above come from the source image metadata, so they
    # are validated exactly like explicit ones before being used or stored.
    for host_option in ("pinned_host", "preferred_host"):
        if host_option in vm_options:
            _check_host(vm_options[host_option])

    if "pinned_host" in vm_options and not Pacemaker.is_valid_host(
        vm_options["pinned_host"]
    ):
        raise ValueError(
            f"{vm_options['pinned_host']} is not valid hypervisor"
        )
    elif "preferred_host" in vm_options and not Pacemaker.is_valid_host(
        vm_options["preferred_host"]
    ):
        raise ValueError(
            f"{vm_options['preferred_host']} is not valid hypervisor"
        )
    for pacemaker_arg in (
        "pacemaker_meta",
        "pacemaker_params",
        "pacemaker_utilization",
    ):
        clear_arg = vm_options.get(f"clear_{pacemaker_arg}", False)
        if not clear_arg:
            pacemaker_new_arg = vm_options.get(pacemaker_arg, {})
            logging.debug(f"{pacemaker_arg} new arg: {pacemaker_new_arg}")
            with RbdManager(CEPH_CONF, POOL_NAME, NAMESPACE) as rbd:
                try:
                    vm_options[pacemaker_arg] = json.loads(
                        rbd.get_image_metadata(src_disk, f"_{pacemaker_arg}")
                    )
                    logging.debug(
                        f"Found previous {pacemaker_arg}: {vm_options[pacemaker_arg]}"
                    )
                    if type(vm_options[pacemaker_arg]) is not dict:
                        raise ValueError(
                            f"{pacemaker_arg} metadata must be a dictionary"
                        )
                except KeyError:
                    vm_options[pacemaker_arg] = {}
            vm_options[pacemaker_arg].update(pacemaker_new_arg)
            logging.debug(
                f"Updated {pacemaker_arg} with new arg: {vm_options[pacemaker_arg]}"
            )
    if "seapath_alloc" not in vm_options:
        with RbdManager(CEPH_CONF, POOL_NAME, NAMESPACE) as rbd:
            try:
                vm_options["seapath_alloc"] = rbd.get_image_metadata(
                    src_disk, "_seapath_alloc"
                )
            except KeyError:
                pass
    if "force" not in vm_options:
        vm_options["force"] = False
    _create_vm_group(dst_vm_name, vm_options["force"])

    # Bound before the try below, because the rollback loops over it and
    # the copy it is read from can fail.
    src_additional_count = 0

    with RbdManager(CEPH_CONF, POOL_NAME, NAMESPACE) as rbd:
        try:
            # Overwrite image if necessary
            if rbd.image_exists(dst_disk):
                rbd.remove_image(dst_disk)

            # Note: Only deep-copy works for images that are on a group
            # (destination img will keep the snaps but not the group)
            rbd.copy_image(
                src_disk, dst_disk, overwrite=vm_options["force"], deep=True
            )
            if not rbd.image_exists(dst_disk):
                raise Exception("Could not create image disk " + dst_disk)

            # Copy additional disks from source VM
            try:
                src_additional_count = json.loads(
                    rbd.get_image_metadata(src_disk, "_additional_disks")
                )
            except KeyError:
                pass

            for i in range(src_additional_count):
                src_add_disk = _additional_disk_name(i, src_vm_name)
                dst_add_disk = _additional_disk_name(i, dst_vm_name)
                if rbd.image_exists(dst_add_disk):
                    rbd.remove_image(dst_add_disk)
                logger.info(
                    "Clone additional disk %s -> %s",
                    src_add_disk,
                    dst_add_disk,
                )
                rbd.copy_image(
                    src_add_disk,
                    dst_add_disk,
                    overwrite=vm_options["force"],
                    deep=True,
                )
                if not rbd.image_exists(dst_add_disk):
                    raise RuntimeError(
                        "Could not clone additional disk " + dst_add_disk
                    )

            # Pass known additional count so _configure_vm can set up XML + group
            if src_additional_count:
                vm_options["_known_additional_count"] = src_additional_count

            for disk_metadata in (
                "_preferred_host",
                "_pinned_host",
                "_pacemaker_meta",
                "_pacemaker_params",
                "_pacemaker_utilization",
            ):
                try:
                    rbd.remove_image_metadata(dst_disk, disk_metadata)
                except KeyError:
                    pass

            for pacemaker_arg in (
                "pacemaker_meta",
                "pacemaker_param",
                "pacemaker_utilization",
            ):
                dst_pacemaker_arg = vm_options.get(pacemaker_arg, {})
                if dst_pacemaker_arg:
                    rbd.set_image_metadata(
                        dst_disk,
                        f"_{pacemaker_arg}",
                        json.dumps(dst_pacemaker_arg),
                    )

            try:
                vm_options["disk_bus"] = rbd.get_image_metadata(
                    src_disk, "_disk_bus"
                )
            except KeyError:
                logger.warning(
                    f"{src_disk} has no disk_bus metadata, set it to virtio for VM {dst_vm_name}"
                )
                vm_options["disk_bus"] = "virtio"

            # Configure VM — strip source UUID so the clone gets a new one
            vm_options["name"] = dst_vm_name
            base_root = ElementTree.fromstring(vm_options["base_xml"])
            for old_uuid in base_root.findall("./uuid"):
                base_root.remove(old_uuid)
            vm_options["base_xml"] = ElementTree.tostring(
                base_root, encoding="unicode"
            )
            _configure_vm(vm_options)

        except Exception as err:
            remove(dst_vm_name)
            if not rbd.is_image_in_group(src_disk, src_vm_name):
                rbd.add_image_to_group(src_disk, src_vm_name)
            # Re-add source additional disks to source group if needed
            for i in range(src_additional_count):
                src_add_disk = _additional_disk_name(i, src_vm_name)
                try:
                    if not rbd.is_image_in_group(src_add_disk, src_vm_name):
                        rbd.add_image_to_group(src_add_disk, src_vm_name)
                except Exception:
                    pass
            raise err

    logger.info(
        "VM " + src_vm_name + " successfully cloned into " + dst_vm_name
    )


def _get_all_disk_names(rbd, vm_name):
    """
    Return all Ceph image names belonging to a VM.
    Uses the group if it exists, otherwise falls back to the system disk only.
    """
    if rbd.group_exists(vm_name):
        return rbd.list_group_images(vm_name)
    return [OS_DISK_PREFIX + vm_name]


def create_snapshot(vm_name, snapshot_name):
    """
    Create a snapshot. The snapshot can be a system disk snapshot only or
    a VM snapshot (os disk and data disk).

    :param vm_name: the VM to be snapshot
    :param snapshot_name: the snapshot name
    """

    _check_name(snapshot_name)

    with RbdManager(CEPH_CONF, POOL_NAME, NAMESPACE) as rbd:

        disk_names = _get_all_disk_names(rbd, vm_name)

        # Validate that no snapshot with this name exists on any disk
        for disk_name in disk_names:
            if rbd.image_snapshot_exists(disk_name, snapshot_name):
                raise Exception(
                    "Snapshot "
                    + snapshot_name
                    + " already exists on image "
                    + disk_name
                )

        # Create snapshot on all disks
        for disk_name in disk_names:
            rbd.create_image_snapshot(disk_name, snapshot_name)
            logger.info(
                "Snapshot "
                + snapshot_name
                + " from image "
                + disk_name
                + " successfully created"
            )


def remove_snapshot(vm_name, snapshot_name):
    """
    Remove a snapshot

    :param vm_name: the VM from which the snapshot must be removed
    :param snapshot_name: the name of the snapshot to be removed
    """
    with RbdManager(CEPH_CONF, POOL_NAME, NAMESPACE) as rbd:
        disk_names = _get_all_disk_names(rbd, vm_name)
        for disk_name in disk_names:
            if rbd.image_snapshot_exists(disk_name, snapshot_name):
                rbd.remove_image_snapshot(disk_name, snapshot_name)
                logger.info(
                    "Snapshot "
                    + snapshot_name
                    + " from image "
                    + disk_name
                    + " successfully removed"
                )


def list_snapshots(vm_name):
    """
    Get the snapshot list of a VM.

    :param vm_name: the VM name from which to list the snapshots
    :return: the snapshot list
    """
    with RbdManager(CEPH_CONF, POOL_NAME, NAMESPACE) as rbd:
        disk_name = OS_DISK_PREFIX + vm_name
        return rbd.list_image_snapshots(disk_name)


def purge_image(vm_name, date=None, number=None):
    """
    Remove all snapshots of the given type on the given VM.

    :param vm_name: the VM name to be purged
    :param date: date until snapshots must be removed
    :param number: number of snapshots to delete starting from the oldest
    """

    if date:
        if number:
            raise ValueError("Only date or number arguments must be provided")

        if not isinstance(date, datetime.datetime):
            raise ValueError("Parameter date is not datetime")

        with RbdManager(CEPH_CONF, POOL_NAME, NAMESPACE) as rbd:
            for disk_name in _get_all_disk_names(rbd, vm_name):
                for snap in rbd.list_image_snapshots(disk_name, flat=False):
                    snap_ts = rbd.get_image_snapshot_timestamp(
                        disk_name, snap["id"]
                    )
                    if snap_ts.timestamp() < date.timestamp():
                        rbd.remove_image_snapshot(disk_name, snap["name"])

            logger.info(
                "Snapshots of VM "
                + vm_name
                + " previous to "
                + str(date)
                + " have been removed"
            )

    elif number is not None:
        if not isinstance(number, int) or number < 0:
            raise ValueError("Parameter number must be a non-negative integer")

        with RbdManager(CEPH_CONF, POOL_NAME, NAMESPACE) as rbd:
            all_disks = _get_all_disk_names(rbd, vm_name)
            # To recover from previous errors where not all snapshots were removed
            min_snap_count = min(
                len(rbd.list_image_snapshots(d)) for d in all_disks
            )
            for disk_name in all_disks:
                snap_list = rbd.list_image_snapshots(disk_name)
                to_remove = number + (len(snap_list) - min_snap_count)
                if len(snap_list) <= to_remove:
                    rbd.purge_image(disk_name)
                else:
                    for snap in snap_list[:to_remove]:
                        rbd.remove_image_snapshot(disk_name, snap)

            logger.info(
                "First "
                + str(number)
                + " snapshots of VM "
                + vm_name
                + " have been removed"
            )
    else:

        with RbdManager(CEPH_CONF, POOL_NAME, NAMESPACE) as rbd:
            disk_names = _get_all_disk_names(rbd, vm_name)
            for disk_name in disk_names:
                rbd.purge_image(disk_name)
            logger.info("VM " + vm_name + " successfully purged")


def rollback_snapshot(vm_name, snapshot_name):
    """
    Restore a VM to a previous state based on the given snapshot.

    :param vm_name: the VM name to be restored
    :param snapshot_name: the snapshot name to be used for rollback
    """

    with RbdManager(CEPH_CONF, POOL_NAME, NAMESPACE) as rbd:

        disk_names = _get_all_disk_names(rbd, vm_name)
        for dn in disk_names:
            if not rbd.image_snapshot_exists(dn, snapshot_name):
                raise Exception(
                    "Snapshot "
                    + snapshot_name
                    + " does not exist on disk "
                    + dn
                    + " of VM "
                    + vm_name
                )

        enabled = is_enabled(vm_name)
        if enabled:
            disable_vm(vm_name)

        for dn in disk_names:
            rbd.rollback_image(dn, snapshot_name)
            logger.info(
                "Image "
                + dn
                + " successfully rollbacked to snapshot "
                + snapshot_name
            )

    if enabled:
        enable_vm(vm_name)


def list_metadata(vm_name):
    """
    List all metadata associated to the given VM

    :param vm_name: the VM name from which the metadata will be listed
    :return: the metadata list
    """
    with RbdManager(CEPH_CONF, POOL_NAME, NAMESPACE) as rbd:
        disk_name = OS_DISK_PREFIX + vm_name
        return rbd.list_image_metadata(disk_name)


def get_metadata(vm_name, metadata_name):
    """
    Get a metadata value

    :param vm_name: the VM name where the metadata is stored
    :param metadata_name: the metadata name to get
    :return: the metadata value (a str)
    """
    with RbdManager(CEPH_CONF, POOL_NAME, NAMESPACE) as rbd:
        disk_name = OS_DISK_PREFIX + vm_name
        return rbd.get_image_metadata(disk_name, metadata_name)


def set_metadata(vm_name, metadata_name, metadata_value):
    """
    Set a metadata with the given value. Create it if the metadata does not
    exist yet

    :param vm_name: the VM name where the metadata will be stored
    :param metadata_name: the metadata name to be set
    :param metadata_value: the metadata value to set
    """

    _check_name(metadata_name)
    with RbdManager(CEPH_CONF, POOL_NAME, NAMESPACE) as rbd:
        disk_name = OS_DISK_PREFIX + vm_name
        rbd.set_image_metadata(disk_name, metadata_name, metadata_value)

    logger.info(
        "Image "
        + disk_name
        + " metadata set: ("
        + metadata_name
        + ":"
        + metadata_value
        + ")"
    )


def set_seapath_alloc(vm_name, yaml_str):
    """
    Set the seapath-alloc CPU pinning profile of a VM.

    :param vm_name: the VM name
    :param yaml_str: YAML string of the pinning profile
    """
    with RbdManager(CEPH_CONF, POOL_NAME, NAMESPACE) as rbd:
        disk_name = OS_DISK_PREFIX + vm_name
        rbd.set_image_metadata(disk_name, "_seapath_alloc", yaml_str)


def get_seapath_alloc(vm_name):
    """
    Get the seapath-alloc CPU pinning profile of a VM.

    :param vm_name: the VM name
    :return: the pinning profile as a YAML string, None when the VM has none
    """
    with RbdManager(CEPH_CONF, POOL_NAME, NAMESPACE) as rbd:
        disk_name = OS_DISK_PREFIX + vm_name
        try:
            return rbd.get_image_metadata(disk_name, "_seapath_alloc")
        except KeyError:
            return None


def add_colocation(vm_name, *resources, strong=False):
    """
    Add a colocation constraint to a VM.

    :param vm_name: the VM name to constraint
    :param resources: VMs or other Pacemaker resources to be colocated with the
                      VM. The resource must already be created and if the
                      resource is a VM, then it must be enabled. Disabling a VM
                      will remove its constraints.
    :param strong: If strong is set to True, add a strong colocation. In a
                   strong colocation the VM will be started only if all
                   resources colocated with it are started too and the VM will
                   stop if one of them is stopped.
    """
    _check_name(vm_name)
    with Pacemaker(vm_name) as p:
        p.add_colocation(*resources, strong=strong)


def remove_pacemaker_remote(vm_name):
    """
    Remove the pacemaker remote configuration from the VM.

    :param vm_name: the VM name to remove the pacemaker remote configuration
    """
    with RbdManager(CEPH_CONF, POOL_NAME, NAMESPACE) as rbd:
        disk_name = OS_DISK_PREFIX + vm_name
        try:
            rbd.remove_image_metadata(disk_name, "_remote_node")
            rbd.remove_image_metadata(disk_name, "_remote_node_address")
            rbd.remove_image_metadata(disk_name, "_remote_node_port")
            rbd.remove_image_metadata(disk_name, "_remote_node_timeout")
        except KeyError:
            pass
    with Pacemaker(vm_name) as p:
        p.remove_meta("remote-node")
        p.remove_meta("remote-addr")
        p.remove_meta("remote-port")
        p.remove_meta("remote-connect-timeout")


def add_pacemaker_remote(
    vm_name,
    remote_node,
    remote_node_address,
    remote_node_port=None,
    remote_node_timeout=None,
):
    """
    Add a pacemaker-remote configuration to the VM.

    :param vm_name: the VM name to add the pacemaker remote configuration
    :param remote_node: name to identify the pacemaker-remote resource
    :param remote_node_address: the address of the pacemaker-remote resource
    :param remote_node_port: the port of the pacemaker-remote resource
    :param remote_node_timeout: the timeout of the pacemaker-remote resource
    """

    _check_name(remote_node)
    with RbdManager(CEPH_CONF, POOL_NAME, NAMESPACE) as rbd:
        disk_name = OS_DISK_PREFIX + vm_name
        rbd.set_image_metadata(disk_name, "_remote_node", remote_node)
        rbd.set_image_metadata(
            disk_name, "_remote_node_address", remote_node_address
        )
        if remote_node_port:
            rbd.set_image_metadata(
                disk_name, "_remote_node_port", remote_node_port
            )
        if remote_node_timeout:
            rbd.set_image_metadata(
                disk_name, "_remote_node_timeout", remote_node_timeout
            )
    with Pacemaker(vm_name) as p:
        if remote_node_port:
            p.add_meta("remote-port", remote_node_port)
        if remote_node_timeout:
            p.add_meta("remote-connect-timeout", remote_node_timeout)
        p.add_meta("remote-addr", remote_node_address)
        p.add_meta("remote-node", remote_node)


def console(vm_name, ssh_user="libvirtadmin"):
    """
    Open a virsh console for the given VM

    :param vm_name: the VM name to open the console
    """
    _check_name(vm_name)
    # First we need to get the hypervisor where the VM is running
    host = Pacemaker.find_resource(vm_name)
    if not host:
        print(
            f"VM {vm_name} is not running on any hypervisor", file=sys.stderr
        )
        sys.exit(1)
    libvirt_uri = f"qemu+ssh://{ssh_user}@{host}/system"
    logger.debug(f"Opening console for VM {vm_name} on {libvirt_uri}")
    with LibVirtManager(uri=libvirt_uri) as lvm:
        lvm.console(vm_name)
