"""FPVGate timing interface for RotorHazard.

An FPVGate is one receiver node (RX5808 builds) or eight (ESP32-C5 multi-pilot
builds). The plugin talks to it over HTTP:

    GET  /api/rh/info   firmware, radio, frequency range and every node's
                        frequency and enter/exit levels
    GET  /api/rh/clock  the gate's clock, in microseconds since boot. Polling
                        it also tells the gate the plugin is connected, which
                        makes it report every pass (and stop sending laps the
                        version 1 way)
    POST /api/rh/node   {"node", "frequency", "enter", "exit"}: tune one node
    GET  /api/rh/events server-sent events (api 2; api 1 firmware sends them
                        on the browser's /events among its own):
        rhPass  {"node", "us", "peak"}  a pass, timed at its RSSI peak
        rhRssi  {"rssi": [...], "in"}   every node's RSSI (0-255), 10 times a
                                        second (20 from 1.9.0-Multi-Alpha-3,
                                        each the highest since the last); "in"
                                        has bit n set while node n is inside
                                        the gate. With "us" (gate clock) the
                                        reading is timed by the gate, else on
                                        arrival
    C5 gates that report "rawMax" in /api/rh/info also send "rawPeak" and
    "raw": [...], the same RSSI at full resolution (0-1023, levels x 4).
    Newer C5 gates also send, in rhPass, "levelUs" (the pass timed at 0-255,
    "us" being at 0-1023), and in rhRssi "us" plus "peakAge" and
    "levelPeakAge": per node, how many us before "us" the first and last
    samples at its peak were. The history then has each peak at its sample
    time, so the Marshal page recalculates passes to the live times.
    Gates that report "passSeq" in /api/rh/info number each rhPass ("seq")
    and keep the last 64 passes:
    GET  /api/rh/passes?since=n  {"bootId", "latestSeq", "truncated",
                                  "passes": [{"seq", "node", "us", ...}]}
    After the stream reconnects, the plugin reads the passes it missed there.

Passes carry the gate's timestamp, converted with the measured clock offset.
Network delay affects arrival order and admission near race boundaries, but
is not added to the recorded timestamp.
"""

import json
import logging
from collections import deque
from time import monotonic

import gevent
import gevent.event
import gevent.lock
import gevent.queue
import requests

from BaseHardwareInterface import BaseHardwareInterface, PeakNadirHistory, MarshalType
from Node import Node

logger = logging.getLogger(__name__)

HTTP_TIMEOUT_S = 2.0
STREAM_TIMEOUT_S = (3.0, 5.0)   # connect, read (the gate sends RSSI 10-20 times a second)
CLOCK_POLL_S = 5.0              # the gate drops the link after 15 s without a poll
CLOCK_WINDOW = 12               # recent clock samples; the fastest round trip wins
RECONNECT_S = 3.0
RSSI_MAX = 255
# A node's passes closer together than this are fragments of one fly-through
# (gates before 1.9.0-Multi-Alpha-3 report each multipath dip as a pass); the
# first is kept. Courses that revisit the same gate within 0.5 s need a
# smaller filter interval; timestamps alone cannot distinguish a revisit.
PASS_FRAGMENT_S = 0.5
# A peak older than this in an rhRssi message is a node with no recent
# samples (switched off, or not yet sampled): history takes arrival time.
PEAK_AGE_MAX_US = 1_000_000
# Passes waiting for RotorHazard. Handing a pass over blocks while
# RotorHazard's own queue is full, so it happens away from the stream reader,
# which would otherwise stop reading RSSI too. Beyond this many waiting, new
# passes are dropped (and counted). Main-gate RSSI can recover laps through
# Marshal; split passes have no Marshal recovery path.
PASS_BACKLOG_MAX = 64
OVERLOAD_LOG_S = 5.0            # at most one overload warning this often
# Pass sequence numbers remembered, so a pass both replayed after a reconnect
# and sent on the new stream is handed to RotorHazard once.
SEEN_PASSES = 256


def get_info(address, timeout=HTTP_TIMEOUT_S):
    """The gate's /api/rh/info, or None when it can't be reached."""
    try:
        response = requests.get(f"http://{address}/api/rh/info", timeout=timeout)
        response.raise_for_status()
        return response.json()
    except Exception as exc:
        logger.debug("FPVGate at %s: no info (%s)", address, exc)
        return None


class FPVGateNode(Node):
    def __init__(self, local_index):
        super().__init__()
        self.local_index = local_index
        # RotorHazard's newest node API: enter/exit levels, 0-255 RSSI.
        self.api_level = 35
        self.init()
        self.max_rssi_value = RSSI_MAX + 1   # readings must be below this
        # Set once RotorHazard has chosen the value, so a reconnect pushes
        # RotorHazard's choice to the gate instead of adopting the gate's.
        self.rh_frequency = False
        self.requested_frequency = None
        self.frequency_error = None
        self.rh_levels = False


class FPVGateInterface(BaseHardwareInterface):
    def __init__(self, address, node_count, status_callback=None, info=None, frequencies_callback=None,
                 full_rssi=False, frequency_changed_callback=None):
        super().__init__()
        self.address = address
        # Called with the nodes after the gate's frequencies were adopted on
        # the first connection, for RotorHazard's profile to follow them.
        self.frequencies_callback = frequencies_callback
        # Called with a node whenever its frequency changes, for split gates
        # to follow it.
        self.frequency_changed_callback = frequency_changed_callback
        self._ever_connected = False
        self._nodes = [FPVGateNode(i) for i in range(node_count)]
        # With full_rssi, RotorHazard sees the C5's 0..1023 RSSI and levels;
        # the gate stores levels as 0..255, so they are scaled by 4 each way.
        self.full_rssi = full_rssi
        self.scale = 1
        self._set_scale(info)
        # The gate's settings from startup, so RotorHazard starts from them.
        for node, slot in zip(self._nodes, (info or {}).get("nodes", [])):
            node.frequency = slot.get("frequency", 0)
            node.enter_at_level = slot.get("enter", 0) * self.scale
            node.exit_at_level = slot.get("exit", 0) * self.scale
        # The RSSI history (every node, 10-20 times a second) is what
        # RotorHazard's Marshal page recalculates laps from.
        self.marshal_type = MarshalType.FULL_RSSI
        self._last_pass_s = {}   # node index -> gate time of its last pass, for PASS_FRAGMENT_S
        self._passes = gevent.queue.Queue(maxsize=PASS_BACKLOG_MAX)
        self.passes_dropped = 0
        self.pass_backlog_peak = 0
        self._overload_logged_s = None
        self._pass_thread = None
        self.ready_failure_msg = "FPVGate is not connected. Check the gate, then reconnect in Settings."
        self.status_callback = status_callback
        self.info = None
        self.connected = False
        self.sync_ms = None
        self._clock = deque(maxlen=CLOCK_WINDOW)
        self._offset = None
        self._last_clock_reading = None
        self._running = False
        self._threads = []
        self._stream_response = None
        self._boot_id = None          # the gate boot the pass numbers below belong to
        self._last_seq = 0            # replay from after this
        self._seen = deque(maxlen=SEEN_PASSES)
        self.passes_replayed = 0
        self.passes_missed = 0        # gone from the gate's record before a replay
        self._session = requests.Session()
        self._push_lock = gevent.lock.BoundedSemaphore()
        self._clock_lock = gevent.lock.BoundedSemaphore()

    def _set_scale(self, info):
        """Pick the RSSI scale from the gate's info, until the first connection
        fixes it (RotorHazard's levels are in that scale from then on)."""
        if not info or self._ever_connected:
            return
        raw_max = info.get("rawMax")
        if self.full_rssi and not raw_max:
            logger.warning("FPVGate firmware %s has no full-resolution RSSI; using 0-255", info.get("version", "?"))
        self.scale = (raw_max + 1) // (RSSI_MAX + 1) if self.full_rssi and raw_max else 1
        for node in self._nodes:
            node.max_rssi_value = (RSSI_MAX + 1) * self.scale

    def _to_gate(self, level):
        return max(0, min(RSSI_MAX, round(int(level) / self.scale)))

    @property
    def nodes(self):
        return self._nodes

    @nodes.setter
    def nodes(self, value):
        pass

    @property
    def ready(self):
        return self.connected and self._offset is not None

    #
    # Lifecycle
    #

    def start(self):
        if self._running or not self.address:
            return None
        self._running = True
        self._threads = [gevent.spawn(self._stream_loop), gevent.spawn(self._clock_loop)]
        # Outlives reconnects: killing it mid-handoff would lose that pass.
        if self._pass_thread is None or self._pass_thread.dead:
            self._pass_thread = gevent.spawn(self._pass_loop)
        return True

    def stop(self):
        self._running = False
        for thread in self._threads:
            thread.kill(block=False)
        self._threads = []
        self._set_connected(False)

    def restart(self, address=None):
        self.stop()
        if address is not None:
            self.address = address
        self._clock.clear()
        self._offset = None
        self._last_clock_reading = None
        if address is not None:
            # Another gate's numbering: start afresh rather than replay.
            self._boot_id = None
            self._last_seq = 0
            self._seen.clear()
        return self.start()

    def _set_connected(self, connected):
        if connected != self.connected:
            self.connected = connected
            if not connected:
                # Don't leave the last readings on screen as if they were live.
                for node in self._nodes:
                    node.current_rssi = 0
                    node.crossing_flag = False
            logger.info("FPVGate at %s %s", self.address, "connected" if connected else "disconnected")
            if self.status_callback:
                self.status_callback()

    #
    # Clock
    #

    def _sample_clock(self):
        with self._clock_lock:
            self._sample_clock_locked()

    def _sample_clock_locked(self):
        t0 = monotonic()
        response = self._session.get(f"http://{self.address}/api/rh/clock", timeout=HTTP_TIMEOUT_S)
        t1 = monotonic()
        response.raise_for_status()
        gate_s = response.json()["us"] / 1e6
        if self._last_clock_reading is not None and gate_s < self._last_clock_reading:
            self._clock.clear()
            self._last_pass_s.clear()
            self._offset = None
            logger.info("FPVGate at %s restarted its clock; resynchronizing", self.address)
            # The gate rebooted, so the event stream is a dead connection that
            # would only time out later; passes sent meanwhile would be lost.
            # Close it so the stream loop reconnects now.
            response = self._stream_response
            if response is not None:
                response.close()
        self._last_clock_reading = gate_s
        self._clock.append((t1 - t0, gate_s - (t0 + t1) / 2))
        rtt, offset = min(self._clock)
        # A clock correction between the history peak and its delayed pass
        # would timestamp the same samples with two different offsets. Keep
        # polling for the heartbeat and fresh measurements, but adopt an
        # updated offset between passes. A restarted gate still resyncs now.
        if self._offset is None or not any(node.crossing_flag for node in self._nodes):
            self._offset = offset
            self.sync_ms = rtt * 500  # worst case error is half the round trip

    def _resync_clock(self):
        with self._clock_lock:
            self._clock.clear()
            self._offset = None
            self._last_pass_s.clear()
            self._sample_clock_locked()

    def _clock_loop(self):
        while self._running:
            try:
                if len(self._clock) < 4:   # settle quickly after (re)connecting
                    self._sample_clock()
                    gevent.sleep(0.2)
                    continue
                self._sample_clock()
            except Exception as exc:
                logger.debug("FPVGate clock poll failed: %s", exc)
            gevent.sleep(CLOCK_POLL_S)

    def server_time(self, gate_us):
        """A gate timestamp on RotorHazard's monotonic clock (seconds)."""
        return gate_us / 1e6 - self._offset

    #
    # Event stream
    #

    def _stream_loop(self):
        while self._running:
            try:
                info = get_info(self.address)
                if not info:
                    raise ConnectionError("no answer from /api/rh/info")
                self._apply_info(info)
                # Obtain an offset from this connection before admitting timestamped passes.
                self._resync_clock()
                # The gate only serves event streams to clients that accept one.
                path = "/api/rh/events" if info.get("api", 1) >= 2 else "/events"
                with self._session.get(f"http://{self.address}{path}", stream=True,
                                       headers={"Accept": "text/event-stream"},
                                       timeout=STREAM_TIMEOUT_S) as response:
                    response.raise_for_status()
                    self._stream_response = response
                    self._set_connected(True)
                    # Before reading the stream, so the missed passes reach
                    # RotorHazard ahead of the new ones.
                    if info.get("passSeq") and not self._replay_missed():
                        raise ConnectionError("pass replay unavailable")
                    event, data = None, []
                    # chunk_size=1: the default 512 waits for ~7 events and
                    # delivers them in bursts about a second apart.
                    for line in response.iter_lines(chunk_size=1, decode_unicode=True):
                        if not self._running:
                            break
                        if line is None:
                            continue
                        if line == "":
                            if event and data:
                                self._handle_event(event, "\n".join(data))
                            event, data = None, []
                        elif line.startswith("event:"):
                            event = line[6:].strip()
                        elif line.startswith("data:"):
                            data.append(line[5:].lstrip())
            except Exception as exc:
                logger.debug("FPVGate stream ended: %s", exc)
            self._stream_response = None
            self._set_connected(False)
            if self._running:
                gevent.sleep(RECONNECT_S)

    def _get_passes(self, since):
        response = self._session.get(f"http://{self.address}/api/rh/passes", params={"since": since},
                                     timeout=HTTP_TIMEOUT_S)
        response.raise_for_status()
        return response.json()

    def _replay_missed(self):
        """Hand RotorHazard the passes the gate made while the stream was
        down. On the first connection, only note where the gate's numbering
        is: earlier passes belong to no race RotorHazard has seen."""
        try:
            since = self._last_seq
            record = self._get_passes(since)
            boot = record.get("bootId")
            if self._boot_id is None:
                # Not marked seen: a pass made since the stream opened is
                # still to come on it.
                self._boot_id = boot
                self._last_seq = record.get("latestSeq", 0)
                return True
            if boot != self._boot_id:
                # The gate rebooted and numbers from 1 again; its clock was
                # resynchronised before this stream opened.
                logger.info("FPVGate at %s rebooted; recovering the passes since", self.address)
                self._resync_clock()
                record = self._get_passes(0)
                if record.get("bootId") != boot:
                    return False
                self._boot_id = boot
                self._seen.clear()
                self._last_seq = since = 0
            passes = record.get("passes", [])
            if record.get("truncated"):
                first = passes[0]["seq"] if passes else record.get("latestSeq", since) + 1
                missed = first - since - 1
                self.passes_missed += missed
                self._last_seq = first - 1
                logger.warning("FPVGate at %s: %d passes fell out of the replay buffer", self.address, missed)
            replayed = 0
            for msg in passes:
                if msg.get("seq") not in self._seen:
                    self._on_pass(msg)
                    replayed += 1
            if replayed:
                self.passes_replayed += replayed
                logger.info("FPVGate at %s: recovered %d passes missed while disconnected", self.address, replayed)
            return True
        except (OSError, ValueError) as exc:
            logger.warning("FPVGate at %s: could not recover missed passes (%s)", self.address, exc)
            return False

    def _apply_info(self, info):
        self.info = info
        self._set_scale(info)
        scale = self.scale
        for node, slot in zip(self._nodes, info.get("nodes", [])):
            if node.rh_frequency:
                node.frequency = slot.get("frequency", 0)
                self._confirm_frequency(node, node.requested_frequency)
            elif node.frequency != slot.get("frequency", 0):
                node.frequency = slot.get("frequency", 0)
                self._frequency_changed(node)
            enter, exit = slot.get("enter", 0) * scale, slot.get("exit", 0) * scale
            if node.rh_levels:
                self._push(node, enter=self._to_gate(node.enter_at_level), exit=self._to_gate(node.exit_at_level))
            elif not self._ever_connected or (enter, exit) != (node.enter_at_level, node.exit_at_level):
                # Adopt the gate's levels and have RotorHazard store them in
                # its profile and show them.
                node.enter_at_level = enter
                node.exit_at_level = exit
                if callable(self.new_enter_or_exit_at_callback):
                    gevent.spawn(self.new_enter_or_exit_at_callback, node, True)
                    gevent.spawn(self.new_enter_or_exit_at_callback, node, False)
        if not self._ever_connected:
            self._ever_connected = True
            if callable(self.frequencies_callback):
                gevent.spawn(self.frequencies_callback, self._nodes)
        if len(info.get("nodes", [])) != len(self._nodes):
            logger.warning("FPVGate reports %d nodes but RotorHazard set up %d; restart RotorHazard to match",
                           len(info.get("nodes", [])), len(self._nodes))

    def _handle_event(self, event, data):
        if event == "rhPass":
            msg = json.loads(data)
            seq = msg.get("seq", 0)
            if self._boot_id is not None and seq > self._last_seq + 1:
                if not self._replay_missed() or seq > self._last_seq + 1:
                    raise ConnectionError("pass sequence gap could not be recovered")
            self._on_pass(msg)
        elif event == "rhRssi":
            self._on_rssi(json.loads(data))

    def _on_pass(self, msg):
        seq = msg.get("seq")
        if seq is not None:
            if seq in self._seen:
                return
            self._seen.append(seq)
            self._last_seq = max(self._last_seq, seq)
        index = msg.get("node", -1)
        if not 0 <= index < len(self._nodes) or self._offset is None:
            return
        node = self._nodes[index]
        # The pass timed at the scale RotorHazard's history uses (see _on_rssi).
        pass_us = msg["levelUs"] if self.scale == 1 and "levelUs" in msg else msg["us"]
        pass_s = pass_us / 1e6
        last = self._last_pass_s.get(index)
        if last is not None and 0 <= pass_s - last < PASS_FRAGMENT_S:
            logger.debug("FPVGate node %d: pass %.3f s after the last one ignored", index + 1, pass_s - last)
            return
        self._last_pass_s[index] = pass_s
        peak = msg.get("rawPeak", 0) if self.scale > 1 else msg.get("peak", 0)
        if peak:
            node.pass_peak_rssi = peak
            node.node_peak_rssi = max(peak, node.node_peak_rssi)
        try:
            self._passes.put_nowait((node, self.server_time(pass_us), peak or None))
        except gevent.queue.Full:
            self.passes_dropped += 1
            self._report_overload()
            return
        self.pass_backlog_peak = max(self.pass_backlog_peak, self._passes.qsize())

    def _pass_loop(self):
        """Hand passes to RotorHazard, in the order the gate sent them."""
        while True:
            node, timestamp, peak = self._passes.get()
            if not callable(self.pass_record_callback):
                continue
            try:
                self.pass_record_callback(node, timestamp, BaseHardwareInterface.LAP_SOURCE_REALTIME, peak=peak)
            except Exception:
                logger.exception("FPVGate: RotorHazard failed to record a pass for node %d", node.local_index + 1)

    def _report_overload(self):
        now = monotonic()
        if self._overload_logged_s is not None and now - self._overload_logged_s < OVERLOAD_LOG_S:
            return
        recovery = ("Split passes cannot be recovered through Marshal." if isinstance(self, FPVGateSplitInterface)
                    else "Their RSSI is recorded; laps can be recalculated on the Marshal page.")
        logger.warning("FPVGate at %s: %d passes dropped. %s Check receiver thresholds and server load.",
                       self.address, self.passes_dropped, recovery)
        self._overload_logged_s = now
        if self.status_callback:
            gevent.spawn(self.status_callback)

    def _on_rssi(self, msg):
        # Timed by the gate when it says when, so a slow read doesn't shift
        # the Marshal trace against the passes.
        readtime = self.server_time(msg["us"]) if "us" in msg and self._offset is not None else monotonic()
        inside = msg.get("in", 0)
        values = msg.get("raw", []) if self.scale > 1 else msg.get("rssi", [])
        # When each value was sampled (newer C5 gates): its peak's first and
        # last sample, in us before "us", at the scale shown.
        ages = msg.get("peakAge" if self.scale > 1 else "levelPeakAge") if "us" in msg else None
        for index, rssi in enumerate(values):
            if index >= len(self._nodes):
                break
            node = self._nodes[index]
            node.current_rssi = rssi
            node.node_peak_rssi = max(rssi, node.node_peak_rssi)
            node.node_nadir_rssi = min(rssi, node.node_nadir_rssi) if node.node_nadir_rssi else rssi
            history = PeakNadirHistory(node.index)
            history.peakRssi = rssi
            if ages and len(ages) >= 2 * index + 2 and 0 <= ages[2 * index + 1] <= ages[2 * index] <= PEAK_AGE_MAX_US:
                # RotorHazard's peak times: ms before readtime, first then last.
                history.peakFirstTime = ages[2 * index] / 1000
                history.peakLastTime = ages[2 * index + 1] / 1000
            self.process_history(node, readtime, history)
            crossing = bool(inside >> index & 1)
            if crossing != node.crossing_flag:
                node.crossing_flag = crossing
                if callable(self.node_crossing_callback):
                    gevent.spawn(self.node_crossing_callback, node)

    #
    # Tuning (RotorHazard -> gate)
    #

    def _push(self, node, **values):
        if not self.address:
            return None
        try:
            # One at a time: each connection costs the gate memory.
            with self._push_lock:
                response = self._session.post(f"http://{self.address}/api/rh/node",
                                              json=dict(node=node.local_index, **values), timeout=HTTP_TIMEOUT_S)
            response.raise_for_status()
            return response.json()
        except Exception as exc:
            logger.debug("FPVGate node %d update failed: %s", node.local_index + 1, exc)
            return None

    # Until the gate has been reached once, settings from RotorHazard are its
    # profile being loaded at startup, not a choice: the gate's own frequencies
    # and levels win, and RotorHazard's profile is updated to them on connect.
    def set_frequency(self, node_index, frequency, band=None, channel=None):
        node = self._nodes[node_index]
        if not self._ever_connected:
            return None
        node.rh_frequency = True
        node.debug_pass_count = 0
        node.requested_frequency = frequency
        self._confirm_frequency(node, frequency)
        return None

    def _confirm_frequency(self, node, frequency):
        stored = self._push(node, frequency=frequency)
        if not isinstance(stored, dict) or type(stored.get("frequency")) is not int:
            node.frequency_error = f"Node {node.local_index + 1}: could not confirm {frequency} MHz on the gate."
            logger.warning("FPVGate at %s: %s", self.address, node.frequency_error)
            if self.status_callback:
                gevent.spawn(self.status_callback)
            return False
        previous_error = node.frequency_error
        node.frequency = stored["frequency"]
        node.frequency_error = (None if node.frequency == frequency else
                                f"Node {node.local_index + 1}: requested {frequency} MHz; gate accepted {node.frequency} MHz.")
        if previous_error != node.frequency_error and self.status_callback:
            gevent.spawn(self.status_callback)
        if node.frequency != frequency:
            logger.warning("FPVGate at %s: %s", self.address, node.frequency_error)
        self._frequency_changed(node)
        return True

    def _frequency_changed(self, node):
        if callable(self.frequency_changed_callback):
            gevent.spawn(self.frequency_changed_callback, node)

    def transmit_enter_at_level(self, node, level):
        return level

    # A level of 0 is RotorHazard having no value yet (a new profile sets
    # every node to 0 at startup): keep the gate's, which RotorHazard then
    # reads back into the profile.
    # Unchanged levels aren't sent: RotorHazard sets back every level the
    # plugin has just adopted from the gate, 16 at once for 8 nodes, and a
    # XIAO's heap low-water mark was 3 KB after such a burst of connections.
    def set_enter_at_level(self, node_index, level):
        node = self._nodes[node_index]
        if not self._ever_connected or not level or int(level) <= 0:
            return node.enter_at_level
        node.rh_levels = True
        if int(level) != node.enter_at_level:
            node.enter_at_level = int(level)
            self._push_levels(node)
        return node.enter_at_level

    def transmit_exit_at_level(self, node, level):
        return level

    def set_exit_at_level(self, node_index, level):
        node = self._nodes[node_index]
        if not self._ever_connected or not level or int(level) <= 0:
            return node.exit_at_level
        node.rh_levels = True
        if int(level) != node.exit_at_level:
            node.exit_at_level = int(level)
            self._push_levels(node)
        return node.exit_at_level

    def _push_levels(self, node):
        """Send a node's levels to the gate and keep the levels it stored.
        Full-resolution levels land on the gate's 0..255 steps (4 apart)."""
        stored = self._push(node, enter=self._to_gate(node.enter_at_level), exit=self._to_gate(node.exit_at_level))
        if stored:
            node.enter_at_level = stored.get("enter", self._to_gate(node.enter_at_level)) * self.scale
            node.exit_at_level = stored.get("exit", self._to_gate(node.exit_at_level)) * self.scale

    #
    # Not applicable to FPVGate
    #

    def force_end_crossing(self, node_index):
        pass

    def jump_to_bootloader(self):
        pass

    def send_status_message(self, msgTypeVal, msgDataVal):
        return False

    def send_shutdown_button_state(self, stateVal):
        return False

    def send_shutdown_started_message(self):
        return False

    def send_server_idle_message(self):
        return False

    def get_fwupd_serial_name(self):
        return None

    def close_fwupd_serial_port(self):
        pass

    def get_info_node_obj(self):
        return None

    def inc_intf_read_block_count(self):
        pass

    def inc_intf_read_error_count(self):
        pass

    def inc_intf_write_block_count(self):
        pass

    def inc_intf_write_error_count(self):
        pass

    def get_intf_total_error_count(self):
        return 0

    def set_intf_error_report_percent_limit(self, percentVal):
        pass

    def get_intf_error_report_str(self, forceFlag=False):
        return None


class FPVGateSplitInterface(FPVGateInterface):
    """A gate part way round the course, for split times.

    It is not added to RotorHazard as timing hardware, so its nodes are not
    seats. Its node i follows the finish gate's node i (the same pilot, so the
    same frequency), and its passes are handed to split_callback as
    (gate, node index, RotorHazard monotonic time) to become that pilot's
    split. It keeps its own Enter/Exit levels, set on the gate itself: a
    different gate sees each pilot at a different strength.
    """

    def __init__(self, split_id, address, finish, split_callback, status_callback=None):
        super().__init__(address, 0, status_callback)
        self.split_id = split_id
        self.finish = finish
        self.split_callback = split_callback
        self._captures = {}

    def _set_connected(self, connected):
        if not connected:
            self._captures.clear()
        super()._set_connected(connected)

    def _apply_info(self, info):
        self.info = info
        slots = info.get("nodes", [])
        if len(slots) != len(self._nodes):
            self._nodes = [FPVGateNode(i) for i in range(len(slots))]
        for node, slot in zip(self._nodes, slots):
            node.frequency = slot.get("frequency", 0)
            node.enter_at_level = slot.get("enter", 0)
            node.exit_at_level = slot.get("exit", 0)
            self.follow(node.local_index)
        self._ever_connected = True

    def follow(self, index):
        """Tune node index to the finish gate's node index (off if the finish
        gate has no such node)."""
        if not 0 <= index < len(self._nodes):
            return
        node = self._nodes[index]
        finish_nodes = self.finish.nodes
        frequency = finish_nodes[index].frequency if index < len(finish_nodes) else 0
        if node.frequency == frequency:
            node.requested_frequency = frequency
            node.frequency_error = None
            return
        node.requested_frequency = frequency
        self._confirm_frequency(node, frequency)

    def _on_rssi(self, msg):
        # Keep telemetry for Sensor Tuning without adding race seats.
        inside = msg.get("in", 0)
        for index, (node, rssi) in enumerate(zip(self._nodes, msg.get("rssi", []))):
            node.current_rssi = rssi
            node.node_peak_rssi = max(rssi, node.node_peak_rssi)
            node.node_nadir_rssi = min(rssi, node.node_nadir_rssi) if node.node_nadir_rssi else rssi
            node.crossing_flag = bool(inside >> index & 1)
            capture = self._captures.get(index)
            if capture is not None:
                capture["total"] += rssi
                capture["count"] += 1

    def sensor_tuning_snapshot(self):
        """RotorHazard's Sensor Tuning provider format; no network requests."""
        return {
            "address": self.address,
            "connected": self.connected,
            "max_rssi": 255,
            "message": " ".join(node.frequency_error for node in self._nodes if node.frequency_error),
            "nodes": [{
                "index": node.local_index,
                "frequency": node.frequency,
                "enter": node.enter_at_level,
                "exit": node.exit_at_level,
                "rssi": node.current_rssi,
                "inside": node.crossing_flag,
                "peak": node.node_peak_rssi,
                "nadir": node.node_nadir_rssi,
            } for node in self._nodes],
        }

    def set_levels(self, node_index, enter, exit):
        if not self.connected:
            return {"ok": False, "message": "Split gate is not connected."}
        if type(node_index) is not int or not 0 <= node_index < len(self._nodes):
            return {"ok": False, "message": "Unknown split-gate node."}
        if type(enter) is not int or type(exit) is not int or not 0 <= exit < enter <= 255:
            return {"ok": False, "message": "Enter must be 1-255 and higher than Exit (0-254)."}

        node = self._nodes[node_index]
        if node_index in self._captures:
            return {"ok": False, "message": "Wait for the current RSSI capture to finish."}
        stored = self._push(node, enter=enter, exit=exit)
        if not isinstance(stored, dict) or any(type(stored.get(key)) is not int for key in ("enter", "exit")):
            return {"ok": False, "message": "The gate did not accept the threshold update."}
        if not 0 <= stored["exit"] < stored["enter"] <= 255:
            return {"ok": False, "message": "The gate returned invalid thresholds."}
        node.enter_at_level = stored["enter"]
        node.exit_at_level = stored["exit"]
        return {"ok": True, "enter": node.enter_at_level, "exit": node.exit_at_level}

    def capture_level(self, node_index, level):
        """Average receiver samples for three seconds, matching RH's capture window."""
        if level not in ("enter", "exit") or type(node_index) is not int or not 0 <= node_index < len(self._nodes):
            return {"ok": False, "message": "Unknown receiver or threshold."}
        if not self.connected or node_index in self._captures:
            return {"ok": False, "message": "Receiver is disconnected or already capturing."}
        capture = {"total": 0, "count": 0}
        self._captures[node_index] = capture
        try:
            gevent.sleep(3.0)
            if not self.connected or self._captures.get(node_index) is not capture:
                return {"ok": False, "message": "Receiver disconnected during capture."}
            if not capture["count"]:
                return {"ok": False, "message": "No RSSI samples received during capture."}
            node = self._nodes[node_index]
            value = int(round(capture["total"] / capture["count"]))
            if level == "enter" and node.node_peak_rssi > 0 and node.node_peak_rssi - value < 5:
                value = node.node_peak_rssi - 5
            del self._captures[node_index]
            return self.set_levels(node_index, value if level == "enter" else node.enter_at_level,
                                   value if level == "exit" else node.exit_at_level)
        finally:
            if self._captures.get(node_index) is capture:
                del self._captures[node_index]

    def _pass_loop(self):
        while True:
            node, timestamp, _peak = self._passes.get()
            try:
                self.split_callback(self, node.local_index, timestamp)
            except Exception:
                logger.exception("FPVGate split %d: failed to record a split for node %d",
                                 self.split_id + 1, node.local_index + 1)
