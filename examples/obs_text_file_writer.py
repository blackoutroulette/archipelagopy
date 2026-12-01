"""
Archipelago message overlay for OBS.

Shows the latest messages of an Archipelago room on stream: item sends and cheats, hints, joins
and leaves, chat and server chat, goals, releases and collects. The script connects to the room as
a tracker, writes the newest messages to a text file and OBS shows that file with a Text source.
It also writes [Connected] / [Disconnected: <reason>] lines, so you can see the connection state
on the source.

What this example shows about archipelagopy:
- Requesting game data: the server lists a checksum per game in the RoomInfo packet. The client
  requests only the games it doesn't have yet (or whose checksum changed) with GetDataPackage,
  and logs in once the DataPackage arrived (on_room_info, on_data_package).
- Resolving names: messages only contain item, location and player IDs. The DataPackage maps
  names to IDs per game, so the client builds reverse id -> name mappings
  (create_id_to_name_mappings) and uses the slot info from the Connected packet to know which
  game each player is playing (on_print_json).
- Running the asyncio client next to a host application: the client runs in its own thread and
  event loop, so OBS's UI thread is never blocked by network I/O.

Installing the script in OBS:
1. Install a 64-bit Python version that your OBS version supports (archipelagopy needs Python
   3.11 or newer).
2. In OBS, open Tools -> Scripts -> Python Settings and select the folder of that Python
   installation.
3. Install the dependencies into that same Python installation, e.g. on Windows:
   "C:\\path\\to\\python\\python.exe" -m pip install archipelagopy aiofiles
4. In Tools -> Scripts, click "+" and select this file. Fill in:
   - Server: the room address, e.g. archipelago.gg:38281. Use ws://localhost:38281 for a
     local server without TLS.
   - Server Password and Slot Name: any slot of the room, the script connects as a tracker and
     doesn't take over the slot.
   - Text File Path: where the messages are written to.
   - Max Lines: how many messages are kept in the file.
   Then press "Start/Stop". The client connects in the background and the text file shows
   [Connected] once the login succeeded, or [Disconnected: <reason>] if it failed. Press
   "Start/Stop" again to disconnect. Changed settings apply the next time you start.
5. Add a Text source to your scene, enable "Read from file" and select the same text file.
"""

import asyncio
import concurrent.futures
import threading
from asyncio import AbstractEventLoop
from collections import deque
from dataclasses import dataclass
from pathlib import Path

import aiofiles
import obspython as obs
import websockets
from archipelagopy import enums, packets, structs
from archipelagopy.callback_interface import OnConnectExceptionUnion
from archipelagopy.client import Client
from archipelagopy.enums import JSONMessagePartType
from archipelagopy.structs.game_data import GameData
from archipelagopy.structs.network_slot import NetworkSlot


@dataclass
class Settings:
    server: str
    slot_name: str
    password: str
    file_path: Path
    max_lines: int


# globals
Thread: threading.Thread | None = None
Loop: AbstractEventLoop | None = None
Config: Settings | None = None
StopEvent: asyncio.Event | None = None
Session: concurrent.futures.Future | None = None
# set on the obs thread, StopEvent is only set once the event loop processed the request
StopRequested: bool = False


def parse_server(server: str) -> tuple[str, int, bool]:
    """
    Parses "[ws://|wss://]host:port" into host, port and whether to use a secure connection.
    Raises a ValueError if the port is not a number.
    """

    secure: bool = not server.startswith("ws://")
    server = server.removeprefix("ws://").removeprefix("wss://").strip("/ ")
    host, _, port = server.rpartition(":")
    return host or "archipelago.gg", int(port), secure


class MessageLogClient(Client):
    # cached across reconnects, a game is only requested again if its checksum changed
    data_packages: dict[str, GameData] = {}
    game_item_id_to_name: dict[str, dict[int, str]] = {}
    game_location_id_to_name: dict[str, dict[int, str]] = {}

    # message types which are written to the text file
    shown_message_types: frozenset[enums.PrintJSONType] = frozenset({
        enums.PrintJSONType.JOIN,
        enums.PrintJSONType.PART,
        enums.PrintJSONType.HINT,
        enums.PrintJSONType.ITEM_SEND,
        enums.PrintJSONType.ITEM_CHEAT,
        enums.PrintJSONType.CHAT,
        enums.PrintJSONType.SERVER_CHAT,
        enums.PrintJSONType.GOAL,
        enums.PrintJSONType.RELEASE,
        enums.PrintJSONType.COLLECT,
    })

    def __init__(self, server: str, slot_name: str, password: str = ""):
        host, port, secure = parse_server(server)
        # disable the message size limit, data packages can be larger than the default of 1 MiB
        super().__init__(port, host, secure=secure, websocket_kwargs={"max_size": None})
        self.port: int = port
        self.host: str = host
        self.slot_name: str = slot_name
        self.password: str = password
        self.message_buffer: asyncio.Queue = asyncio.Queue()
        self.slot_info: dict[int, NetworkSlot] = {}
        self.server_version: structs.Version | None = None
        # set when the server refused the login, the connection itself stays open in that case
        self.closed_event: asyncio.Event = asyncio.Event()
        # written to the text file when the session ends
        self.disconnect_reason: str = ""

    def data_package_is_outdated(self, game: str, checksum: str) -> bool:
        if game not in self.data_packages:
            return True
        return self.data_packages[game].checksum != checksum

    async def on_room_info(self, packet: packets.RoomInfo):
        self.server_version = packet.version

        # find all games that are outdated or not present in the data packages
        data_package_requests = [
            game
            for game, checksum
            in packet.datapackage_checksums.items()
            if self.data_package_is_outdated(game, checksum)
        ]

        # request data packages for games that are outdated
        if data_package_requests:
            await self.send(packets.GetDataPackage(games=data_package_requests))
        else:
            await self.login()

    def create_id_to_name_mappings(self, game: str, data: GameData):
        # create item id to name mappings
        self.game_item_id_to_name[game] = {
            v: k for k, v in data.item_name_to_id.items()
        }

        # create location id to name mappings
        self.game_location_id_to_name[game] = {
            v: k for k, v in data.location_name_to_id.items()
        }

    async def login(self):
        # a tracker only reads messages, so it needs neither items nor slot data
        await self.send(
            packets.Connect(
                version=self.server_version,
                tags=["Tracker"],
                name=self.slot_name,  # slot name
                password=self.password,
            )
        )

    async def on_data_package(self, packet: packets.DataPackage):
        # update the data packages with the received data, this also stores the checksums,
        # so a game is only marked as up to date once its data actually arrived
        self.data_packages.update(packet.data.games)

        # create reverse mappings for item and location IDs to names
        for game, data in packet.data.games.items():
            self.create_id_to_name_mappings(game, data)

        await self.login()

    def print(self, msg: str):
        print(f"[{self.host}:{self.port}]: {msg}")

    def on_connect_error(self, error: OnConnectExceptionUnion):
        self.print(f"Failed to connect: {error}")
        self.disconnect_reason = f"Failed to connect: {error}"

    def on_connection_closed(self, close_code: websockets.CloseCode):
        err = f"Connection closed with code: {close_code.name}({close_code})"
        self.print(err)
        self.disconnect_reason = err

    async def on_connection_refused(self, packet: packets.ConnectionRefused):
        errors: str = ", ".join(packet.errors)
        err = f"Connection refused: {errors}"
        self.print(err)
        self.disconnect_reason = err
        # don't call self.stop() from inside a callback, let main() leave the client context instead
        self.closed_event.set()

    async def on_connected(self, packet: packets.Connected):
        self.slot_info.update(packet.slot_info)
        self.print(f"Logged in as: {packet.slot_info[packet.slot].name}")
        # show the connection state in obs
        self.message_buffer.put_nowait("[Connected]")

    def get_game(self, player: int | None) -> str | None:
        slot: NetworkSlot | None = self.slot_info.get(player)
        return None if slot is None else slot.game

    async def on_print_json(self, packet: packets.PrintJSON):
        if packet.type not in self.shown_message_types:
            return

        # unknown ids fall back to the raw text, an exception here would close the connection
        buffer = []
        for d in packet.data:
            text: str = d.text or ""
            if d.type == JSONMessagePartType.ITEM_ID:
                game: str | None = self.get_game(d.player)
                item: str = self.game_item_id_to_name.get(game, {}).get(int(text), text)
                buffer.append(item)
            elif d.type == JSONMessagePartType.PLAYER_ID:
                slot: NetworkSlot | None = self.slot_info.get(int(text))
                buffer.append(text if slot is None else slot.name)
            elif d.type == JSONMessagePartType.LOCATION_ID:
                game: str | None = self.get_game(d.player)
                location: str = self.game_location_id_to_name.get(game, {}).get(int(text), text)
                buffer.append(location)
            else:
                buffer.append(text)

        text: str = "".join(buffer)
        self.message_buffer.put_nowait(text)


async def write_lines(file_path: Path, lines: deque[str]):
    async with aiofiles.open(file_path, "w", encoding="utf-8") as f:
        await f.write("\n".join(lines))


async def main(cfg: Settings):
    lines: deque[str] = deque(maxlen=cfg.max_lines)
    client = MessageLogClient(cfg.server, cfg.slot_name, cfg.password)

    try:
        await write_lines(cfg.file_path, lines)  # clear file

        async with client:
            stop_task = asyncio.create_task(StopEvent.wait())
            client_task = asyncio.create_task(client.wait_closed())
            closed_task = asyncio.create_task(client.closed_event.wait())
            queue_task = asyncio.create_task(client.message_buffer.get())

            try:
                while True:
                    done, _ = await asyncio.wait(
                        [queue_task, stop_task, client_task, closed_task],
                        return_when=asyncio.FIRST_COMPLETED
                    )

                    # write the message first, so it isn't lost if the client closed at the same time
                    if queue_task in done:
                        lines.append(queue_task.result())
                        await write_lines(cfg.file_path, lines)
                        queue_task = asyncio.create_task(client.message_buffer.get())

                    # end if stop was called or the client closed
                    if not done.isdisjoint((stop_task, client_task, closed_task)):
                        return
            finally:
                # cancel pending tasks
                for task in (stop_task, client_task, closed_task, queue_task):
                    if not task.done():
                        task.cancel()
                        try:
                            await task
                        except asyncio.CancelledError:
                            pass
    except Exception as error:
        # nobody awaits the session, so report the error here
        client.print(f"Error: {error}")
        client.disconnect_reason = str(error)
    finally:
        client.print("Disconnected")

        # show the connection state in obs
        status: str = "[Disconnected]"
        if client.disconnect_reason:
            status = f"[Disconnected: {client.disconnect_reason}]"
        lines.append(status)
        try:
            await write_lines(cfg.file_path, lines)
        except OSError as error:
            client.print(f"Failed to write the text file: {error}")


def session_is_running() -> bool:
    return Session is not None and not Session.done()


def stop_session(wait: bool):
    global StopRequested

    if Loop is None or Loop.is_closed() or not session_is_running():
        return

    StopRequested = True
    Loop.call_soon_threadsafe(StopEvent.set)

    if not wait:
        return

    # wait until the client is stopped
    try:
        Session.result(timeout=5)
    except Exception:
        pass


def start_stop(props, prop):
    global Thread, Loop, StopEvent, Session, StopRequested

    # stop without waiting, the session finishes in the background and writes [Disconnected]
    if session_is_running() and not StopRequested:
        stop_session(wait=False)
        return False

    if Config is None:
        return False

    if not Config.server:
        print("Server field is empty")
        return False

    try:
        parse_server(Config.server)
    except ValueError:
        print(f"Invalid server address: {Config.server}, expected host:port")
        return False

    if not Config.slot_name:
        print("Slot Name is empty")
        return False

    if Config.file_path == Path():
        print("Text File Path is empty")
        return False

    # ensure target is a text file
    if Config.file_path.suffix != ".txt":
        Config.file_path = Config.file_path.with_suffix(".txt")

    if Loop is None or Loop.is_closed():
        # create threaded event loop
        Loop = asyncio.new_event_loop()
        Thread = threading.Thread(target=Loop.run_forever, daemon=True)
        Thread.start()

    # a previous session might still be stopping if the button was clicked twice quickly
    stop_session(wait=True)

    # create the stop event before starting the session, so stop_session() can't miss it.
    # the session runs in the background, the connection state is written to the text file
    StopEvent = asyncio.Event()
    StopRequested = False
    Session = asyncio.run_coroutine_threadsafe(main(Config), Loop)
    return False


def script_description() -> str:
    return ("Writes the latest messages of an Archipelago lobby to a text file "
            "which can be read in OBS from a text source")


def script_properties() -> dict:
    props = obs.obs_properties_create()

    obs.obs_properties_add_text(props, "server", "Server: ", obs.OBS_TEXT_DEFAULT)
    obs.obs_properties_add_text(props, "password", "Server Password: ", obs.OBS_TEXT_PASSWORD)
    obs.obs_properties_add_text(props, "slot_name", "Slot Name: ", obs.OBS_TEXT_DEFAULT)
    obs.obs_properties_add_path(props, "file_path", "Text File Path: ", obs.OBS_PATH_FILE_SAVE,
                                "Text files (*.txt)", str(Path.home()))
    obs.obs_properties_add_int(props, "max_lines", "Max Lines: ", 1, 100, 1)
    obs.obs_properties_add_button(props, "start_stop", "Start/Stop", start_stop)
    return props


def script_defaults(settings):
    obs.obs_data_set_default_int(settings, "max_lines", 5)


def script_update(settings):
    if settings is None:
        return

    global Config
    Config = Settings(
        obs.obs_data_get_string(settings, "server"),
        obs.obs_data_get_string(settings, "slot_name"),
        obs.obs_data_get_string(settings, "password"),
        Path(obs.obs_data_get_string(settings, "file_path")),
        obs.obs_data_get_int(settings, "max_lines"),
    )


def script_load(settings):
    script_update(settings)


def script_unload():
    stop_session(wait=True)

    if Loop is None or Loop.is_closed():
        return

    # stop the event loop thread, otherwise it keeps running after the script is reloaded
    Loop.call_soon_threadsafe(Loop.stop)
    if Thread is not None:
        Thread.join(timeout=5)

    if not Loop.is_running():
        Loop.close()
