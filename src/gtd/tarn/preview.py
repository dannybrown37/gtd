"""What fzf runs to fill its preview pane: ask the gtd that started it."""

import socket
import sys


def main() -> None:
    _, socket_path, header = sys.argv
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as ask:
        ask.connect(socket_path)
        ask.sendall(header.encode())
        ask.shutdown(socket.SHUT_WR)
        with ask.makefile(encoding='utf-8') as answer:
            print(answer.read())


if __name__ == '__main__':
    main()
