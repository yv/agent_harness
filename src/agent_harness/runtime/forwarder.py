"""Runs inside `bwrap`, where a command has a loopback of its own and does not reach the gateway:

    python -I -S forwarder.py SOCKET PORT COMMAND...

Listens on PORT of that loopback, passes each connection on to the Unix socket of the gateway, and
becomes COMMAND. It decides nothing: what a connection may do is up to the gateway, and the socket
is only in the sandbox of the command that it was made for. Only the standard library, since `-S`
leaves out all other packages, and starts faster.
"""

import os
import socket
import sys
import threading

_CHUNK = 64 * 1024


def _pump(source: socket.socket, target: socket.socket) -> None:
    try:
        while data := source.recv(_CHUNK):
            target.sendall(data)
        # One side has said everything, and may still wait for the rest of the answer.
        target.shutdown(socket.SHUT_WR)
    except OSError:
        for end in (source, target):
            try:
                end.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


def _pass_on(client: socket.socket, path: str) -> None:
    with client, socket.socket(socket.AF_UNIX) as gateway:
        try:
            gateway.connect(path)
        except OSError:
            return
        back = threading.Thread(target=_pump, args=(gateway, client), daemon=True)
        back.start()
        _pump(client, gateway)
        back.join()


def _serve(listener: socket.socket, path: str) -> None:
    while True:
        try:
            client, _ = listener.accept()
        except OSError:
            continue
        threading.Thread(target=_pass_on, args=(client, path), daemon=True).start()


def main(path: str, port: str, *command: str) -> None:
    # Before the command starts, so that it never comes too early.
    listener = socket.create_server(("127.0.0.1", int(port)), backlog=128)
    directory, name = os.path.split(path)
    child = os.fork()
    if not child:
        # Twice, so that the command does not find a child that it has not started. The first
        # process of the sandbox takes it over, and it ends with the sandbox.
        if os.fork():
            os._exit(0)
        os.setsid()
        nothing = os.open(os.devnull, os.O_RDWR)
        for number in range(3):
            os.dup2(nothing, number)
        # The path of a socket can only have 107 bytes.
        os.chdir(directory)
        _serve(listener, name)
    os.waitpid(child, 0)
    listener.close()
    os.execv(command[0], command)


if __name__ == "__main__":
    main(*sys.argv[1:])
