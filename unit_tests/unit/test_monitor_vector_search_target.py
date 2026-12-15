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
# Copyright (c) 2026 ScyllaDB

"""The monitor scrapes vector-store nodes and starts the Vector Search dashboard only when they exist."""

import re
import shlex
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import yaml

from sdcm.cluster import BaseMonitorSet


def vs_node(ip: str, region: str) -> SimpleNamespace:
    """A stand-in vector-store node."""
    return SimpleNamespace(ip_address=ip, region=region)


def monitor_set(
    n_vector_store_nodes: int | None, vs_nodes: list | None = None, vector_store_port: int = 6080
) -> SimpleNamespace:
    """A stand-in monitor set whose db_cluster has the given vector-store nodes (None: no vector-store cluster)."""
    vector_store_cluster = SimpleNamespace(nodes=vs_nodes) if vs_nodes is not None else None
    monitors = SimpleNamespace(
        params={
            "n_vector_store_nodes": n_vector_store_nodes,
            "vector_store_port": vector_store_port,
            "use_mgmt": False,
            "manager_prometheus_port": 5090,
            "cluster_backend": "aws",
            "test_duration": 60,
        },
        targets={"db_cluster": SimpleNamespace(vector_store_cluster=vector_store_cluster)},
        DB_NODES_IP_ADDRESS="ip_address",
        monitor_install_path="/monitor",
        monitoring_conf_dir="/conf",
        monitoring_data_dir="/data",
        monitoring_version="2025.1",
        prometheus_retention="365d",
        manager_on_monitor_node=False,
        log=MagicMock(),
    )
    monitors.vector_search_enabled = BaseMonitorSet.vector_search_enabled.fget(monitors)
    monitors.vector_search_targets = lambda cloud_prometheus: BaseMonitorSet.vector_search_targets(
        monitors, cloud_prometheus
    )
    return monitors


def test_vector_search_targets_grouped_per_dc_with_scylla_labels():
    """One entry per DC, labelled with the cluster and dc genconfig gives the Scylla targets."""
    monitors = monitor_set(
        3, [vs_node("10.0.0.1", "eu-west-1"), vs_node("10.0.0.2", "eu-west-1"), vs_node("10.0.1.1", "us-east-1")]
    )

    assert BaseMonitorSet.vector_search_targets(monitors, cloud_prometheus=False) == [
        {"labels": {"cluster": "my-cluster", "dc": "eu-west-1"}, "targets": ["10.0.0.1", "10.0.0.2"]},
        {"labels": {"cluster": "my-cluster", "dc": "us-east-1"}, "targets": ["10.0.1.1"]},
    ]


def test_vector_search_targets_wrap_ipv6_addresses():
    """An IPv6 address is bracketed, so the port scylla-monitoring appends stays separate."""
    monitors = monitor_set(1, [vs_node("fd00::1", "eu-west-1")])

    assert BaseMonitorSet.vector_search_targets(monitors, cloud_prometheus=False)[0]["targets"] == ["[fd00::1]"]


def scrape_address_and_instance(target: str) -> tuple[str, str]:
    """The `__address__` and `instance` the vector_search job of scylla-monitoring (prometheus-config.sh) gives a target.

    Its two relabel rules, applied as Prometheus does: source labels joined with ';', the regex anchored at both ends.
    `__port__` is not a label Prometheus sets, so it is always empty.
    """
    address = re.sub(r"^(.+);$", r"\1:6080", f"{target};")
    instance_match = re.fullmatch(r";(.+):.+", f";{address}")
    return address, instance_match.group(1) if instance_match else address


@pytest.mark.parametrize(
    ("ip", "expected_address", "expected_instance"),
    [
        ("10.4.1.80", "10.4.1.80:6080", "10.4.1.80"),
        ("fd00::1", "[fd00::1]:6080", "[fd00::1]"),
    ],
)
def test_vector_search_targets_are_scraped_on_port_6080(ip, expected_address, expected_instance):
    """Prometheus scrapes `ip:6080` and labels it with the bare ip, which the dashboard's node variable matches.

    Targets written as `ip:6080` became `ip:6080:6080`, and every scrape failed.
    """
    [target] = BaseMonitorSet.vector_search_targets(monitor_set(1, [vs_node(ip, "eu-west-1")]), False)[0]["targets"]

    assert scrape_address_and_instance(target) == (expected_address, expected_instance)


def test_vector_search_targets_warn_on_a_port_monitoring_does_not_scrape():
    """scylla-monitoring scrapes port 6080 only, so another vector_store_port gets a warning."""
    monitors = monitor_set(1, [vs_node("10.0.0.1", "eu-west-1")], vector_store_port=7080)

    assert BaseMonitorSet.vector_search_targets(monitors, cloud_prometheus=False)[0]["targets"] == ["10.0.0.1"]
    monitors.log.warning.assert_called_once()


def test_vector_search_targets_do_not_warn_on_port_6080():
    """The default vector_store_port is the one scylla-monitoring scrapes."""
    monitors = monitor_set(1, [vs_node("10.0.0.1", "eu-west-1")])

    BaseMonitorSet.vector_search_targets(monitors, cloud_prometheus=False)

    monitors.log.warning.assert_not_called()


@pytest.mark.parametrize(
    ("vs_nodes", "cloud_prometheus"),
    [
        ([vs_node("10.0.0.1", "eu-west-1")], True),  # xcloud: the cloud Prometheus has the vector-store metrics
        (None, False),  # no vector-store cluster
    ],
)
def test_vector_search_targets_empty(vs_nodes, cloud_prometheus):
    """No targets with cloud Prometheus or without a vector-store cluster."""
    assert BaseMonitorSet.vector_search_targets(monitor_set(1, vs_nodes), cloud_prometheus=cloud_prometheus) == []


def test_empty_vector_search_targets_still_written_as_a_file():
    """Docker mounts a missing path as a directory, so even no targets must give a file Prometheus can read."""
    node = MagicMock()

    BaseMonitorSet._write_vector_search_targets(monitor_set(1, []), node, cloud_prometheus=True)

    written = shlex.split(node.remoter.run.call_args.args[0])
    assert written[:2] == ["printf", "%s"]
    assert yaml.safe_load(written[2]) == []
    assert written[3:] == [">", "/conf/vector_search_servers.yml"]


def start_all_command(monitors) -> str:
    """The command `start_scylla_monitoring` runs to start the monitoring stack."""
    node = MagicMock(tags={"TestId": "1"})
    node._remote_yaml.return_value.__enter__.return_value = {}
    for name in ("add_sct_dashboards_to_grafana", "save_sct_dashboards_config", "save_monitoring_version"):
        setattr(monitors, name, MagicMock())
    monitors._create_manager_prometheus_yaml = MagicMock()
    monitors.sct_dashboard_json_file = "/nonexistent/sct-dashboard.json"
    monitors.update_default_time_range = MagicMock()

    BaseMonitorSet.start_scylla_monitoring(monitors, node)

    return next(c.args[0] for c in node.remoter.run.call_args_list if "start-all.sh" in c.args[0])


@pytest.mark.parametrize("n_vector_store_nodes", [0, None])
def test_start_all_without_vector_search_when_no_vector_store(n_vector_store_nodes):
    """Without vector-store nodes start-all.sh runs as before."""
    command = start_all_command(monitor_set(n_vector_store_nodes))

    assert "vector-search" not in command
    assert "VECTOR_SEARCH_ARG" not in command


def test_start_all_passes_vector_search_behind_template_check():
    """With vector-store nodes, `--vector-search` is passed only if the monitoring stack has the dashboard."""
    command = start_all_command(monitor_set(2, [vs_node("10.0.0.1", "eu-west-1")]))

    assert "if [ -e grafana/scylla-vector-search.template.json ]" in command
    assert '--vector-search $(realpath "/conf/vector_search_servers.yml")' in command
    start_all_line = next(line for line in command.splitlines() if "./start-all.sh" in line)
    assert " $VECTOR_SEARCH_ARG " in start_all_line
    # the whole script goes into `bash -ce '...'`
    assert command.startswith("bash -ce '") and command.count("'") == 4  # the outer pair + GF_USERS_DEFAULT_THEME
