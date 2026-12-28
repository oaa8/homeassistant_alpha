"""A scripted Deako hub on loopback, for tests about timing.

The full simulator updates its state before it acknowledges a command, which
hides exactly the races these tests are about. Here every reply can be delayed,
withheld or lost on purpose, and a device's reported state only moves when its
EVENT goes out, as on real hardware. Nothing is advertised on the network.
"""
from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field


@dataclass
class FakeDevice:
    """One switch: what it is really doing, and what the hub last heard."""

    uuid: str
    power: bool = False
    dim: int | None = None
    ack_delay: float | None = 0.0  # None: the hub never acknowledges
    event_delay: float | None = 0.05  # None: the switch never answers
    list_gate: asyncio.Event | None = None  # holds back its DEVICE_FOUND
    event_delays: list[float | None] = field(default_factory=list)  # per command
    reported: dict = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.report()

    def report(self) -> None:
        self.reported = {"power": self.power}
        if self.dim is not None:
            self.reported["dim"] = self.dim


class FakeHub:
    """Speaks just enough of the protocol, and remembers what it was sent."""

    def __init__(self, *devices: FakeDevice) -> None:
        self.devices = {device.uuid: device for device in devices}
        self.commands: list[tuple[str, dict]] = []
        self.list_requests = 0
        self.ignore_list_requests = 0
        self.open_connections = 0
        self.port = 0
        self._writer: asyncio.StreamWriter | None = None
        self._server: asyncio.Server | None = None
        self._tasks: set[asyncio.Task] = set()

    async def start(self) -> None:
        self._server = await asyncio.start_server(
            self._serve, "127.0.0.1", self.port,
        )
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        self._server.close()
        for task in list(self._tasks):
            task.cancel()
        self.drop_connection()

    def drop_connection(self) -> None:
        if self._writer is not None:
            self._writer.close()
            self._writer = None

    def sent_to(self, uuid: str) -> list[bool]:
        """The power values commanded for one device, in order."""
        return [state["power"] for target, state in self.commands if target == uuid]

    def press(self, uuid: str, power: bool) -> None:
        """Somebody uses the wall switch, whether or not we are connected."""
        device = self.devices[uuid]
        device.power = power
        self.event(uuid)

    def event(self, uuid: str) -> None:
        device = self.devices[uuid]
        device.report()
        self._send(
            {
                "type": "EVENT",
                "data": {
                    "eventType": "DEVICE_STATE_CHANGE",
                    "target": uuid,
                    "state": dict(device.reported),
                },
            }
        )

    def _send(self, message: dict) -> None:
        if self._writer is not None and not self._writer.is_closing():
            self._writer.write(json.dumps(message).encode() + b"\r\n")

    def _spawn(self, coro) -> None:
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _serve(self, reader, writer) -> None:
        self._writer = writer
        self.open_connections += 1
        decoder = json.JSONDecoder()
        buffer = ""
        try:
            while data := await reader.read(4096):
                buffer += data.decode()
                while buffer := buffer.lstrip():
                    try:
                        message, end = decoder.raw_decode(buffer)
                    except json.JSONDecodeError:
                        break
                    buffer = buffer[end:]
                    self._handle(message)
        except ConnectionError:
            pass
        finally:
            self.open_connections -= 1
            writer.close()

    def _handle(self, message: dict) -> None:
        kind = message["type"]
        if kind == "PING":
            self._send(
                {
                    "type": "PING",
                    "transactionId": message["transactionId"],
                    "status": "ok",
                }
            )
        elif kind == "DEVICE_LIST":
            self.list_requests += 1
            if self.ignore_list_requests:
                self.ignore_list_requests -= 1
                return
            self._spawn(self._list_devices())
        elif kind == "CONTROL":
            uuid, state = message["data"]["target"], message["data"]["state"]
            self.commands.append((uuid, state))
            self._spawn(self._control(message["transactionId"], uuid, state))

    async def _list_devices(self) -> None:
        self._send(
            {
                "type": "DEVICE_LIST",
                "data": {"number_of_devices": len(self.devices)},
            }
        )
        for device in self.devices.values():
            self._spawn(self._found(device))

    async def _found(self, device: FakeDevice) -> None:
        if device.list_gate is not None:
            await device.list_gate.wait()
        dimmable = device.dim is not None
        self._send(
            {
                "type": "DEVICE_FOUND",
                "data": {
                    "uuid": device.uuid,
                    "name": f"Light {device.uuid}",
                    "capabilities": "power+dim" if dimmable else "power",
                    "state": dict(device.reported),
                },
            }
        )

    async def _control(self, transaction_id: str, uuid: str, state: dict) -> None:
        device = self.devices[uuid]
        # Fixed now, so a test can change the script between two commands.
        ack_delay, event_delay = device.ack_delay, device.event_delay
        if device.event_delays:
            event_delay = device.event_delays.pop(0)

        async def acknowledge() -> None:
            await asyncio.sleep(ack_delay)
            self._send(
                {
                    "type": "CONTROL",
                    "transactionId": transaction_id,
                    "status": "ok",
                }
            )

        if ack_delay is not None:
            self._spawn(acknowledge())
        if event_delay is not None:
            await asyncio.sleep(event_delay)
            device.power = state["power"]
            if "dim" in state:
                device.dim = state["dim"]
            self.event(uuid)
