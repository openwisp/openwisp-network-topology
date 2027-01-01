import json
import logging
import re
from collections import OrderedDict
from datetime import datetime, timedelta
from html import escape

import swapper
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models.signals import post_save
from django.dispatch import receiver
from django.urls import reverse
from django.utils.functional import cached_property
from django.utils.module_loading import import_string
from django.utils.timezone import now
from django.utils.translation import gettext_lazy as _
from netdiff import NetJsonParser, diff
from netdiff.exceptions import NetdiffException
from openwisp_notifications.signals import notify
from rest_framework.utils.encoders import JSONEncoder

from openwisp_users.mixins import ShareableOrgMixin
from openwisp_utils.base import KeyField, TimeStampedEditableModel

from ..contextmanagers import log_failure
from ..settings import PARSERS, TIMEOUT
from ..signals import update_topology
from ..tasks import handle_update_topology
from ..utils import print_info

logger = logging.getLogger(__name__)

STRATEGIES = (("fetch", _("FETCH")), ("receive", _("RECEIVE")))


class AbstractTopology(ShareableOrgMixin, TimeStampedEditableModel):
    label = models.CharField(_("label"), max_length=64)
    parser = models.CharField(
        _("format"),
        choices=PARSERS,
        max_length=128,
        help_text=_("Select topology format"),
    )
    strategy = models.CharField(
        _("strategy"), max_length=16, choices=STRATEGIES, default="fetch", db_index=True
    )
    # fetch strategy
    url = models.URLField(
        _("url"),
        blank=True,
        help_text=_("Topology data will be fetched from this URL" " (FETCH strategy)"),
    )
    # receive strategy
    key = KeyField(
        unique=False,
        db_index=False,
        help_text=_("key needed to update topology from nodes "),
        verbose_name=_("key"),
        blank=True,
    )
    # receive strategy
    expiration_time = models.PositiveIntegerField(
        _("expiration time"),
        default=0,
        help_text=_(
            '"Expiration Time" in seconds: setting this to 0 will immediately mark missing links '
            "as down; a value higher than 0 will delay marking missing links as down until the "
            '"modified" field of a link is older than "Expiration Time"'
        ),
    )
    published = models.BooleanField(
        _("published"),
        default=True,
        help_text=_(
            "Unpublished topologies won't be updated or " "shown in the visualizer"
        ),
    )

    # the following fields will be filled automatically
    protocol = models.CharField(_("protocol"), max_length=64, blank=True)
    version = models.CharField(_("version"), max_length=24, blank=True)
    revision = models.CharField(_("revision"), max_length=64, blank=True)
    metric = models.CharField(_("metric"), max_length=24, blank=True)
    error_info = models.TextField(_("error info"), blank=True)

    status = {"added": "up", "removed": "down", "changed": "up"}
    action = {"added": "add", "changed": "change", "removed": "remove"}

    class Meta:
        verbose_name_plural = _("topologies")
        abstract = True

    def __str__(self):
        return "{0} - {1}".format(self.label, self.get_parser_display())

    def get_absolute_url(self):
        return reverse("topology_detail", args=[self.pk])

    def clean(self):
        if self.strategy == "fetch" and not self.url:
            raise ValidationError(
                {"url": [_("an url must be specified when using FETCH strategy")]}
            )
        elif self.strategy == "receive" and not self.key:
            raise ValidationError(
                {"key": [_("a key must be specified when using RECEIVE strategy")]}
            )

    # fields whose loaded values are tracked to detect concurrent changes
    _TRACKED_FIELDS = ("url", "parser", "strategy", "error_info")

    @cached_property
    def parser_class(self):
        return import_string(self.parser)

    @property
    def link_model(self):
        return self.link_set.model

    @property
    def node_model(self):
        return self.node_set.model

    @property
    def snapshot_model(self):
        return self.snapshot_set.model

    def _notify(self, level, message, description=""):
        message = str(message)

        def _send():
            try:
                responses = notify.send(
                    sender=self,
                    target=self,
                    action_object=self,
                    type="generic_message",
                    message=message,
                    description=description,
                    level=level,
                )
            except Exception:
                logger.exception(
                    "Failed to send error notification for topology %s", self.pk
                )
            else:
                if not responses:
                    detail = f" Error: {self.error_info}" if self.error_info else ""
                    logger.error(
                        'No receiver connected for "openwisp_notifications" '
                        "(ensure it is added to INSTALLED_APPS); "
                        "notification for topology %s (%s) was not sent.%s",
                        self.pk,
                        level,
                        detail,
                    )

        transaction.on_commit(_send)

    def _escape_notification_text(self, value):
        escaped = escape(str(value), quote=False)
        escaped = re.sub(r"([\\`*_{}\[\]()#+\-.!])", r"\\\1", escaped)
        return escaped.replace("{", "{{").replace("}", "}}")

    def _format_error_description(self, error_msg):
        return self._escape_notification_text(
            _("Could not fetch or parse the topology data: %(error)s")
            % {"error": error_msg}
        )

    def _format_target_link(self):
        label = self._escape_notification_text(self)
        return f"[{label}]({{notification.target_link}})"

    def _set_error_info(self, value):
        self.error_info = value
        if hasattr(self, "_loaded_state"):
            self._loaded_state["error_info"] = value

    def _record_error_info(self, error, fetched_config=None):
        if self._state.adding or not self.pk:
            return
        error_msg = str(error) or error.__class__.__name__
        config_filter = fetched_config or dict(
            url=self.url, parser=self.parser, strategy=self.strategy
        )
        # A concurrent recovery may clear the stored error between the
        # two attempts below, in which case the second records it again.
        for attempt in range(2):
            qs = type(self).objects.filter(pk=self.pk, **config_filter)
            if qs.filter(error_info="").update(error_info=error_msg, modified=now()):
                self._set_error_info(error_msg)
                self._notify(
                    "error",
                    _("Unable to fetch or parse topology data for %(link)s.")
                    % {"link": self._format_target_link()},
                    self._format_error_description(error_msg),
                )
                return
            if qs.exclude(error_info__in=["", error_msg]).update(
                error_info=error_msg, modified=now()
            ):
                self._set_error_info(error_msg)
                return
            if qs.filter(error_info=error_msg).exists():
                # a concurrent process already recorded this error
                self._set_error_info(error_msg)
                return

    def get_topology_data(self, data=None):
        """
        gets latest topology data
        """
        track_error = self.strategy == "fetch" and data is None
        fetched_config = dict(url=self.url, parser=self.parser, strategy=self.strategy)
        try:
            # if data is ``None`` it will be fetched from ``self.url``
            latest = self.parser_class(data=data, url=self.url, timeout=TIMEOUT)
        except NetdiffException as e:
            if track_error:
                self._record_error_info(e, fetched_config=fetched_config)
            raise
        # update topology attributes if needed
        changed_fields = []
        for attr in ["protocol", "version", "metric"]:
            latest_attr = getattr(latest, attr)
            if getattr(self, attr) != latest_attr:
                setattr(self, attr, latest_attr)
                changed_fields.append(attr)
        if changed_fields:
            if self._state.adding:
                self.save()
            else:
                self.save(update_fields=changed_fields + ["modified"])
        if track_error and not self._state.adding and self.pk:
            recovered = (
                type(self)
                .objects.filter(pk=self.pk, **fetched_config)
                .exclude(error_info="")
                .update(error_info="", modified=now())
            )
            if recovered:
                self._set_error_info("")
                self._notify(
                    "info",
                    _("Topology data for %(link)s is available again.")
                    % {"link": self._format_target_link()},
                    str(_("The previous topology error has been resolved.")),
                )
        return latest

    def _sync_loaded_state(self, fields=None):
        # reading deferred fields would trigger an additional query
        tracked = set(self._TRACKED_FIELDS) - self.get_deferred_fields()
        if fields is not None:
            tracked &= set(fields)
        loaded = getattr(self, "_loaded_state", {})
        loaded.update({field: getattr(self, field) for field in tracked})
        self._loaded_state = loaded

    @classmethod
    def from_db(cls, db, field_names, values, **kwargs):
        instance = super().from_db(db, field_names, values, **kwargs)
        instance._sync_loaded_state()
        return instance

    def refresh_from_db(self, using=None, fields=None, **kwargs):
        super().refresh_from_db(using=using, fields=fields, **kwargs)
        self._sync_loaded_state(fields=fields)

    def save(
        self,
        force_insert=False,
        force_update=False,
        using=None,
        update_fields=None,
    ):
        """Preserves ``error_info`` unless the fetch configuration changed."""
        if self._state.adding or force_insert:
            if self.strategy != "fetch":
                self.error_info = ""
            super().save(
                force_insert=force_insert,
                force_update=force_update,
                using=using,
                update_fields=update_fields,
            )
            self._sync_loaded_state()
            return
        deferred = self.get_deferred_fields()
        written = {"url", "parser", "strategy"}
        if update_fields is not None:
            update_fields = set(update_fields)
            written &= update_fields
        else:
            written -= deferred
        loaded = getattr(self, "_loaded_state", {})
        config_changed = any(
            field not in loaded or loaded[field] != getattr(self, field)
            for field in written
        )
        if config_changed:
            self.error_info = ""
            if update_fields is not None:
                update_fields.add("error_info")
        elif (
            update_fields is None
            and "error_info" not in deferred
            and "error_info" in loaded
            and self.error_info == loaded["error_info"]
        ):
            # an explicit update_fields prevents a stale instance from
            # wiping a concurrently recorded error or recovery
            update_fields = {
                field.name
                for field in self._meta.concrete_fields
                if field != self._meta.pk and field.attname not in deferred
            } - {"error_info"}
        super().save(
            force_insert=force_insert,
            force_update=force_update,
            using=using,
            update_fields=update_fields,
        )
        self._sync_loaded_state(fields=written)
        if update_fields is None or "error_info" in update_fields:
            self._loaded_state["error_info"] = self.error_info

    def diff(self, data=None):
        """shortcut to netdiff.diff"""
        # if we get an instance of ``self.parser_class`` it means
        # ``self.get_topology_data`` has already been executed by ``receive``
        if isinstance(data, self.parser_class):
            latest = data
        else:
            latest = self.get_topology_data(data)
        current = NetJsonParser(self.json(dict=True, omit_down=True, original=True))
        return diff(current, latest)

    def get_nodes_queryset(self):
        return self.node_set.all()

    def get_links_queryset(self):
        return self.link_set.select_related("source", "target")

    def json(self, dict=False, omit_down=False, original=False, **kwargs):
        """returns a dict that represents a NetJSON NetworkGraph object"""
        nodes = []
        links = []
        links_queryset = self.get_links_queryset()
        # needed to detect links coming back online
        if omit_down:
            links_queryset = links_queryset.filter(status="up")
        # populate graph
        for link in links_queryset:
            links.append(link.json(dict=True, original=original))
        for node in self.get_nodes_queryset():
            nodes.append(node.json(dict=True, original=original))
        netjson = OrderedDict(
            (
                ("type", "NetworkGraph"),
                ("protocol", self.protocol),
                ("version", self.version),
                ("metric", self.metric),
                ("label", self.label),
                ("id", str(self.id)),
                ("parser", self.parser),
                ("created", self.created),
                ("modified", self.modified),
                ("nodes", nodes),
                ("links", links),
            )
        )
        if dict:
            return netjson
        return json.dumps(netjson, cls=JSONEncoder, **kwargs)

    def _create_node(self, **kwargs):
        options = dict(organization=self.organization, topology=self)
        options.update(kwargs)
        node = self.node_model(**options)
        return node

    def _create_link(self, **kwargs):
        options = dict(organization=self.organization, topology=self)
        options.update(kwargs)
        link = self.link_model(**options)
        return link

    def _update_added_items(self, items):
        Link, Node = self.link_model, self.node_model

        for node_dict in items.get("nodes", []):
            # if node exists, update its properties
            node = Node.get_from_address(node_dict["id"], topology=self)
            if node:
                self._update_node_properties(node, node_dict, section="added")
                continue
            # if node doesn't exist create new
            addresses = [node_dict["id"]]
            addresses += node_dict.get("local_addresses", [])
            label = node_dict.get("label", "")
            properties = node_dict.get("properties", {})
            node = self._create_node(
                label=label, addresses=addresses, properties=properties
            )
            node.full_clean()
            node.save()

        for link_dict in items.get("links", []):
            link = Link.get_from_nodes(
                link_dict["source"], link_dict["target"], topology=self
            )
            # if link exists, update its properties
            if link:
                self._update_link_properties(link, link_dict, section="added")
                continue
            # if link does not exist create new
            source = Node.get_from_address(link_dict["source"], self)
            target = Node.get_from_address(link_dict["target"], self)
            link = self._create_link(
                source=source,
                target=target,
                cost=link_dict["cost"],
                cost_text=link_dict["cost_text"],
                properties=link_dict["properties"],
                topology=self,
            )
            link.full_clean()
            link.save()

    def _update_node_properties(self, node, node_dict, section):
        changed = False
        if node.label != node_dict.get("label"):
            changed = True
            node.label = node_dict.get("label")
        local_addresses = node_dict.get("local_addresses")
        if node.addresses != local_addresses:
            changed = True
            node.addresses = [node_dict["id"]]
            if local_addresses:
                node.addresses += local_addresses
        if node.properties != node_dict.get("properties"):
            changed = True
            node.properties = node_dict.get("properties")
        # perform writes only if needed
        if changed:
            with log_failure(self.action[section], node):
                node.full_clean()
                node.save()

    def _update_link_properties(self, link, link_dict, section):
        changed = False
        # if status of link is changed
        if self.link_status_changed(link, self.status[section]):
            link.status = self.status[section]
            changed = True
        if link.cost != link_dict.get("cost"):
            link.cost = link_dict.get("cost")
            changed = True
        if link.cost_text != link_dict.get("cost_text"):
            link.cost_text = link_dict.get("cost_text")
            changed = True
        if link.properties != link_dict.get("properties"):
            link.properties = link_dict.get("properties")
            changed = True
        # perform writes only if needed
        if changed:
            with log_failure(self.action[section], link):
                link.full_clean()
                link.save()

    def _update_changed_items(self, items, section="changed"):
        Link, Node = self.link_model, self.node_model
        for node_dict in items.get("nodes", []):
            node = Node.get_from_address(node_dict["id"], topology=self)
            if node:
                self._update_node_properties(node, node_dict, section=section)

        for link_dict in items.get("links", []):
            link = Link.get_from_nodes(
                link_dict["source"], link_dict["target"], topology=self
            )
            if link:
                self._update_link_properties(link, link_dict, section=section)

    def update_topology(self, diff):
        if diff["added"]:
            self._update_added_items(diff["added"])
        if diff["changed"]:
            self._update_changed_items(diff["changed"])
        if diff["removed"]:
            Link = self.link_model
            for link_dict in diff["removed"].get("links", []):
                link = Link.get_from_nodes(
                    link_dict["source"], link_dict["target"], topology=self
                )
                if link:
                    self._update_link_properties(link, link_dict, section="removed")

    def update(self, data=None):
        """
        Updates topology
        Removed nodes are not deleted or modified
        Links are not deleted straightaway but set as "down"
        """
        diff = self.diff(data)
        handle_update_topology.delay(self.pk, diff)

    def save_snapshot(self, **kwargs):
        """
        Saves the snapshot of topology
        """
        Snapshot = self.snapshot_model
        date = datetime.now().date()
        options = dict(topology=self, date=date)
        options.update(kwargs)
        try:
            s = Snapshot.objects.get(**options)
        except Snapshot.DoesNotExist:
            s = Snapshot(**options)
        s.data = self.json()
        s.save()

    def link_status_changed(self, link, status):
        """
        determines if link status has changed,
        takes in consideration also ``strategy`` and ``expiration_time``
        """
        status_changed = link.status != status
        # if status has not changed return ``False`` immediately
        if not status_changed:
            return False
        # if using fetch strategy or
        # using receive strategy and link is coming back up or
        # receive strategy and ``expiration_time == 0``
        elif self.strategy == "fetch" or status == "up" or self.expiration_time == 0:
            return True
        # if using receive strategy and expiration_time of link has expired
        elif link.modified < (now() - timedelta(seconds=self.expiration_time)):
            return True
        # if using receive strategy and expiration_time of link has not expired
        return False

    def receive(self, data):
        """
        Receive topology data (RECEIVE strategy)
        expiration_time at 0 means:
          "if a link is missing, mark it as down immediately"
        expiration_time > 0 means:
          "if a link is missing, wait expiration_time seconds before marking it as down"
        """
        if self.expiration_time > 0:
            data = self.get_topology_data(data)
            Link = self.link_model
            netjson = data.json(dict=True)
            # update last modified date of all received links
            for link_dict in netjson["links"]:
                link = Link.get_from_nodes(
                    link_dict["source"], link_dict["target"], topology=self
                )
                if link:
                    link.save()
        self.update(data)

    @classmethod
    def update_all(cls, label=None):
        """
        - updates topologies
        - logs failures
        - calls delete_expired_links()
        """
        queryset = cls.objects.filter(published=True, strategy="fetch")
        if label:
            queryset = queryset.filter(label__icontains=label)
        for topology in queryset:
            print_info("Updating topology {0}".format(topology))
            with log_failure("update", topology):
                try:
                    topology.update()
                except NetdiffException as e:
                    print_info(f"Failed to update {topology}: {e}")
        cls().link_model.delete_expired_links()
        cls().node_model.delete_expired_nodes()

    @classmethod
    def save_snapshot_all(cls, label=None):
        """
        - save snapshots of topoogies
        - logs failures
        """
        queryset = cls.objects.filter(published=True)
        if label:
            queryset = queryset.filter(label__icontains=label)
        for topology in queryset:
            print_info("Saving topology {0}".format(topology))
            with log_failure("save_snapshot", topology):
                topology.save_snapshot()


@receiver(post_save, sender=swapper.get_model_name("topology", "Topology"))
def send_topology_signal(sender, instance, **kwargs):
    update_topology.send(sender=sender, topology=instance)
