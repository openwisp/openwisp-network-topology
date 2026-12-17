import logging

import swapper
from celery import shared_task

from . import settings as app_settings

logger = logging.getLogger(__name__)


@shared_task
def create_device_node_relation(node_pk):
    Node = swapper.load_model("topology", "Node")
    DeviceNode = swapper.load_model("topology_device", "DeviceNode")
    node = Node.objects.select_related(
        "organization", "topology__organization", "devicenode__device"
    ).get(pk=node_pk)
    DeviceNode.auto_create(node)


@shared_task
def trigger_device_updates(link_pk):
    Link = swapper.load_model("topology", "Link")
    DeviceNode = swapper.load_model("topology_device", "DeviceNode")
    link = Link.objects.select_related("topology__organization").get(pk=link_pk)
    DeviceNode.trigger_device_updates(link)


@shared_task
def handle_deactivated_device(device_pk):
    Device = swapper.load_model("config", "Device")
    if not Device.objects.filter(pk=device_pk, _is_deactivated=True).exists():
        return
    DeviceNode = swapper.load_model("topology_device", "DeviceNode")
    DeviceNode.mark_device_links_down(device_pk)
    logger.info("Completed topology cleanup for deactivated device %s", device_pk)


@shared_task
def create_mesh_topology(organization_ids, discard_older_data_time=360):
    if not app_settings.WIFI_MESH_INTEGRATION:
        return
    WifiMesh = swapper.load_model("topology_device", "WifiMesh")
    WifiMesh.create_topology(organization_ids, discard_older_data_time)
