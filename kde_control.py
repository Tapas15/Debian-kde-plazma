"""Minimal bridge: control the running debian-kde desktop via docker exec + X11 tools.

Usage:
  python kde_control.py screenshot out.png
  python kde_control.py click 100 200
  python kde_control.py type "hello"
  python kde_control.py key ctrl+l
  python kde_control.py exec "xdotool getactivewindow getwindowname"
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

CONTAINER = "debian-kde"
DISPLAY = ":1"


def dexec(cmd: list[str], capture: bool = False) -> subprocess.CompletedProcess:
    full = ["docker", "exec", "-e", f"DISPLAY={DISPLAY}", CONTAINER, *cmd]
    return subprocess.run(full, check=True, capture_output=capture, text=True)


def cmd_screenshot(args: argparse.Namespace) -> None:
    remote = "/tmp/kde_control_screenshot.png"
    dexec(["scrot", "-o", remote])
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["docker", "cp", f"{CONTAINER}:{remote}", str(out)], check=True)
    print(out.resolve())


def cmd_click(args: argparse.Namespace) -> None:
    dexec(["xdotool", "mousemove", str(args.x), str(args.y), "click", "1"])
    print(f"clicked {args.x},{args.y}")


def cmd_type(args: argparse.Namespace) -> None:
    dexec(["xdotool", "type", "--clearmodifiers", "--delay", "30", args.text])
    print("typed")


def cmd_key(args: argparse.Namespace) -> None:
    dexec(["xdotool", "key", "--clearmodifiers", args.keys])
    print(f"key {args.keys}")


def cmd_exec(args: argparse.Namespace) -> None:
    p = dexec(["sh", "-lc", args.command], capture=True)
    sys.stdout.write(p.stdout)
    if p.stderr:
        sys.stderr.write(p.stderr)


def main() -> int:
    parser = argparse.ArgumentParser(description="Control debian-kde desktop")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("screenshot")
    p.add_argument("out")
    p.set_defaults(fn=cmd_screenshot)

    p = sub.add_parser("click")
    p.add_argument("x", type=int)
    p.add_argument("y", type=int)
    p.set_defaults(fn=cmd_click)

    p = sub.add_parser("type")
    p.add_argument("text")
    p.set_defaults(fn=cmd_type)

    p = sub.add_parser("key")
    p.add_argument("keys")
    p.set_defaults(fn=cmd_key)

    p = sub.add_parser("exec")
    p.add_argument("command")
    p.set_defaults(fn=cmd_exec)

    args = parser.parse_args()
    args.fn(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
