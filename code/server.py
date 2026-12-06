"""Selector-based TCP server for the two-player Tic Tac Toe game."""

import argparse
import queue
import selectors
import socket
import time
import uuid
from dataclasses import dataclass, field

if __package__:
    from .game import GameSession
    from .protocol import FrameDecoder, ProtocolError, decode_message, encode_message
else:
    from game import GameSession
    from protocol import FrameDecoder, ProtocolError, decode_message, encode_message

HOST = "0.0.0.0"
MAX_PENDING_OUTPUT = 256 * 1024


@dataclass
class ClientConnection:
    """Tracks per-client networking state and buffered outgoing bytes."""

    address: tuple
    decoder: FrameDecoder = field(default_factory=FrameDecoder)
    output: bytearray = field(default_factory=bytearray)
    joined: bool = False
    close_after_write: bool = False
    alias: str | None = None


def parse_port(value):
    """Validate a CLI port value and convert it to a legal TCP port number."""
    try:
        port = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("port must be an integer") from error
    if not 1024 <= port <= 65535:
        raise argparse.ArgumentTypeError("port must be between 1024 and 65535")
    return port


def parse_args(argv=None):
    """Build and parse the command-line options for the server process."""
    parser = argparse.ArgumentParser(description="Run the Tic Tac Toe game server.")
    parser.add_argument("-p", "--port", required=True, type=parse_port)
    return parser.parse_args(argv)


class GameServer:
    def __init__(self, port):
        """Initialize the selector, socket, game state, and client bookkeeping."""
        self.selector = selectors.DefaultSelector()
        self.server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.server.bind((HOST, port))
        self.server.listen()
        self.server.setblocking(False)

        self.clients = {}
        self.game = GameSession()
        self.message_queue = queue.Queue()
        self.disconnected_players = {}
        self.live_aliases = {}
        self.disconnect_grace_seconds = 60
        self.selector.register(self.server, selectors.EVENT_READ)

    def run(self):
        """Run the main server loop, accepting sockets and processing queued events."""
        try:
            print(f"[*] Server listening on {HOST}:{self.server.getsockname()[1]}")
            while True:
                for key, mask in self.selector.select(timeout=1):
                    if key.fileobj is self.server:
                        self._accept_clients()
                    else:
                        self._handle_client_event(key.fileobj, mask)
                self._process_messages()
                self._expire_disconnected()
        except KeyboardInterrupt:
            print("\n[*] Shutting down server.")
        finally:
            self.close()

    def close(self):
        """Shut down all active client sockets and clean up selector resources."""
        for client_socket in list(self.clients):
            try:
                self.selector.unregister(client_socket)
            except (KeyError, ValueError):
                pass
            client_socket.close()
        self.selector.close()
        self.server.close()

    def _accept_clients(self):
        """Accept every pending client connection and register it for read events."""
        while True:
            try:
                client_socket, address = self.server.accept()
            except BlockingIOError:
                return

            client_socket.setblocking(False)
            state = ClientConnection(address)
            self.clients[client_socket] = state
            self.selector.register(client_socket, selectors.EVENT_READ, state)
            print(f"[+] Client connected: {address}")

    def _handle_client_event(self, client_socket, mask):
        """Dispatch a ready socket to the correct read/write handling logic."""
        if client_socket not in self.clients:
            return
        if mask & selectors.EVENT_READ:
            self._read_client(client_socket)
        if mask & selectors.EVENT_WRITE:
            self._write_client(client_socket)

    def _read_client(self, client_socket):
        """Read raw bytes from a client, decode any complete frames, and queue messages."""
        state = self.clients.get(client_socket)
        if state is None:
            return

        try:
            data = client_socket.recv(4096)
        except (ConnectionResetError, OSError):
            self.message_queue.put(("disconnect", client_socket, None))
            return
        if not data:
            self.message_queue.put(("disconnect", client_socket, None))
            return

        try:
            frames = state.decoder.feed(data)
            for frame in frames:
                try:
                    message = decode_message(frame)
                except ProtocolError as error:
                    self.message_queue.put(("protocol_error", client_socket, str(error)))
                else:
                    self.message_queue.put(("message", client_socket, message))
        except ProtocolError as error:
            self.message_queue.put(("protocol_error", client_socket, str(error)))

    def _write_client(self, client_socket):
        """Flush any queued output bytes to a connected client and close if needed."""
        state = self.clients.get(client_socket)
        if state is None:
            return

        try:
            sent = client_socket.send(state.output)
        except (ConnectionResetError, OSError):
            self.message_queue.put(("disconnect", client_socket, None))
            return

        del state.output[:sent]
        if state.close_after_write and not state.output:
            self.message_queue.put(("disconnect", client_socket, None))
        else:
            self._update_events(client_socket)

    def _process_messages(self):
        """Handle queued socket events such as game messages, protocol failures, and disconnects."""
        while True:
            try:
                event, client_socket, content = self.message_queue.get_nowait()
            except queue.Empty:
                return

            if client_socket not in self.clients:
                continue
            if event == "message":
                self._handle_message(client_socket, content)
            elif event == "protocol_error":
                self._queue_message(
                    client_socket,
                    "ERROR",
                    {"code": "BAD_MESSAGE", "reason": content},
                )
                if content == "Invalid or oversized frame length.":
                    state = self.clients.get(client_socket)
                    if state is not None:
                        state.close_after_write = True
                        self._update_events(client_socket)
            elif event == "disconnect":
                self._close_connection(client_socket, preserve=True)

    def _handle_message(self, client_socket, message):
        """Route a decoded game message through the session logic, including disconnects."""
        state = self.clients.get(client_socket)
        if state is None:
            return

        message_type = message["message"]
        if not state.joined:
            if message_type == "CONNECT":
                state._pending_alias = self._extract_alias(message["payload"])
            self._handle_unjoined_message(client_socket, state, message_type)
            return

        if message_type == "DISCONNECT":
            actions = self.game.handle(client_socket, message_type, message["payload"])
            self._deliver_actions(actions)
            self._close_connection(client_socket)
            return

        actions = self.game.handle(client_socket, message_type, message["payload"])
        self._deliver_actions(actions)

    def _handle_unjoined_message(self, client_socket, state, message_type):
        """Enforce CONNECT-before-play and complete the join flow for first-time clients."""
        if message_type != "CONNECT":
            self._queue_message(
                client_socket,
                "ERROR",
                {"code": "NOT_CONNECTED", "reason": "Send CONNECT before playing."},
            )
            return

        alias = getattr(state, "_pending_alias", None)
        if alias:
            if alias in self.live_aliases:
                if self.live_aliases[alias] is not client_socket:
                    self._queue_message(
                        client_socket,
                        "ERROR",
                        {"code": "ALREADY_CONNECTED", "reason": "That player alias/ID is already connected."},
                    )
                    state.close_after_write = True
                    self._update_events(client_socket)
                    return
            suspended = self.disconnected_players.get(alias)
            if suspended is not None and suspended["expires_at"] > time.monotonic():
                old_socket = suspended["socket"]
                del self.disconnected_players[alias]
                actions = self.game.reconnect(old_socket, client_socket)
                state.alias = alias
                state.joined = True
                self.live_aliases[alias] = client_socket
                self._deliver_actions(actions)
                print(f"[+] Player reconnected: {alias}")
                return

        actions = self.game.connect(client_socket)
        is_busy = any(
            action.message == "ERROR" and action.payload.get("code") == "BUSY"
            for action in actions
        )
        if not is_busy:
            state.joined = True
            state.alias = alias or f"player-{uuid.uuid4().hex}"
            self.live_aliases[state.alias] = client_socket
        self._deliver_actions(actions)
        if is_busy:
            state.close_after_write = True
            self._update_events(client_socket)

    def _deliver_actions(self, actions):
        """Send a list of game-generated actions to the appropriate sockets."""
        for action in actions:
            self._queue_message(action.recipient, action.message, action.payload)

    def _queue_message(self, client_socket, message_type, payload):
        """Encode a protocol message and buffer it for write-ready delivery."""
        state = self.clients.get(client_socket)
        if state is None or state.close_after_write:
            return
        try:
            frame = encode_message(message_type, payload)
        except ProtocolError as error:
            print(f"[!] Could not encode {message_type}: {error}")
            self._close_connection(client_socket)
            return

        if len(state.output) + len(frame) > MAX_PENDING_OUTPUT:
            state.output.clear()
            state.close_after_write = True
        else:
            state.output.extend(frame)
        self._update_events(client_socket)

    def _update_events(self, client_socket):
        """Refresh the selector interests for a socket based on current read/write state."""
        state = self.clients.get(client_socket)
        if state is None:
            return

        events = 0
        if not state.close_after_write:
            events |= selectors.EVENT_READ
        if state.output:
            events |= selectors.EVENT_WRITE
        if events == 0:
            self._close_connection(client_socket)
            return

        try:
            self.selector.modify(client_socket, events, state)
        except (KeyError, OSError):
            self._close_connection(client_socket)

    def _extract_alias(self, payload):
        """Get a stable player alias/ID from supported CONNECT payload forms."""
        for key in ("alias", "player_id", "id"):
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return None

    def _close_connection(self, client_socket, preserve=False):
        """Close a socket; preserve joined-player state for socket drops."""
        state = self.clients.pop(client_socket, None)
        if state is None:
            return

        try:
            self.selector.unregister(client_socket)
        except (KeyError, ValueError):
            pass
        try:
            client_socket.close()
        except OSError:
            pass

        print(f"[-] Client disconnected: {state.address}")
        if state.joined and preserve:
            alias = state.alias
            if alias:
                self.live_aliases.pop(alias, None)
                self.disconnected_players[alias] = {
                    "socket": client_socket,
                    "symbol": self.game.players.get(client_socket),
                    "expires_at": time.monotonic() + self.disconnect_grace_seconds,
                }
                for player_id in self.game.players:
                    if player_id is not client_socket:
                        self._queue_message(
                            player_id,
                            "ERROR",
                            {
                                "code": "TEMPORARILY_DISCONNECTED",
                                "reason": f"Player {alias} disconnected; reconnect within 60 seconds.",
                            },
                        )
                print(f"[!] Player temporarily disconnected: {alias}")
            return
        if state.joined:
            if state.alias:
                self.live_aliases.pop(state.alias, None)
                self.disconnected_players.pop(state.alias, None)
            self._deliver_actions(self.game.disconnect(client_socket))

    def _expire_disconnected(self):
        """Remove disconnected players after the reconnection grace period."""
        now = time.monotonic()
        for alias, session in list(self.disconnected_players.items()):
            if session["expires_at"] > now:
                continue

            del self.disconnected_players[alias]
            old_socket = session["socket"]
            self._deliver_actions(self.game.disconnect(old_socket))
            print(f"[!] Reconnection grace expired: {alias}")


def start_server(port):
    """Create a server instance for the specified port and start the event loop."""
    GameServer(port).run()


def main(argv=None):
    """Parse CLI arguments and start the server or print a startup error."""
    args = parse_args(argv)
    try:
        start_server(args.port)
    except OSError as error:
        print(f"Server error: {error}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())