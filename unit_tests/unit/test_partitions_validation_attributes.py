"""Tests for PartitionsValidationAttributes partition-range attributes.

The partition-range attributes are read unconditionally by the delete nemesis
(sdcm/nemesis/monkey/data_operations.py), so they must always be defined - also when
data_validation configures no validated range at all.
"""

from unittest.mock import MagicMock, patch

import pytest

from sdcm.utils.database_query_utils import PartitionsValidationAttributes


def build_attrs(max_partitions=None, partition_range=None):
    """Build PartitionsValidationAttributes for scylla_bench.test with the given max partitions and range."""
    return PartitionsValidationAttributes(
        tester=MagicMock(),
        table_name="scylla_bench.test",
        primary_key_column="pk",
        max_partitions_in_test_table=max_partitions,
        partition_range_with_data_validation=partition_range,
    )


def test_partition_range_attributes_default_without_validated_range():
    """Without a validated range, the range is 0-0 and every partition in the table is non-validated."""
    attrs = build_attrs(max_partitions="1000")

    assert attrs.partition_start_range == 0
    assert attrs.partition_end_range == 0
    # No protected range, so the whole table counts as non-validated.
    assert attrs.non_validated_partitions == 1000


def test_partition_range_attributes_default_without_any_data_validation():
    """Without max partitions or a validated range, all range and count attributes are zero."""
    attrs = build_attrs()

    assert attrs.max_partitions_in_test_table is None
    assert attrs.partition_start_range == 0
    assert attrs.partition_end_range == 0
    assert attrs.non_validated_partitions == 0


def test_partition_range_attributes_with_validated_range():
    """A validated range "0-800" of 1000 partitions leaves 200 non-validated partitions."""
    attrs = build_attrs(max_partitions="1000", partition_range="0-800")

    assert attrs.partition_start_range == 0
    assert attrs.partition_end_range == 800
    assert attrs.non_validated_partitions == 200


def test_non_validated_partitions_stays_zero_when_max_partitions_unset():
    """With a validated range but no max partitions, the non-validated count is zero."""
    attrs = build_attrs(partition_range="0-800")

    assert attrs.partition_end_range == 800
    assert attrs.non_validated_partitions == 0


@pytest.mark.parametrize("max_partitions,partition_range", [("400", "0-100"), ("10", "0-5")])
def test_partition_range_attributes_are_always_defined(max_partitions, partition_range):
    """Every combination used by the shipped test-cases must expose all three attributes."""
    attrs = build_attrs(max_partitions=max_partitions, partition_range=partition_range)

    assert attrs.non_validated_partitions == int(max_partitions) - attrs.partition_end_range


def test_partition_info_skips_coordinators_under_nemesis():
    """A parallel nemesis may hold the first DB node down: partition info goes through a node not under nemesis."""
    attrs = build_attrs()
    nodes = [MagicMock(running_nemesis="disrupt_hard_reboot_node"), MagicMock(running_nemesis=None)]
    attrs.tester.db_cluster.nodes = nodes
    attrs.tester.db_cluster.cql_connection_patient.side_effect = RuntimeError("stop after the connect")

    with patch("sdcm.utils.database_query_utils.TestFrameworkEvent"):
        assert attrs.collect_partitions_info() is None
    assert attrs.tester.db_cluster.cql_connection_patient.call_args.kwargs["node"] is nodes[1]


def test_partition_info_not_collected_when_every_node_is_under_nemesis():
    """With every DB node under nemesis there is no coordinator: nothing is queried and no ERROR is published."""
    attrs = build_attrs()
    attrs.tester.db_cluster.nodes = [MagicMock(running_nemesis="disrupt_hard_reboot_node")]

    assert attrs.collect_partitions_info() is None
    attrs.tester.db_cluster.cql_connection_patient.assert_not_called()
