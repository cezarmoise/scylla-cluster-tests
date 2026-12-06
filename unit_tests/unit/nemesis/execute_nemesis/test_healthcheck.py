def test_execute_nemesis_skips_health_check_when_previous_skipped(nemesis, nemesis_runner):
    """Test health check is skipped when previous nemesis was skipped."""
    nemesis_runner.last_nemesis_event = type(
        "MockEvent", (), {"is_skipped": True, "nemesis_name": "PreviousNemesis", "skip_reason": "Previous skip reason"}
    )()
    nemesis_runner.execute_nemesis(nemesis)
    nemesis_runner.cluster.check_cluster_health.assert_not_called()


def test_execute_nemesis_runs_health_check_when_previous_not_skipped(nemesis, nemesis_runner):
    """Test health check runs when previous nemesis was not skipped."""
    nemesis_runner.last_nemesis_event = type("MockEvent", (), {"is_skipped": False})()
    nemesis_runner.execute_nemesis(nemesis)
    nemesis_runner.cluster.check_cluster_health.assert_called_once()


def test_execute_nemesis_no_previous_event(nemesis, nemesis_runner):
    """Test health check runs when there's no previous nemesis event."""
    nemesis_runner.last_nemesis_event = None
    nemesis_runner.execute_nemesis(nemesis)
    nemesis_runner.cluster.check_cluster_health.assert_called_once()


def test_execute_nemesis_runs_health_check_before_picking_target(nemesis, nemesis_runner):
    """The gate runs before the runner marks its next target, so it checks that node, and only the
    nodes other runners are disrupting at that moment are left out of it (SCT-1311).
    """
    calls = []
    nemesis_runner.cluster.check_cluster_health.side_effect = lambda: calls.append("health_check")
    set_target_node = nemesis_runner.set_target_node
    nemesis_runner.set_target_node = lambda: (calls.append("set_target_node"), set_target_node())

    nemesis_runner.execute_nemesis(nemesis)

    assert calls == ["health_check", "set_target_node"]
