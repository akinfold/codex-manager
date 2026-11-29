#!/usr/bin/python3 -I
import argparse
import base64
import json
import socket
import sys


SOCKET_PATH = "/run/codex-manager-environments.sock"
REQUEST_LIMIT = 8192
OUTPUT_LIMIT = 256 * 1024
REPLY_LIMIT = 2 * OUTPUT_LIMIT


def main():
    parser = argparse.ArgumentParser(description="Manage this project's temporary Linux VM.")
    actions = parser.add_subparsers(dest="action", required=True)
    for name in ("create", "status", "delete"):
        actions.add_parser(name)
    ssh = actions.add_parser("ssh", help="Run a noninteractive command on the VM.")
    ssh.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    command = getattr(args, "command", [])
    if command[:1] == ["--"]:
        command = command[1:]
    if args.action == "ssh" and not command:
        parser.error("supply a command after 'ssh --'")
    request = json.dumps({"action": args.action, "command": command}).encode("ascii") + b"\n"
    if len(request) > REQUEST_LIMIT:
        parser.error("the command is too long")
    try:
        with socket.socket(socket.AF_UNIX) as connection:
            connection.settimeout(75)
            connection.connect(SOCKET_PATH)
            connection.sendall(request)
            with connection.makefile("rb") as incoming:
                reply = json.loads(incoming.readline(REPLY_LIMIT + 1))
        if "error" in reply:
            print(reply["error"], file=sys.stderr)
            return 1
        if args.action == "ssh":
            sys.stdout.buffer.write(base64.b64decode(reply["stdout"], validate=True))
            sys.stderr.buffer.write(base64.b64decode(reply["stderr"], validate=True))
            return reply["status"]
        print(json.dumps(reply, indent=2))
        return 0
    except (OSError, ValueError, KeyError, TypeError):
        print("The project VM service is unavailable.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
