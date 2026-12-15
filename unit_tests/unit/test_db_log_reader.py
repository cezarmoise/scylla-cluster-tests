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

"""Tests of the events a forked sdcm.db_log_reader.DbLogReader publishes from the system log of its node."""

import json
import threading

import pytest

from sdcm.db_log_reader import DbLogReader
from sdcm.sct_events.continuous_event import ContinuousEventsRegistry
from sdcm.sct_events.database import SYSTEM_ERROR_EVENTS_PATTERNS
from sdcm.sct_events.nemesis import DisruptionEvent
from sdcm.wait import wait_for
from unit_tests.lib.events_utils import EventsUtilsMixin


@pytest.fixture
def error_line():
    """A system log line that DbLogReader turns into a DATABASE_ERROR event."""
    return "2026-12-12T10:00:23.692 node-7  !ERR | scylla[9533]  [shard 0:strm] raft_topology - Decommission failed"


@pytest.fixture
def raw_events_log():
    """Start the real events device and return its raw log, where the events published by the reader land."""
    EventsUtilsMixin.setup_events_processes(events_device=False, events_main_device=True, registry_patcher=True)
    yield EventsUtilsMixin.events_main_device.raw_events_log
    EventsUtilsMixin.teardown_events_processes()


@pytest.fixture
def database_errors(raw_events_log):
    """Callable returning the DATABASE_ERROR events the real events device logged so far."""

    def read():
        if not raw_events_log.exists():
            return []
        events = [json.loads(line) for line in raw_events_log.read_text().splitlines()]
        return [event for event in events if event["type"] == "DATABASE_ERROR"]

    return read


@pytest.fixture
def system_log(tmp_path):
    """An empty system log for the reader to follow."""
    path = tmp_path / "system.log"
    path.touch()
    return path


@pytest.fixture
def reader(system_log):
    """A DbLogReader of node n1 following system_log, not started; stopped after the test if it was started."""
    db_log_reader = DbLogReader(
        system_log=str(system_log),
        remoter=None,
        node_name="n1",
        system_event_patterns=SYSTEM_ERROR_EVENTS_PATTERNS,
        decoding_queue=None,
        log_lines=False,
    )
    yield db_log_reader
    if db_log_reader.pid is not None:
        db_log_reader.stop()
        db_log_reader.join(timeout=30)
        db_log_reader.kill()


@pytest.fixture
def reader_forked_before_nemesis_change(reader, running_at_fork, running_now):
    """The reader, started while `running_at_fork` ran; since then those nemeses ended and `running_now` began."""
    nemeses_at_fork = [
        DisruptionEvent(node="n1", nemesis_name=name, publish_event=False).begin_event() for name in running_at_fork
    ]
    reader.start()
    for nemesis in nemeses_at_fork:
        nemesis.end_event()
    for name in running_now:
        DisruptionEvent(node="n1", nemesis_name=name, publish_event=False).begin_event()
    return reader


@pytest.fixture
def reader_forked_while_registry_locked(reader):
    """The reader, started while another thread held the continuous events registry lock, as a nemesis beginning does."""
    held, release = threading.Event(), threading.Event()

    def hold_lock():
        with ContinuousEventsRegistry.lock:
            held.set()
            release.wait()

    holder = threading.Thread(target=hold_lock)
    holder.start()
    held.wait()
    reader.start()
    release.set()
    holder.join()
    return reader


def nemesis_names(subcontext: list[dict]) -> list[str]:
    """Return the nemesis names of an event subcontext."""
    return [nemesis["nemesis_name"] for nemesis in subcontext]


@pytest.mark.parametrize(
    "running_at_fork, running_now",
    [
        pytest.param(["old"], ["new"], id="another-nemesis-since-fork"),
        pytest.param(["old"], [], id="nemesis-ended-since-fork"),
        pytest.param([], ["new"], id="forked-before-any-nemesis"),
        pytest.param(["old"], ["new1", "new2"], id="parallel-nemeses"),
    ],
)
def test_published_event_names_nemeses_running_now(
    database_errors, reader_forked_before_nemesis_change, system_log, error_line, running_now
):
    """An event names the nemeses running when its line is read, not those running when the reader was forked."""
    system_log.write_text(f"{error_line}\n")

    events = wait_for(database_errors, timeout=30, step=0.1)
    assert [nemesis_names(event["subcontext"]) for event in events] == [running_now]


@pytest.mark.parametrize(
    "first_lines",
    [
        pytest.param([], id="database-error"),
        pytest.param(
            ["2026-12-12T10:00:20.104 node-7  !INFO | systemd[1]: Starting Scylla Server..."],
            id="continuous-event-first",
        ),
    ],
)
def test_reader_forked_while_registry_locked_publishes_events(
    database_errors, reader_forked_while_registry_locked, system_log, error_line, first_lines
):
    """A reader forked while another thread held the registry lock still publishes events: the lock is not inherited."""
    system_log.write_text("".join(f"{line}\n" for line in [*first_lines, error_line]))

    events = wait_for(database_errors, timeout=30, step=0.1)
    assert [event["line"] for event in events] == [f"{error_line}\n"]
