import json
import logging
import sys
from datetime import timedelta
from unittest.mock import patch

import requests
import responses
import swapper
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models.signals import post_save
from django.test import TestCase
from django.urls import reverse
from freezegun import freeze_time
from netdiff import OlsrParser
from netdiff.exceptions import NetdiffException
from openwisp_notifications.swapper import load_model as load_notification_model

from openwisp_users.tests.utils import TestOrganizationMixin
from openwisp_utils.tests import capture_any_output

from .utils import CreateGraphObjectsMixin, CreateOrgMixin, LoadMixin

Link = swapper.load_model("topology", "Link")
Node = swapper.load_model("topology", "Node")
Notification = load_notification_model("Notification")
Topology = swapper.load_model("topology", "Topology")


class TestTopology(CreateOrgMixin, CreateGraphObjectsMixin, LoadMixin, TestCase):
    topology_model = Topology
    node_model = Node
    link_model = Link
    maxDiff = None

    def setUp(self):
        org = self._create_org()
        t = self._create_topology(organization=org)
        self._create_node(
            label="node1", addresses=["192.168.0.1"], topology=t, organization=org
        )
        self._create_node(
            label="node2", addresses=["192.168.0.2"], topology=t, organization=org
        )

    def _get_nodes(self):
        return self.node_model.objects.all()

    def _set_receive(self, expiration_time=0, parser="netdiff.NetJsonParser"):
        t = self.topology_model.objects.first()
        t.parser = parser
        t.strategy = "receive"
        t.key = "test"
        t.expiration_time = expiration_time
        t.save()
        return t

    def test_str(self):
        t = self.topology_model.objects.first()
        self.assertIsInstance(str(t), str)

    def test_parser(self):
        t = self.topology_model.objects.first()
        self.assertIs(t.parser_class, OlsrParser)

    def test_json_empty(self):
        t = self.topology_model.objects.first()
        self.node_model.objects.all().delete()
        graph = t.json(dict=True)
        self.assertDictEqual(
            graph,
            {
                "type": "NetworkGraph",
                "protocol": "OLSR",
                "version": "0.8",
                "metric": "ETX",
                "label": t.label,
                "id": str(t.id),
                "parser": t.parser,
                "created": t.created,
                "modified": t.modified,
                "nodes": [],
                "links": [],
            },
        )

    def test_json(self):
        node1, node2 = self._get_nodes()
        t = self.topology_model.objects.first()
        node3 = t._create_node(addresses=["192.168.0.3"], label="node3")
        node3.save()
        link = t._create_link(source=node1, target=node2, cost=1)
        link.save()
        l2 = t._create_link(source=node1, target=node3, cost=1)
        l2.save()
        graph = t.json(dict=True)
        self.assertDictEqual(
            dict(graph),
            {
                "type": "NetworkGraph",
                "protocol": "OLSR",
                "version": "0.8",
                "metric": "ETX",
                "label": t.label,
                "id": str(t.id),
                "parser": t.parser,
                "created": t.created,
                "modified": t.modified,
                "nodes": [
                    dict(node1.json(dict=True)),
                    dict(node2.json(dict=True)),
                    dict(node3.json(dict=True)),
                ],
                "links": [dict(link.json(dict=True)), dict(l2.json(dict=True))],
            },
        )
        self.assertIsInstance(t.json(), str)

    @responses.activate
    def test_empty_diff(self):
        t = self.topology_model.objects.first()
        t.parser = "netdiff.NetJsonParser"
        t.save()
        responses.add(
            responses.GET,
            "http://127.0.0.1:9090",
            body=t.json(original=True),
            content_type="application/json",
        )
        self.assertDictEqual(
            t.diff(), {"added": None, "removed": None, "changed": None}
        )

    @responses.activate
    def test_update_all_attributes(self):
        t = self.topology_model.objects.first()
        t.parser = "netdiff.NetJsonParser"
        t.save()
        responses.add(
            responses.GET,
            "http://127.0.0.1:9090",
            body=self._load("static/netjson-1-link.json"),
            content_type="application/json",
        )
        t.protocol = None
        t.version = None
        t.metric = None
        t.update()
        t.refresh_from_db()
        self.assertEqual(t.protocol, "OLSR")
        self.assertEqual(t.version, "0.8")
        self.assertEqual(t.metric, "ETX")

    @responses.activate
    def test_update_added(self):
        t = self.topology_model.objects.first()
        t.parser = "netdiff.NetJsonParser"
        t.save()
        responses.add(
            responses.GET,
            "http://127.0.0.1:9090",
            body=self._load("static/netjson-1-link.json"),
            content_type="application/json",
        )
        self.node_model.objects.all().delete()
        t.update()
        self.assertEqual(self.node_model.objects.count(), 2)
        self.assertEqual(self.link_model.objects.count(), 1)
        node1 = self.node_model.get_from_address("192.168.0.1", t)
        node2 = self.node_model.get_from_address("192.168.0.2", t)
        self.assertEqual(node1.local_addresses, ["10.0.0.1"])
        self.assertEqual(node1.properties, {"gateway": True})
        link = self.link_model.objects.first()
        self.assertIn(link.source, [node1, node2])
        self.assertIn(link.target, [node1, node2])
        self.assertEqual(link.cost, 1.0)
        self.assertEqual(link.properties, {"pretty": True})
        # ensure repeating the action is idempotent
        t.update()
        self.assertEqual(self.node_model.objects.count(), 2)
        self.assertEqual(self.link_model.objects.count(), 1)

    @responses.activate
    def test_update_changed(self):
        t = self.topology_model.objects.first()
        t.parser = "netdiff.NetJsonParser"
        t.save()
        responses.add(
            responses.GET,
            "http://127.0.0.1:9090",
            body=self._load("static/netjson-1-link.json"),
            content_type="application/json",
        )
        self.node_model.objects.all().delete()
        t.update()
        node = self.node_model.get_from_address("192.168.0.2", topology=t)
        self.assertEqual(node.label, "")
        self.assertEqual(node.addresses, ["192.168.0.2"])
        link = self.link_model.objects.first()
        self.assertEqual(link.properties, {"pretty": True})
        self.assertEqual(link.cost, 1.0)
        self.assertEqual(link.cost_text, "10 Mbps")
        # now change
        t.url = t.url.replace("9090", "9091")
        t.save()
        responses.add(
            responses.GET,
            "http://127.0.0.1:9091",
            body=self._load("static/netjson-2-links.json"),
            content_type="application/json",
        )
        t.update()
        self.assertEqual(self.node_model.objects.count(), 3)
        # test changed properties for existing node
        node = self.node_model.get_from_address("192.168.0.2", topology=t)
        self.assertEqual(node.label, "node2")
        self.assertEqual(node.addresses, ["192.168.0.2", "10.0.0.2"])
        # test added node with properties
        node = self.node_model.get_from_address("192.168.0.3", topology=t)
        self.assertEqual(node.label, "node3")
        self.assertEqual(node.addresses, ["192.168.0.3", "10.0.0.3"])
        self.assertEqual(self.link_model.objects.count(), 2)
        link.refresh_from_db()
        self.assertEqual(link.properties, {"pretty": True})
        self.assertEqual(link.cost, 1.5)
        self.assertEqual(link.cost_text, "15 Mbps")
        link = self.link_model.get_from_nodes(
            source="192.168.0.1", target="192.168.0.3", topology=t
        )
        self.assertEqual(link.properties, {"pretty": False})
        self.assertEqual(link.cost, 2.0)
        self.assertEqual(link.cost_text, "20 Mbps")

    @responses.activate
    def test_update_removed(self):
        t = self.topology_model.objects.first()
        t.parser = "netdiff.NetJsonParser"
        t.save()
        responses.add(
            responses.GET,
            "http://127.0.0.1:9090",
            body=self._load("static/netjson-2-links.json"),
            content_type="application/json",
        )
        self.node_model.objects.all().delete()
        t.update()
        self.assertEqual(self.node_model.objects.count(), 3)
        self.assertEqual(self.link_model.objects.count(), 2)
        # now change
        t.url = t.url.replace("9090", "9091")
        t.save()
        responses.add(
            responses.GET,
            "http://127.0.0.1:9091",
            body=self._load("static/netjson-1-link.json"),
            content_type="application/json",
        )
        t.update()
        self.assertEqual(self.node_model.objects.count(), 3)
        self.assertEqual(self.link_model.objects.count(), 2)
        self.assertEqual(self.link_model.objects.filter(status="down").count(), 1)
        link = self.link_model.objects.filter(status="down").first()
        self.assertIn("192.168.0.3", [link.source.netjson_id, link.target.netjson_id])
        self.assertEqual(link.cost, 2.0)

    @responses.activate
    def test_update_status_existing_link(self):
        t = self.topology_model.objects.first()
        t.parser = "netdiff.NetJsonParser"
        t.save()
        n1 = self.node_model.objects.all()[0]
        n2 = self.node_model.objects.all()[1]
        link = t._create_link(
            source=n1, target=n2, cost=1, status="down", properties={"pretty": True}
        )
        link.full_clean()
        link.save()
        responses.add(
            responses.GET,
            "http://127.0.0.1:9090",
            body=self._load("static/netjson-1-link.json"),
            content_type="application/json",
        )
        t.update()
        self.assertEqual(self.node_model.objects.count(), 2)
        self.assertEqual(self.link_model.objects.count(), 1)
        link.refresh_from_db()
        self.assertEqual(link.status, "up")

    def test_topology_url_empty(self):
        t = self.topology_model(
            label="test", parser="netdiff.NetJsonParser", strategy="fetch"
        )
        with self.assertRaises(ValidationError):
            t.full_clean()

    def test_topology_key_empty(self):
        t = self.topology_model(
            label="test", parser="netdiff.NetJsonParser", strategy="receive", key=""
        )
        with self.assertRaises(ValidationError):
            t.full_clean()

    def _test_receive_added(self, expiration_time=0):
        self.node_model.objects.all().delete()
        t = self._set_receive(expiration_time)
        data = self._load("static/netjson-1-link.json")
        t.receive(data)
        self.assertEqual(self.node_model.objects.count(), 2)
        self.assertEqual(self.link_model.objects.count(), 1)
        node1 = self.node_model.get_from_address("192.168.0.1", t)
        node2 = self.node_model.get_from_address("192.168.0.2", t)
        self.assertEqual(node1.local_addresses, ["10.0.0.1"])
        self.assertEqual(node1.properties, {"gateway": True})
        link = self.link_model.objects.first()
        self.assertIn(link.source, [node1, node2])
        self.assertIn(link.target, [node1, node2])
        self.assertEqual(link.cost, 1.0)
        self.assertEqual(link.properties, {"pretty": True})
        # ensure repeating the action is idempotent
        t.receive(data)
        self.assertEqual(self.node_model.objects.count(), 2)
        self.assertEqual(self.link_model.objects.count(), 1)

    def test_receive_added(self):
        self._test_receive_added()

    def _test_receive_changed(self, expiration_time=0):
        t = self._set_receive(expiration_time)
        self.node_model.objects.all().delete()
        data = self._load("static/netjson-1-link.json")
        t.receive(data)
        link = self.link_model.objects.first()
        # now change
        data = self._load("static/netjson-2-links.json")
        t.receive(data)
        link.refresh_from_db()
        self.assertEqual(self.node_model.objects.count(), 3)
        self.assertEqual(self.link_model.objects.count(), 2)
        self.assertEqual(link.cost, 1.5)

    def test_receive_changed(self):
        self._test_receive_changed()

    def test_receive_removed(self):
        t = self._set_receive()
        self.node_model.objects.all().delete()
        data = self._load("static/netjson-2-links.json")
        t.receive(data)
        self.assertEqual(self.node_model.objects.count(), 3)
        self.assertEqual(self.link_model.objects.count(), 2)
        # now change
        data = self._load("static/netjson-1-link.json")
        t.receive(data)
        self.assertEqual(self.node_model.objects.count(), 3)
        self.assertEqual(self.link_model.objects.count(), 2)
        self.assertEqual(self.link_model.objects.filter(status="down").count(), 1)
        link = self.link_model.objects.filter(status="down").first()
        self.assertIn("192.168.0.3", [link.source.netjson_id, link.target.netjson_id])
        self.assertEqual(link.cost, 2.0)

    def test_receive_removed_bug(self):
        t = self._set_receive(parser="netdiff.OpenvpnParser")
        self.node_model.objects.all().delete()
        data = self._load("static/openvpn.txt")
        t.receive(data)
        self.assertEqual(self.node_model.objects.count(), 4)
        self.assertEqual(self.link_model.objects.count(), 3)
        self.assertEqual(self.link_model.objects.filter(status="up").count(), 3)
        self.assertEqual(self.link_model.objects.filter(status="down").count(), 0)
        data = self._load("static/openvpn-0-links.txt")
        t.receive(data)
        self.assertEqual(self.node_model.objects.count(), 4)
        self.assertEqual(self.link_model.objects.count(), 3)
        self.assertEqual(self.link_model.objects.filter(status="down").count(), 3)
        self.assertEqual(self.link_model.objects.filter(status="up").count(), 0)
        t.refresh_from_db()
        netjson = t.json(dict=True)
        for link in self.link_model.objects.all():
            for attr in ["status", "status_changed", "created", "modified"]:
                with self.subTest(f"{attr} should not be saved in properties ({link})"):
                    self.assertNotIn(attr, link.properties)
        for link in netjson["links"]:
            with self.subTest(f"status should be down ({link})"):
                self.assertEqual(link["properties"]["status"], "down")
            for attr in ["status_changed", "created", "modified"]:
                with self.subTest(f"{attr} should be present in properties ({link})"):
                    self.assertIn(attr, link["properties"])
        for node in netjson["nodes"]:
            for attr in ["created", "modified"]:
                with self.subTest(f"{attr} should be present in properties ({node})"):
                    self.assertIn(attr, node["properties"])

    def test_receive_status_existing_link(self):
        t = self._set_receive()
        n1 = self.node_model.objects.all()[0]
        n2 = self.node_model.objects.all()[1]
        link = t._create_link(
            source=n1, target=n2, cost=1, status="down", properties={"pretty": True}
        )
        link.full_clean()
        link.save()
        data = self._load("static/netjson-1-link.json")
        t.receive(data)
        self.assertEqual(self.node_model.objects.count(), 2)
        self.assertEqual(self.link_model.objects.count(), 1)
        link.refresh_from_db()
        self.assertEqual(link.status, "up")

    def test_multiple_receive_added(self):
        self._test_receive_added(expiration_time=50)

    def test_multiple_receive_changed(self):
        self._test_receive_changed(expiration_time=50)

    def test_multiple_receive_removed(self):
        with freeze_time() as frozen_time:
            t = self._set_receive(expiration_time=1)
            data = self._load("static/netjson-2-links.json")
            for sleep_time in [0, 1.2, 1]:
                frozen_time.tick(timedelta(seconds=sleep_time))
                t.receive(data)
                self.assertEqual(self.node_model.objects.count(), 3)
                self.assertEqual(self.link_model.objects.count(), 2)
                self.assertEqual(
                    self.link_model.objects.filter(status="down").count(), 0
                )
            # receive change
            data = self._load("static/netjson-1-link.json")
            t.receive(data)
            self.assertEqual(self.node_model.objects.count(), 3)
            self.assertEqual(self.link_model.objects.count(), 2)
            # expiration_time has not expired
            self.assertEqual(self.link_model.objects.filter(status="down").count(), 0)
            # expiration_time has now expired for 1 link
            frozen_time.tick(timedelta(seconds=1.2))
            t.receive(data)
            self.assertEqual(self.link_model.objects.filter(status="down").count(), 1)
            link = self.link_model.objects.filter(status="down").first()
            self.assertIn(
                "192.168.0.3", [link.source.netjson_id, link.target.netjson_id]
            )
            self.assertEqual(link.cost, 2.0)

    def test_multiple_receive_split_network(self):
        def _assert_split_topology(self, topology):
            self.assertEqual(self.node_model.objects.count(), 4)
            self.assertEqual(self.link_model.objects.filter(status="up").count(), 2)
            self.assertEqual(self.link_model.objects.filter(status="down").count(), 0)
            link = self.link_model.get_from_nodes(
                "192.168.0.1", "192.168.0.2", topology
            )
            self.assertIsNotNone(link)
            self.assertEqual(link.status, "up")
            self.assertEqual(link.cost, 1.0)
            link = self.link_model.get_from_nodes(
                "192.168.0.10", "192.168.0.20", topology
            )
            self.assertIsNotNone(link)
            self.assertEqual(link.status, "up")
            self.assertEqual(link.cost, 1.1)

        with freeze_time() as frozen_time:
            self.node_model.objects.all().delete()
            t = self._set_receive(expiration_time=1)
            network1 = self._load("static/netjson-1-link.json")
            network2 = self._load("static/split-network.json")
            t.receive(network1)
            t.receive(network2)
            _assert_split_topology(self, t)
            for sleep_time in [0.1, 0.25, 0.3]:
                frozen_time.tick(timedelta(seconds=sleep_time))
                t.receive(network1)
                _assert_split_topology(self, t)
                frozen_time.tick(timedelta(seconds=sleep_time))
                t.receive(network2)
                _assert_split_topology(self, t)

    def test_very_long_addresses(self):
        """
        see https://github.com/netjson/django-netjsongraph/issues/6
        """
        t = self._set_receive()
        data = self._load("static/very-long-addresses.json")
        t.receive(data)
        n = self.node_model.get_from_address("2001:4e12:452a:1:172::10", t)
        self.assertEqual(len("".join(n.addresses)), 568)

    def test_save_snapshot(self):
        t = self._set_receive()
        t.save_snapshot()
        s = t.snapshot_set.model.objects.first()
        self.assertEqual(s.data, t.json())
        self.assertEqual(s.topology, t)
        t.save_snapshot()
        s = t.snapshot_set.model.objects.first()
        self.assertFalse(s.created == s.modified)

    def test_label_addition(self):
        t = self._set_receive(parser="netdiff.OpenvpnParser")
        t.save()
        t.node_set.all().delete()
        data = self._load("static/openvpn.txt")
        t.receive(data)
        self.assertEqual(t.node_set.count(), 4)
        labels = []
        for node in t.node_set.all():
            labels.append(node.label)
        self.assertIn("Syskrack", labels)
        self.assertIn("Kali-Matera", labels)
        self.assertIn("pomezia", labels)

    def test_issue_58(self):
        self.node_model.objects.all().delete()
        self.link_model.objects.all().delete()
        t = self._set_receive()
        data = self._load("static/issue-58.json")
        t.receive(data)
        self.assertEqual(t.node_set.all().count(), 13)
        self.assertEqual(t.link_set.all().count(), 11)

    @capture_any_output()
    def test_update_added_items_regression_74_first(self):
        t = self._set_receive(parser="netdiff.OpenvpnParser")
        t.save()
        node = t.node_set.first()
        items = {"nodes": [{"id": node.netjson_id}]}
        t._update_added_items(items)

    def test_update_added_items_regression_74_second(self):
        t = self._set_receive(parser="netdiff.OpenvpnParser")
        t.save()
        items = {"nodes": [{"id": "bogus"}]}
        t._update_changed_items(items)

    def test_receive_regression(self):
        t = self._set_receive(parser="netdiff.OpenvpnParser", expiration_time=120)
        t.save()
        data = self._load("static/openvpn.txt")
        pre_existing_nodes = Node.objects.count()
        node1 = Node.objects.first()
        node2 = Node.objects.last()
        with freeze_time() as frozen_time:
            t.receive(data)
            self.assertEqual(t.node_set.count(), 4 + pre_existing_nodes)
            self.assertEqual(t.link_set.count(), 3)
            # create new link not included in the topology data
            link = self._create_link(
                source=node1, target=node2, status="up", topology=t, cost=1
            )
            self.assertEqual(link.status, "up")
            modified = link.modified
            # after 61 seconds we receive new (empty) data
            # we expect the link status to remain unchanged
            # (since expiration_time has not passed yet)
            # but we do not expect the link to be modified
            frozen_time.tick(timedelta(seconds=61))
            t.receive(data)
            link.refresh_from_db()
            self.assertEqual(link.status, "up")
            self.assertEqual(link.modified, modified)
            # hen the topology data is received again later
            # the expiration time is passed and we expect
            # the link to be flagged as down and modified
            frozen_time.tick(timedelta(seconds=61))
            t.receive(data)
            link.refresh_from_db()
            self.assertEqual(link.status, "down")
            self.assertNotEqual(link.modified, modified)


class TestParsingError(
    TestOrganizationMixin, CreateGraphObjectsMixin, LoadMixin, TestCase
):
    topology_model = Topology
    valid_netjson = json.dumps(
        {
            "type": "NetworkGraph",
            "protocol": "OLSR",
            "version": "0.8",
            "metric": "ETX",
            "nodes": [],
            "links": [],
        }
    )

    def setUp(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.org = self._create_org()
            self.other_org = self._create_org(name="other org", slug="other-org")
            self.admin = self._create_admin()
            self.org_admin = self._create_administrator(organizations=[self.org])
            self.other_admin = self._create_administrator(
                organizations=[self.other_org],
                username="other-admin",
                email="other-admin@test.com",
            )
            self.topology = self._create_topology(
                organization=self.org, parser="netdiff.NetJsonParser"
            )

    def _mock_http(self, url, state):
        def callback(request):
            response = state["response"]
            if isinstance(response, Exception):
                raise response
            return response

        responses.add_callback(responses.GET, url, callback=callback)

    def _notifications(self, level=None):
        queryset = Notification.objects.filter(
            target_object_id=self.topology.pk, type="generic_message"
        )
        if level:
            queryset = queryset.filter(level=level)
        return queryset

    def _assert_notifications(self, level, message, description):
        notifications = list(self._notifications(level=level))
        self.assertTrue(notifications)
        self.assertEqual(
            {notification.recipient_id for notification in notifications},
            {self.admin.pk, self.org_admin.pk},
        )
        change_url = reverse(
            "admin:{0}_topology_change".format(self.topology._meta.app_label),
            args=[self.topology.pk],
        )
        for notification in notifications:
            self.assertEqual(notification.actor_object_id, str(self.topology.pk))
            self.assertEqual(
                notification.action_object_object_id, str(self.topology.pk)
            )
            self.assertIn(message, notification.message)
            self.assertIn(change_url, notification.message)
            self.assertIn(description, notification.rendered_description)

    @capture_any_output()
    @responses.activate
    def test_fetch_failure_dedup_and_recovery(self, stdout, stderr):
        state = {"response": (404, {"Content-Type": "application/json"}, "not found")}
        self._mock_http(self.topology.url, state)
        t = self.topology_model.objects.get(pk=self.topology.pk)

        with self.subTest("first failure records error and notifies"):
            with self.captureOnCommitCallbacks(execute=True):
                with self.assertRaisesMessage(
                    NetdiffException, "Expecting HTTP 200 ok, got 404"
                ):
                    t.update()
            t.refresh_from_db()
            self.assertEqual(t.parsing_error, "Expecting HTTP 200 ok, got 404")
            self.assertEqual(self._notifications().count(), 2)
            self._assert_notifications(
                "error",
                "Unable to fetch or parse topology data for",
                "Could not fetch or parse the topology data: "
                "Expecting HTTP 200 ok, got 404",
            )

        with self.subTest("repeated failure does not notify again"):
            t = self.topology_model.objects.get(pk=self.topology.pk)
            with self.captureOnCommitCallbacks(execute=True):
                with self.assertRaises(NetdiffException):
                    t.update()
            self.assertEqual(self._notifications().count(), 2)

        with self.subTest("changed error updates field without new notification"):
            state["response"] = (
                500,
                {"Content-Type": "application/json"},
                "server error",
            )
            t = self.topology_model.objects.get(pk=self.topology.pk)
            with self.captureOnCommitCallbacks(execute=True):
                with self.assertRaisesMessage(
                    NetdiffException, "Expecting HTTP 200 ok, got 500"
                ):
                    t.update()
            t.refresh_from_db()
            self.assertEqual(t.parsing_error, "Expecting HTTP 200 ok, got 500")
            self.assertEqual(self._notifications().count(), 2)

        with self.subTest("success clears error and sends recovery notification"):
            state["response"] = (
                200,
                {"Content-Type": "application/json"},
                self.valid_netjson,
            )
            t = self.topology_model.objects.get(pk=self.topology.pk)
            with self.captureOnCommitCallbacks(execute=True):
                t.update()
            t.refresh_from_db()
            self.assertEqual(t.parsing_error, "")
            self.assertEqual(self._notifications().count(), 4)
            self._assert_notifications(
                "info",
                "Topology data for",
                "The previous topology parsing error has been resolved.",
            )

        with self.subTest("subsequent success does not notify again"):
            t = self.topology_model.objects.get(pk=self.topology.pk)
            with self.captureOnCommitCallbacks(execute=True):
                t.update()
            self.assertEqual(self._notifications().count(), 4)

        with self.subTest("new failure after recovery notifies again"):
            state["response"] = (
                404,
                {"Content-Type": "application/json"},
                "not found",
            )
            t = self.topology_model.objects.get(pk=self.topology.pk)
            with self.captureOnCommitCallbacks(execute=True):
                with self.assertRaises(NetdiffException):
                    t.update()
            t.refresh_from_db()
            self.assertEqual(t.parsing_error, "Expecting HTTP 200 ok, got 404")
            self.assertEqual(self._notifications().count(), 6)
            self.assertEqual(self._notifications(level="error").count(), 4)
            self._assert_notifications(
                "error",
                "Unable to fetch or parse topology data for",
                "Expecting HTTP 200 ok, got 404",
            )
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(stderr.getvalue(), "")

    @capture_any_output()
    @responses.activate
    def test_parser_error_recorded(self, stdout, stderr):
        self._mock_http(
            self.topology.url,
            {
                "response": (
                    200,
                    {"Content-Type": "application/json"},
                    '{"type": "NetworkGraph"}',
                )
            },
        )
        t = self.topology_model.objects.get(pk=self.topology.pk)
        with self.captureOnCommitCallbacks(execute=True):
            with self.assertRaisesMessage(
                NetdiffException, 'Parse error, "protocol" key not found'
            ):
                t.update()
        t.refresh_from_db()
        self.assertEqual(t.parsing_error, 'Parse error, "protocol" key not found')
        self.assertEqual(self._notifications().count(), 2)
        self._assert_notifications(
            "error",
            "Unable to fetch or parse topology data for",
            'Parse error, "protocol" key not found',
        )
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(stderr.getvalue(), "")

    @capture_any_output()
    @responses.activate
    def test_parsing_error_with_braces(self, stdout, stderr):
        self._mock_http(
            self.topology.url,
            {"response": requests.exceptions.ConnectionError("fetch failed {url}")},
        )
        t = self.topology_model.objects.get(pk=self.topology.pk)
        with self.captureOnCommitCallbacks(execute=True):
            with self.assertRaises(NetdiffException):
                t.update()
        t.refresh_from_db()
        self.assertEqual(t.parsing_error, "fetch failed {url}")
        self.assertEqual(self._notifications().count(), 2)
        self._assert_notifications(
            "error",
            "Unable to fetch or parse topology data for",
            "fetch failed {url}",
        )
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(stderr.getvalue(), "")

    @capture_any_output()
    @responses.activate
    def test_parsing_error_description_neutralizes_html_and_markdown(
        self, stdout, stderr
    ):
        error = (
            "can't parse <img src=x onerror=alert(1)> "
            "[x](javascript:alert(1)) `code` a|b~c\nsecond line"
        )
        self._mock_http(
            self.topology.url,
            {"response": requests.exceptions.ConnectionError(error)},
        )
        t = self.topology_model.objects.get(pk=self.topology.pk)
        with self.captureOnCommitCallbacks(execute=True):
            with self.assertRaises(NetdiffException):
                t.update()
        t.refresh_from_db()
        self.assertEqual(t.parsing_error, error)
        notification = self._notifications(level="error").first()
        self.assertIsNotNone(notification)
        rendered = notification.rendered_description
        self.assertNotIn("<img", rendered)
        self.assertNotIn('<a href="javascript:', rendered)
        self.assertIn("can't parse", rendered)
        self.assertIn("onerror=alert(1)", rendered)
        self.assertIn("[x](javascript:alert(1))", rendered)
        self.assertIn("`code`", rendered)
        self.assertIn("a|b~c", rendered)
        self.assertNotIn("&#x27;", rendered)
        self.assertNotIn(r"\|", rendered)
        self.assertNotIn(r"\~", rendered)
        self.assertIn("second line", rendered)
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(stderr.getvalue(), "")

    @capture_any_output()
    @responses.activate
    def test_label_html_escaped_in_notifications(self, stdout, stderr):
        label = "<img src=x onerror=alert(1)>"
        self.topology_model.objects.filter(pk=self.topology.pk).update(label=label)
        state = {"response": (404, {"Content-Type": "application/json"}, "not found")}
        self._mock_http(self.topology.url, state)
        t = self.topology_model.objects.get(pk=self.topology.pk)
        with self.captureOnCommitCallbacks(execute=True):
            with self.assertRaises(NetdiffException):
                t.update()
        error = self._notifications(level="error").first()
        self.assertIsNotNone(error)
        self.assertNotIn("<img", error.message)
        self.assertIn("{notification.target_link}", error.data["message"])
        change_url = reverse(
            "admin:{0}_topology_change".format(self.topology._meta.app_label),
            args=[self.topology.pk],
        )
        self.assertIn(change_url, error.message)
        state["response"] = (
            200,
            {"Content-Type": "application/json"},
            self.valid_netjson,
        )
        t = self.topology_model.objects.get(pk=self.topology.pk)
        with self.captureOnCommitCallbacks(execute=True):
            t.update()
        info = self._notifications(level="info").first()
        self.assertIsNotNone(info)
        self.assertNotIn("<img", info.message)
        self.assertIn("{notification.target_link}", info.data["message"])
        self.assertIn(change_url, info.message)
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(stderr.getvalue(), "")

    @capture_any_output()
    @responses.activate
    def test_brace_labels_in_notifications(self, stdout, stderr):
        state = {"response": (404, {"Content-Type": "application/json"}, "not found")}
        self._mock_http(self.topology.url, state)
        change_url = reverse(
            "admin:{0}_topology_change".format(self.topology._meta.app_label),
            args=[self.topology.pk],
        )
        for label in ("site {", "site {oops}"):
            with self.subTest(label=label):
                Notification.objects.all().delete()
                self.topology_model.objects.filter(pk=self.topology.pk).update(
                    label=label, parsing_error=""
                )
                state["response"] = (
                    404,
                    {"Content-Type": "application/json"},
                    "not found",
                )
                t = self.topology_model.objects.get(pk=self.topology.pk)
                with self.captureOnCommitCallbacks(execute=True):
                    with self.assertRaises(NetdiffException):
                        t.update()
                error_notifications = list(self._notifications(level="error"))
                self.assertEqual(len(error_notifications), 2)
                for notification in error_notifications:
                    self.assertIn(label, notification.message)
                    self.assertIn(change_url, notification.message)
                self.assertEqual(
                    Notification.objects.filter(
                        pk__in=[n.pk for n in error_notifications]
                    ).count(),
                    2,
                )
                state["response"] = (
                    200,
                    {"Content-Type": "application/json"},
                    self.valid_netjson,
                )
                t = self.topology_model.objects.get(pk=self.topology.pk)
                with self.captureOnCommitCallbacks(execute=True):
                    t.update()
                info_notifications = list(self._notifications(level="info"))
                self.assertEqual(len(info_notifications), 2)
                for notification in info_notifications:
                    self.assertIn(label, notification.message)
                    self.assertIn(change_url, notification.message)
                self.assertEqual(
                    Notification.objects.filter(
                        pk__in=[n.pk for n in info_notifications]
                    ).count(),
                    2,
                )
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(stderr.getvalue(), "")

    @capture_any_output()
    @responses.activate
    def test_notification_delivery_failure_is_contained(self, stdout, stderr):
        state = {"response": (404, {"Content-Type": "application/json"}, "not found")}
        self._mock_http(self.topology.url, state)
        t = self.topology_model.objects.get(pk=self.topology.pk)
        self.addCleanup(logging.disable, logging.root.manager.disable)
        logging.disable(logging.NOTSET)
        with self.assertLogs(
            "openwisp_network_topology.base.topology", level="ERROR"
        ) as logs:
            with patch(
                "openwisp_network_topology.base.topology.notify.send",
                side_effect=ConnectionError("SMTP unavailable"),
            ):
                with self.captureOnCommitCallbacks(execute=True):
                    with self.assertRaisesMessage(
                        NetdiffException, "Expecting HTTP 200 ok, got 404"
                    ):
                        t.update()
                t.refresh_from_db()
                self.assertEqual(t.parsing_error, "Expecting HTTP 200 ok, got 404")
                self.assertEqual(len(logs.output), 1)
                self.assertIn(
                    "Failed to send parsing error notification", logs.output[0]
                )
                self.assertEqual(self._notifications().count(), 0)
                state["response"] = (
                    200,
                    {"Content-Type": "application/json"},
                    self.valid_netjson,
                )
                t = self.topology_model.objects.get(pk=self.topology.pk)
                with self.captureOnCommitCallbacks(execute=True):
                    t.update()
                t.refresh_from_db()
                self.assertEqual(t.parsing_error, "")
                self.assertEqual(len(logs.output), 2)
                self.assertIn(
                    "Failed to send parsing error notification", logs.output[1]
                )
                self.assertEqual(self._notifications().count(), 0)
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(stderr.getvalue(), "")

    @capture_any_output()
    @responses.activate
    def test_missing_notification_receiver_is_logged(self, stdout, stderr):
        responses.add(responses.GET, self.topology.url, status=404)
        self.addCleanup(logging.disable, logging.root.manager.disable)
        logging.disable(logging.NOTSET)
        # An empty result represents a signal with no installed receiver.
        with patch(
            "openwisp_network_topology.base.topology.notify.send", return_value=[]
        ):
            with self.assertLogs("openwisp_network_topology.base.topology", "ERROR"):
                with self.captureOnCommitCallbacks(execute=True):
                    with self.assertRaises(NetdiffException):
                        self.topology.update()
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(stderr.getvalue(), "")

    @capture_any_output()
    @responses.activate
    def test_receive_and_explicit_data_do_not_track_errors(self, stdout, stderr):
        invalid = '{"type": "NetworkGraph"}'

        with self.subTest("fetch strategy with explicit data"):
            with self.captureOnCommitCallbacks(execute=True):
                with self.assertRaises(NetdiffException):
                    self.topology.get_topology_data(data=invalid)
            self.topology.refresh_from_db()
            self.assertEqual(self.topology.parsing_error, "")
            self.assertEqual(self._notifications().count(), 0)

        with self.subTest("receive strategy"):
            t = self.topology_model.objects.get(pk=self.topology.pk)
            t.strategy = "receive"
            t.key = "test"
            t.save()
            with self.captureOnCommitCallbacks(execute=True):
                with self.assertRaises(NetdiffException):
                    t.receive(invalid)
            t.refresh_from_db()
            self.assertEqual(t.parsing_error, "")
            self.assertEqual(self._notifications().count(), 0)

        with self.subTest("unsaved topology"):
            self._mock_http(
                self.topology.url,
                {
                    "response": (
                        404,
                        {"Content-Type": "application/json"},
                        "not found",
                    )
                },
            )
            t = self.topology_model(
                label="unsaved",
                parser="netdiff.NetJsonParser",
                strategy="fetch",
                url=self.topology.url,
            )
            with self.captureOnCommitCallbacks(execute=True):
                with self.assertRaises(NetdiffException):
                    t.get_topology_data()
            self.assertEqual(self._notifications().count(), 0)
            self.assertEqual(Notification.objects.count(), 0)
            self.assertEqual(
                self.topology_model.objects.filter(label="unsaved").count(), 0
            )
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(stderr.getvalue(), "")

    def test_deferred_field_saves(self):
        error = "Expecting HTTP 200 ok, got 404"
        original_url = self.topology.url

        def save(instance):
            # Avoid post_save broadcast serializing and loading deferred fields.
            with patch.object(self.topology_model, "json", return_value="{}"):
                instance.save()

        with self.subTest("deferred protocol stays deferred and preserves state"):
            self.topology_model.objects.filter(pk=self.topology.pk).update(
                parsing_error=error
            )
            t = self.topology_model.objects.defer("protocol").get(pk=self.topology.pk)
            self.assertIn("protocol", t.get_deferred_fields())
            self.topology_model.objects.filter(pk=self.topology.pk).update(
                protocol="BABEL"
            )
            t.label = "deferred protocol label"
            save(t)
            self.assertIn("protocol", t.get_deferred_fields())
            fresh = self.topology_model.objects.get(pk=self.topology.pk)
            self.assertEqual(fresh.label, "deferred protocol label")
            self.assertEqual(fresh.protocol, "BABEL")
            self.assertEqual(fresh.parsing_error, error)

        with self.subTest("deferred url is not loaded and preserves error"):
            self.topology_model.objects.filter(pk=self.topology.pk).update(
                url=original_url, parsing_error=error
            )
            t = self.topology_model.objects.defer("url").get(pk=self.topology.pk)
            self.assertIn("url", t.get_deferred_fields())
            t.label = "deferred url label"
            save(t)
            self.assertIn("url", t.get_deferred_fields())
            fresh = self.topology_model.objects.get(pk=self.topology.pk)
            self.assertEqual(fresh.label, "deferred url label")
            self.assertEqual(fresh.url, original_url)
            self.assertEqual(fresh.parsing_error, error)

        with self.subTest("assigned deferred url updates and clears error"):
            self.topology_model.objects.filter(pk=self.topology.pk).update(
                url=original_url, parsing_error=error
            )
            t = self.topology_model.objects.defer("url").get(pk=self.topology.pk)
            new_url = "http://127.0.0.1:9091"
            t.url = new_url
            save(t)
            fresh = self.topology_model.objects.get(pk=self.topology.pk)
            self.assertEqual(fresh.url, new_url)
            self.assertEqual(fresh.parsing_error, "")

    def test_save_clears_stale_parsing_error_on_configuration_change(self):
        error = "Expecting HTTP 200 ok, got 404"

        def set_error():
            self.topology_model.objects.filter(pk=self.topology.pk).update(
                parsing_error=error
            )
            return self.topology_model.objects.get(pk=self.topology.pk)

        with self.subTest("unrelated update_fields preserves error"):
            t = set_error()
            t.label = "renamed"
            t.save(update_fields=["label"])
            t.refresh_from_db()
            self.assertEqual(t.parsing_error, error)

        with self.subTest("full save with unchanged settings preserves error"):
            t = set_error()
            t.label = "renamed again"
            t.save()
            t.refresh_from_db()
            self.assertEqual(t.parsing_error, error)

        with self.subTest("unchanged parser save ignores in-memory url change"):
            t = set_error()
            t.url = "http://127.0.0.1:9091"
            t.save(update_fields=["parser"])
            t.refresh_from_db()
            self.assertEqual(t.parsing_error, error)

        with self.subTest("label-only save ignores in-memory strategy change"):
            t = set_error()
            t.label = "renamed with receive"
            t.strategy = "receive"
            t.save(update_fields=["label"])
            t.refresh_from_db()
            self.assertEqual(t.parsing_error, error)

        with self.subTest("positional update_fields preserves error"):
            t = set_error()
            t.label = "positional label"
            t.save(False, False, None, ["label"])
            t.refresh_from_db()
            self.assertEqual(t.label, "positional label")
            self.assertEqual(t.parsing_error, error)

        with self.subTest("url update_fields preserves error when unchanged"):
            t = set_error()
            t.save(update_fields=["url"])
            t.refresh_from_db()
            self.assertEqual(t.parsing_error, error)

        with self.subTest("url update_fields clears error"):
            t = set_error()
            t.url = "http://127.0.0.1:9091"
            t.save(update_fields=["url"])
            t.refresh_from_db()
            self.assertEqual(t.parsing_error, "")

        with self.subTest("iterator update_fields saves url and clears error"):
            t = set_error()
            t.url = "http://127.0.0.1:9093"
            t.save(update_fields=iter(["url"]))
            t.refresh_from_db()
            self.assertEqual(t.url, "http://127.0.0.1:9093")
            self.assertEqual(t.parsing_error, "")

        with self.subTest("url change clears error on full save"):
            t = set_error()
            t.url = "http://127.0.0.1:9092"
            t.save()
            t.refresh_from_db()
            self.assertEqual(t.parsing_error, "")

        with self.subTest("parser update_fields clears error"):
            t = set_error()
            t.parser = "netdiff.OlsrParser"
            t.save(update_fields=["parser"])
            t.refresh_from_db()
            self.assertEqual(t.parsing_error, "")

        with self.subTest("strategy change clears error"):
            t = set_error()
            t.strategy = "receive"
            t.key = "test"
            t.save(update_fields=["strategy", "key"])
            t.refresh_from_db()
            self.assertEqual(t.parsing_error, "")
        self.assertEqual(self._notifications().count(), 0)

    @capture_any_output()
    @responses.activate
    def test_new_failure_after_url_change_notifies_again(self, stdout, stderr):
        new_url = "http://127.0.0.1:9091"
        failure = (404, {"Content-Type": "application/json"}, "not found")
        self._mock_http(self.topology.url, {"response": failure})
        self._mock_http(new_url, {"response": failure})
        error = "Expecting HTTP 200 ok, got 404"
        t = self.topology_model.objects.get(pk=self.topology.pk)
        with self.captureOnCommitCallbacks(execute=True):
            with self.assertRaises(NetdiffException):
                t.update()
        self.assertEqual(self._notifications().count(), 2)
        t.refresh_from_db()
        t.url = new_url
        t.save(update_fields=["url"])
        t.refresh_from_db()
        self.assertEqual(t.parsing_error, "")
        self.assertEqual(self._notifications().count(), 2)
        with self.captureOnCommitCallbacks(execute=True):
            with self.assertRaises(NetdiffException):
                t.update()
        t.refresh_from_db()
        self.assertEqual(t.parsing_error, error)
        self.assertEqual(self._notifications().count(), 4)
        self._assert_notifications(
            "error", "Unable to fetch or parse topology data for", error
        )
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(stderr.getvalue(), "")

    @capture_any_output()
    @responses.activate
    def test_overlapping_parsing_error_transitions(self, stdout, stderr):
        error = "Expecting HTTP 200 ok, got 404"
        failure = (404, {"Content-Type": "application/json"}, "not found")
        changed_netjson = json.dumps(
            {
                "type": "NetworkGraph",
                "protocol": "OLSR",
                "version": "0.9",
                "metric": "ETX",
                "nodes": [],
                "links": [],
            }
        )
        state = {"response": failure}
        self._mock_http(self.topology.url, state)

        def reset():
            Notification.objects.all().delete()
            self.topology_model.objects.filter(pk=self.topology.pk).update(
                parsing_error="",
                protocol="OLSR",
                version="0.8",
                metric="ETX",
                url=self.topology.url,
            )

        with self.subTest("two stale healthy instances notify only once"):
            reset()
            first = self.topology_model.objects.get(pk=self.topology.pk)
            second = self.topology_model.objects.get(pk=self.topology.pk)
            state["response"] = failure
            with self.captureOnCommitCallbacks(execute=True):
                with self.assertRaisesMessage(NetdiffException, error):
                    first.update()
                with self.assertRaisesMessage(NetdiffException, error):
                    second.update()
            self.assertEqual(first.parsing_error, error)
            self.assertEqual(second.parsing_error, error)
            self.assertEqual(self._notifications(level="error").count(), 2)

        with self.subTest("stale healthy instance recovers unchanged metadata"):
            reset()
            stale = self.topology_model.objects.get(pk=self.topology.pk)
            failing = self.topology_model.objects.get(pk=self.topology.pk)
            state["response"] = failure
            with self.captureOnCommitCallbacks(execute=True):
                with self.assertRaisesMessage(NetdiffException, error):
                    failing.update()
            self.assertEqual(self._notifications(level="error").count(), 2)
            self.assertEqual(stale.parsing_error, "")
            state["response"] = (
                200,
                {"Content-Type": "application/json"},
                self.valid_netjson,
            )
            with self.captureOnCommitCallbacks(execute=True):
                stale.update()
            self.assertEqual(stale.parsing_error, "")
            t = self.topology_model.objects.get(pk=self.topology.pk)
            self.assertEqual(t.parsing_error, "")
            self.assertEqual(self._notifications(level="error").count(), 2)
            self.assertEqual(self._notifications(level="info").count(), 2)

        with self.subTest("stale healthy instance recovers changed metadata"):
            reset()
            stale = self.topology_model.objects.get(pk=self.topology.pk)
            failing = self.topology_model.objects.get(pk=self.topology.pk)
            state["response"] = failure
            with self.captureOnCommitCallbacks(execute=True):
                with self.assertRaisesMessage(NetdiffException, error):
                    failing.update()
            self.assertEqual(self._notifications(level="error").count(), 2)
            self.assertEqual(stale.parsing_error, "")
            state["response"] = (
                200,
                {"Content-Type": "application/json"},
                changed_netjson,
            )
            with self.captureOnCommitCallbacks(execute=True):
                stale.update()
            self.assertEqual(stale.parsing_error, "")
            t = self.topology_model.objects.get(pk=self.topology.pk)
            self.assertEqual(t.parsing_error, "")
            self.assertEqual(t.version, "0.9")
            self.assertEqual(self._notifications(level="error").count(), 2)
            self.assertEqual(self._notifications(level="info").count(), 2)

        with self.subTest("stale failure after url change is ignored"):
            reset()
            stale = self.topology_model.objects.get(pk=self.topology.pk)
            self.topology_model.objects.filter(pk=self.topology.pk).update(
                url="http://127.0.0.1:9091"
            )
            state["response"] = failure
            with self.captureOnCommitCallbacks(execute=True):
                with self.assertRaisesMessage(NetdiffException, error):
                    stale.update()
            t = self.topology_model.objects.get(pk=self.topology.pk)
            self.assertEqual(t.parsing_error, "")
            self.assertEqual(self._notifications().count(), 0)

        with self.subTest("stale success after url change preserves error"):
            reset()
            stale = self.topology_model.objects.get(pk=self.topology.pk)
            self.topology_model.objects.filter(pk=self.topology.pk).update(
                url="http://127.0.0.1:9091", parsing_error=error
            )
            state["response"] = (
                200,
                {"Content-Type": "application/json"},
                self.valid_netjson,
            )
            with self.captureOnCommitCallbacks(execute=True):
                stale.update()
            t = self.topology_model.objects.get(pk=self.topology.pk)
            self.assertEqual(t.parsing_error, error)
            self.assertEqual(self._notifications().count(), 0)
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(stderr.getvalue(), "")

    def test_full_save_preserves_parsing_error_and_tracks_config(self):
        error = "Expecting HTTP 200 ok, got 404"
        received = []

        def record_update_fields(sender, instance, update_fields=None, **kwargs):
            received.append(update_fields)

        post_save.connect(record_update_fields, sender=self.topology_model)
        self.addCleanup(
            post_save.disconnect,
            sender=self.topology_model,
            receiver=record_update_fields,
        )

        with self.subTest("plain save runs one query and preserves error"):
            self.topology_model.objects.filter(pk=self.topology.pk).update(
                parsing_error=error
            )
            t = self.topology_model.objects.get(pk=self.topology.pk)
            t.label = "renamed"
            with patch.object(self.topology_model, "json", return_value="{}"):
                with self.assertNumQueries(1):
                    t.save()
            self.assertEqual(received, [None])
            t.refresh_from_db()
            self.assertEqual(t.parsing_error, error)

        with self.subTest("explicit parsing_error is persisted"):
            t = self.topology_model.objects.get(pk=self.topology.pk)
            t.parsing_error = "custom error"
            with patch.object(self.topology_model, "json", return_value="{}"):
                with self.assertNumQueries(1):
                    t.save()
            t.refresh_from_db()
            self.assertEqual(t.parsing_error, "custom error")

        with self.subTest("refresh_from_db updates tracked fetch config"):
            self.topology_model.objects.filter(pk=self.topology.pk).update(
                url=self.topology.url, parsing_error=error
            )
            t = self.topology_model.objects.get(pk=self.topology.pk)
            new_url = "http://127.0.0.1:9091"
            self.topology_model.objects.filter(pk=self.topology.pk).update(url=new_url)
            t.refresh_from_db()
            t.label = "refreshed label"
            with patch.object(self.topology_model, "json", return_value="{}"):
                t.save()
            t.refresh_from_db()
            self.assertEqual(t.url, new_url)
            self.assertEqual(t.parsing_error, error)

        if hasattr(self.topology_model.objects, "fetch_mode"):
            from django.core.exceptions import FieldFetchBlocked
            from django.db.models import FETCH_RAISE

            with self.subTest("from_db forwards fetch_mode"):
                t = (
                    self.topology_model.objects.defer("parser")
                    .fetch_mode(FETCH_RAISE)
                    .get(pk=self.topology.pk)
                )
                with self.assertRaises(FieldFetchBlocked):
                    _ = t.parser

    @capture_any_output()
    @responses.activate
    def test_update_all_prints_netdiff_failure(self, stdout, stderr):
        self.topology.parser = "netdiff.NetJsonParser"
        self.topology.save()
        responses.add(responses.GET, self.topology.url, status=404)
        with patch.object(sys, "argv", ["update_topology"]):
            with self.captureOnCommitCallbacks(execute=True):
                self.topology_model.update_all()
        self.assertIn(f"Failed to update {self.topology}:", stdout.getvalue())
        self.assertEqual(stderr.getvalue(), "")
        self.topology.refresh_from_db()
        self.assertEqual(self.topology.parsing_error, "Expecting HTTP 200 ok, got 404")

    @capture_any_output()
    @responses.activate
    def test_notification_commit_and_rollback(self, stdout, stderr):
        error = "Expecting HTTP 200 ok, got 404"
        failure = (404, {"Content-Type": "application/json"}, "not found")
        success = (200, {"Content-Type": "application/json"}, self.valid_netjson)
        state = {"response": failure}
        self._mock_http(self.topology.url, state)

        def reset(parsing_error=""):
            Notification.objects.all().delete()
            self.topology_model.objects.filter(pk=self.topology.pk).update(
                parsing_error=parsing_error
            )
            return self.topology_model.objects.get(pk=self.topology.pk)

        with self.subTest("commit records error and sends notification"):
            t = reset()
            with self.captureOnCommitCallbacks(execute=True):
                with transaction.atomic():
                    with self.assertRaisesMessage(NetdiffException, error):
                        t.update()
                    t.refresh_from_db()
                    self.assertEqual(t.parsing_error, error)
                    self.assertEqual(self._notifications().count(), 0)
            t.refresh_from_db()
            self.assertEqual(t.parsing_error, error)
            self.assertEqual(self._notifications().count(), 2)

        with self.subTest("rollback discards error and notification"):
            t = reset()
            state["response"] = failure
            with patch.object(Notification, "send_email") as mocked_send_email:
                with self.captureOnCommitCallbacks(execute=True):
                    with self.assertRaises(RuntimeError):
                        with transaction.atomic():
                            with self.assertRaisesMessage(NetdiffException, error):
                                t.update()
                            t.refresh_from_db()
                            self.assertEqual(t.parsing_error, error)
                            self.assertEqual(self._notifications().count(), 0)
                            raise RuntimeError("rollback")
                mocked_send_email.assert_not_called()
            t.refresh_from_db()
            self.assertEqual(t.parsing_error, "")
            self.assertEqual(self._notifications().count(), 0)

        with self.subTest("recovery rollback discards notification"):
            t = reset(parsing_error=error)
            state["response"] = success
            with patch.object(Notification, "send_email") as mocked_send_email:
                with self.captureOnCommitCallbacks(execute=True):
                    with self.assertRaises(RuntimeError):
                        with transaction.atomic():
                            t.update()
                            t.refresh_from_db()
                            self.assertEqual(t.parsing_error, "")
                            self.assertEqual(self._notifications().count(), 0)
                            raise RuntimeError("rollback")
                mocked_send_email.assert_not_called()
            t.refresh_from_db()
            self.assertEqual(t.parsing_error, error)
            self.assertEqual(self._notifications().count(), 0)
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(stderr.getvalue(), "")
