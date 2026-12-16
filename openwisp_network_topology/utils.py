import sys

import swapper
from django.core.exceptions import ValidationError
from django.dispatch import Signal
from django.http import Http404
from django.shortcuts import get_object_or_404 as get_obj_or_404
from django.urls import path, re_path
from django.utils.translation import gettext_lazy as _

link_status_changed = Signal()
link_status_changed.__doc__ = """
Providing arguments: ['link']
"""

DISABLED_ORGANIZATION_ERROR = _(
    "This object belongs to a disabled organization and cannot be modified."
)
DEACTIVATED_DEVICE_ERROR = _(
    "This object belongs to a deactivated device and cannot be modified."
)


def is_write_blocked(obj):
    """
    Prevent updates to disabled organizations' objects and deactivated devices.

    Shared objects have no organization, so their own organization does not
    block writes. Callers must also check any related objects they modify.
    """
    if obj is None:
        return False
    if hasattr(obj, "is_deactivated") and obj.is_deactivated():
        return True
    organization = getattr(obj, "organization", None)
    return organization is not None and not organization.is_active


def validate_organization_enabled(*objects):
    for obj in objects:
        if is_write_blocked(obj):
            if hasattr(obj, "is_deactivated") and obj.is_deactivated():
                raise ValidationError(DEACTIVATED_DEVICE_ERROR)
            raise ValidationError(DISABLED_ORGANIZATION_ERROR)


def print_info(message):  # pragma no cover
    """
    print info message if calling from management command ``update_all``
    """
    if "update_topology" in sys.argv:
        print("{0}\n".format(message))


def get_object_or_404(model, pk, **kwargs):
    """
    retrieves topology with specified arguments or raises 404
    """
    kwargs.update({"pk": pk, "published": True})
    try:
        return get_obj_or_404(model, **kwargs)
    except ValidationError:
        raise Http404()


def get_api_urls(views_module):
    """
    used by third party apps to reduce boilerplate
    """
    urls = [
        path(
            "network-topology/topology/",
            views_module.network_collection,
            name="network_collection",
        ),
        path(
            "network-topology/topology/<uuid:pk>/",
            views_module.network_graph,
            name="network_graph",
        ),
        path(
            "network-topology/topology/<uuid:pk>/history/",
            views_module.network_graph_history,
            name="network_graph_history",
        ),
        path(
            "network-topology/topology/<uuid:pk>/receive/",
            views_module.receive_topology,
            name="receive_topology",
        ),
        path("network-topology/node/", views_module.node_list, name="node_list"),
        path(
            "network-topology/node/<uuid:pk>/",
            views_module.node_detail,
            name="node_detail",
        ),
        path("network-topology/link/", views_module.link_list, name="link_list"),
        path(
            "network-topology/link/<uuid:pk>/",
            views_module.link_detail,
            name="link_detail",
        ),
    ]
    return urls


def get_visualizer_urls(views_module):
    """
    used by third party apps to reduce boilerplate
    """
    urls = [
        path("", views_module.topology_list, name="topology_list"),
        re_path(
            r"^topology/(?P<pk>[^/]+)/$",
            views_module.topology_detail,
            name="topology_detail",
        ),
    ]
    return urls


def validate_organization_write(instance, *relations):
    """Check incoming and stored ownership so reassignment cannot bypass policy.

    Reload stored ownership on both validation and save: an organization may
    have been disabled between those calls.
    """
    objects = [instance] + [getattr(instance, name) for name in relations]
    validate_organization_enabled(*objects)
    # Ingestion can hold related instances for an entire diff. Query their
    # organizations again so a cached active flag cannot permit later writes.
    organization_ids = {
        obj.organization_id for obj in objects if obj.organization_id is not None
    }
    Organization = swapper.load_model("openwisp_users", "Organization")
    if Organization.objects.filter(pk__in=organization_ids, is_active=False).exists():
        raise ValidationError(DISABLED_ORGANIZATION_ERROR)
    # Endpoints can retain device state loaded before cleanup. Batch the
    # incoming relations through their owning module's queryset hook.
    related_ids = {}
    for obj in objects[1:]:
        if hasattr(obj, "get_queryset") and not obj._state.adding:
            related_ids.setdefault(type(obj), set()).add(obj.pk)
    for Model, identifiers in related_ids.items():
        queryset = (
            Model.get_queryset(Model.objects.filter(pk__in=identifiers))
            .defer(None)
            .select_related("organization")
        )
        validate_organization_enabled(*queryset)
    if instance._state.adding:
        return
    related_fields = ["organization"] + [f"{name}__organization" for name in relations]
    queryset = type(instance).objects.filter(pk=instance.pk)
    if hasattr(instance, "get_queryset"):
        # The optional integration extends this hook with device relations.
        # Validation needs their state, not the admin's display-only fields.
        queryset = instance.get_queryset(queryset).defer(None)
    previous = queryset.select_related(*related_fields).first()
    if previous:
        objects = [previous] + [getattr(previous, name) for name in relations]
        validate_organization_enabled(*objects)
