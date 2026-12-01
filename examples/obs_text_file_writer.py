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


def parse_id(text: str) -> int | None:
    try:
        return int(text)
    except ValueError:
        return None


def single_line(text: str) -> str:
    # a message with line breaks would take up several lines and exceed Max Lines
    return " ".join(text.splitlines())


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

    def lookup_name(self, table: dict[str, dict[int, str]], player: int | None, text: str) -> str:
        id_: int | None = parse_id(text)
        # ids shared by all games, e.g. the location "Cheat Console", belong to the "Archipelago" game
        for game in (self.get_game(player), "Archipelago"):
            name: str | None = table.get(game, {}).get(id_)
            if name is not None:
                return name
        return text

    async def on_print_json(self, packet: packets.PrintJSON):
        if packet.type not in self.shown_message_types:
            return

        # unknown ids fall back to the raw text, an exception here would close the connection
        buffer = []
        for d in packet.data:
            text: str = d.text or ""
            if d.type == JSONMessagePartType.ITEM_ID:
                buffer.append(self.lookup_name(self.game_item_id_to_name, d.player, text))
            elif d.type == JSONMessagePartType.PLAYER_ID:
                slot: NetworkSlot | None = self.slot_info.get(parse_id(text))
                buffer.append(text if slot is None else slot.name)
            elif d.type == JSONMessagePartType.LOCATION_ID:
                buffer.append(self.lookup_name(self.game_location_id_to_name, d.player, text))
            else:
                buffer.append(text)

        text: str = "".join(buffer)
        self.message_buffer.put_nowait(text)


async def write_lines(file_path: Path, lines: deque[str]):
    async with aiofiles.open(file_path, "w", encoding="utf-8") as f:
        await f.write("\n".join(lines))


async def main(cfg: Settings, stop_event: asyncio.Event):
    lines: deque[str] = deque(maxlen=cfg.max_lines)
    client = MessageLogClient(cfg.server, cfg.slot_name, cfg.password)

    async def write_file():
        # once a newer session started, the text file belongs to it
        if stop_event is StopEvent:
            await write_lines(cfg.file_path, lines)

    try:
        await write_file()  # clear file

        async with client:
            stop_task = asyncio.create_task(stop_event.wait())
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
                        lines.append(single_line(queue_task.result()))
                        await write_file()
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
        lines.append(single_line(status))
        try:
            await write_file()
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
    # each session keeps its own event, so an old session that is still connecting after the
    # 5 second timeout above still sees its stop request instead of reading the new event.
    # the session runs in the background, the connection state is written to the text file
    StopEvent = asyncio.Event()
    StopRequested = False
    Session = asyncio.run_coroutine_threadsafe(main(Config, StopEvent), Loop)
    return False


def script_description() -> str:
    return ("Writes the latest messages of an Archipelago lobby to a text file "
            "which can be read in OBS from a text source.\n\n"
            "Server: the room address, e.g. archipelago.gg:38281. "
            "Use ws://localhost:38281 for a local server without TLS.")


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
