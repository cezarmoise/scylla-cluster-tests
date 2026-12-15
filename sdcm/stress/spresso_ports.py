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

"""The ports of the Prometheus endpoint of the spresso containers on a loader.

The stress thread holds one port per container, and the monitor scrapes all of them.
Port 9190, the default of spresso, stays out of the range: a 'latte schema' call binds it
when free, and a run that asked for it would then fail to start.
"""

SPRESSO_METRICS_PORTS = tuple(range(9191, 9199))
