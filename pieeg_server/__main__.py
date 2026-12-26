"""
Entry point: python -m pieeg_server

Wires up hardware → acquisition thread → WebSocket server.
One command to start streaming EEG data on the local network.
"""

import argparse
import asyncio
import logging
import signal
import socket
import sys

from . import __version__


def _check_update():
    """Check PyPI for a newer version and print a notice if available."""
    try:
        from urllib.request import urlopen
        import json
        url = "https://pypi.org/pypi/pieeg-server/json"
        with urlopen(url, timeout=3) as resp:
            latest = json.loads(resp.read())["info"]["version"]
        if latest != __version__:
            from rich.console import Console
            from rich.panel import Panel
            Console().print(Panel(
                f"[bold]{__version__}[/bold] → [bold green]{latest}[/bold green]\n"
                f"Run: [cyan]pip install --upgrade pieeg-server[/cyan]",
                title="[yellow]Update available[/yellow]",
                border_style="yellow",
                padding=(1, 2),
            ))
    except Exception:
        pass  # no network / not published yet — silently skip


def _check_dependencies():
    missing = []
    for mod in ("websockets", "scipy"):
        try:
            __import__(mod)
        except ImportError:
            missing.append(mod)
    if missing:
        print(
            f"\n  ERROR: Missing dependencies: {', '.join(missing)}\n\n"
            f"  You are using: {sys.executable}\n\n"
            f"  Run the setup script first:\n"
            f"    cd PiEEG-server && ./setup.sh\n\n"
            f"  Or activate the virtual environment:\n"
            f"    source .venv/bin/activate\n"
            f"    pieeg-server\n\n"
            f"  For testing without a Raspberry Pi:\n"
            f"    pieeg-server --mock\n",
            file=sys.stderr,
        )
        sys.exit(1)


def _is_doctor_command():
    """Check if the user is running 'pieeg-server doctor/record/monitor/studio' before loading deps."""
    return len(sys.argv) >= 2 and sys.argv[1] in ("doctor", "record", "monitor", "studio")


# Only check heavy dependencies if not running doctor
if not _is_doctor_command():
    _check_dependencies()
    from .acquisition import AcquisitionLoop
    from .auth import AuthManager
    from .server import PiEEGServer, DEFAULT_HOST, DEFAULT_PORT
    from .dashboard import DashboardServer, DEFAULT_DASHBOARD_PORT


def parse_args():
    p = argparse.ArgumentParser(
        prog="pieeg-server",
        description="PiEEG local streaming server",
    )

    # Shared device flag (top-level, inherited by subcommands)
    device_kwargs = dict(
        type=str,
        choices=["pieeg8", "pieeg16", "pieeg24", "jneeg", "ironbci8", "ironbci32"],
        default="pieeg16",
        help=(
            "Hardware profile: pieeg8/16/24 (SPI), jneeg (SPI, Jetson Nano 8-ch), "
            "ironbci8 (BLE), ironbci32 (USB serial) - default: pieeg16"
        ),
    )
    profile_kwargs = dict(
        type=str,
        choices=["auto", "pi4", "pi5", "jetson-nano"],
        default="auto",
        help="Board hardware profile (default: auto-detect from /proc/device-tree)",
    )
    def _add_ble_args(parser):
        """Add BLE arguments to a parser (IronBCI / EAREEG compatible)."""
        parser.add_argument(
            "--ble-name", default="EAREEG",
            help="BLE advertised device name (default: 'EAREEG')",
        )
        parser.add_argument(
            "--ble-address", default=None,
            help="BLE MAC address to connect directly (skip scan)",
        )

    def _add_serial_args(parser):
        """Add serial-port arguments (IronBCI-32 / FreeEEG32 compatible)."""
        parser.add_argument(
            "--serial-port", default=None, metavar="PORT",
            help="Serial device for ironbci32 (e.g. COM3, /dev/ttyACM0)",
        )

    sub = p.add_subparsers(dest="command")

    # --- doctor subcommand ---
    doc = sub.add_parser(
        "doctor",
        help="Diagnose hardware, software, and configuration",
    )
    doc.add_argument(
        "--quiet", "-q", action="store_true",
        help="Only return exit code (0=ok, 1=warnings, 2=errors)",
    )
    doc.add_argument(
        "--hardware", action="store_true",
        help="Run live ADS1299 SPI/ADC self-test (stop pieeg-server first, no electrodes)",
    )
    doc.add_argument(
        "--device",
        choices=["pieeg8", "pieeg16", "pieeg24", "jneeg"],
        default="pieeg16",
        help="Shield model for --hardware self-test (default: pieeg16)",
    )
    doc.add_argument(
        "--gpio-chip", default=None,
        help="GPIO chip device path for --hardware (default: auto-detect)",
    )
    doc.add_argument(
        "--spi-speed", type=int, default=None, metavar="HZ",
        help="SPI clock speed in Hz for --hardware",
    )
    doc.add_argument("--profile", **profile_kwargs)

    # --- record subcommand ---
    rec = sub.add_parser(
        "record",
        help="Record EEG data to CSV (without starting the WebSocket server)",
    )
    rec.add_argument(
        "output", help="Output CSV file path",
    )
    rec.add_argument(
        "--device", **device_kwargs,
    )
    rec.add_argument(
        "--duration", type=float, default=None,
        help="Recording duration in seconds (default: until Ctrl-C)",
    )
    rec.add_argument(
        "--mock", action="store_true",
        help="Use synthetic EEG data (no hardware needed)",
    )
    rec.add_argument(
        "--gpio-chip", default=None,
        help="GPIO chip device path (default: auto from profile, e.g. "
             "'/dev/gpiochip4' on Pi 5, '/dev/gpiochip0' on Jetson Nano)",
    )
    rec.add_argument(
        "--native", action="store_true",
        help="Use the native pieeg-core acquisition loop (recommended for high "
             "sample rates like 2000 SPS; requires pieeg-core built with the "
             "'hardware' feature)",
    )
    rec.add_argument(
        "--sample-rate", type=int, default=None, metavar="SPS",
        help="ADC output data rate in SPS for native acquisition "
             "(250/500/1000/2000/4000; default: device native rate)",
    )
    rec.add_argument("--profile", **profile_kwargs)
    _add_ble_args(rec)
    _add_serial_args(rec)
    rec.add_argument(
        "--verbose", "-v", action="store_true",
        help="Enable debug logging",
    )

    # --- monitor subcommand ---
    mon = sub.add_parser(
        "monitor",
        help="Live terminal monitor (requires 'rich')",
    )
    mon.add_argument(
        "--mock", action="store_true",
        help="Use synthetic EEG data (no hardware needed)",
    )
    mon.add_argument(
        "--device", **device_kwargs,
    )
    mon.add_argument(
        "--gpio-chip", default=None,
        help="GPIO chip device path (default: auto from profile, e.g. "
             "'/dev/gpiochip4' on Pi 5, '/dev/gpiochip0' on Jetson Nano)",
    )
    mon.add_argument("--profile", **profile_kwargs)
    _add_ble_args(mon)
    _add_serial_args(mon)
    mon.add_argument(
        "--verbose", "-v", action="store_true",
        help="Enable debug logging",
    )

    # --- studio subcommand ---
    stu = sub.add_parser(
        "studio",
        help="Offline EEG analysis suite powered by MNE-Python (requires 'pieeg-server[studio]')",
    )
    stu.add_argument(
        "files", nargs="*",
        help="Recordings to preload (CSV / XLSX / EDF / FIF …)",
    )
    stu.add_argument(
        "--host", default="127.0.0.1",
        help="Bind address (use 0.0.0.0 to share on your LAN)",
    )
    stu.add_argument(
        "--port", type=int, default=1618,
        help="HTTP port (default: 1618, next to dashboard 1617)",
    )
    stu.add_argument(
        "--sfreq", type=float, default=None,
        help="Force sampling rate for preloaded files",
    )
    stu.add_argument(
        "--no-browser", action="store_true",
        help="Don't open a browser window",
    )

    # --- server options (default command) ---
    p.add_argument(
        "--device", **device_kwargs,
    )
    p.add_argument(
        "--host", default="0.0.0.0",
        help="Bind address (default: 0.0.0.0 = all interfaces)",
    )
    p.add_argument(
        "--port", type=int, default=1616,
        help="WebSocket port (default: 1616)",
    )
    p.add_argument(
        "--dashboard-port", type=int, default=1617,
        help="Dashboard HTTP port (default: 1617)",
    )
    p.add_argument(
        "--no-dashboard", action="store_true",
        help="Disable the web dashboard",
    )
    p.add_argument(
        "--gpio-chip", default=None,
        help="GPIO chip device path (default: auto from profile, e.g. "
             "'/dev/gpiochip4' on Pi 5, '/dev/gpiochip0' on Jetson Nano)",
    )
    p.add_argument(
        "--native", action="store_true",
        help="Use the native pieeg-core acquisition loop (requires pieeg-core "
             "built with the 'hardware' feature)",
    )
    p.add_argument(
        "--sample-rate", type=int, default=None, metavar="SPS",
        help="ADC output data rate in SPS for native acquisition "
             "(250/500/1000/2000/4000; default: device native rate)",
    )
    p.add_argument("--profile", **profile_kwargs)
    p.add_argument(
        "--filter", action="store_true",
        help="Enable 1–40 Hz bandpass filter on server side",
    )
    p.add_argument(
        "--lowcut", type=float, default=1.0,
        help="Bandpass low cutoff in Hz (default: 1.0)",
    )
    p.add_argument(
        "--highcut", type=float, default=40.0,
        help="Bandpass high cutoff in Hz (default: 40.0)",
    )
    p.add_argument(
        "--verbose", "-v", action="store_true",
        help="Enable debug logging",
    )
    p.add_argument(
        "--auth", action="store_true",
        help="Enable authentication (requires 6-digit access code)",
    )
    p.add_argument(
        "--mock", action="store_true",
        help="Use synthetic EEG data (no hardware needed, for testing)",
    )
    p.add_argument(
        "--no-webhooks", action="store_true",
        help="Disable the webhook engine",
    )
    p.add_argument(
        "--record", metavar="FILE",
        help="Record EEG data to CSV while streaming",
    )
    p.add_argument(
        "--record-duration", type=float, default=None,
        help="Stop recording after N seconds (default: until stopped)",
    )
    p.add_argument(
        "--monitor", action="store_true",
        help="Show live terminal monitor (requires 'rich')",
    )
    _add_ble_args(p)
    _add_serial_args(p)
    p.add_argument(
        "--osc", action="store_true",
        help="Enable VRChat OSC bridge on startup (sends EEG band powers via UDP)",
    )
    p.add_argument(
        "--osc-host", default="127.0.0.1", metavar="HOST",
        help="VRChat OSC host (default: 127.0.0.1)",
    )
    p.add_argument(
        "--osc-port", type=int, default=9000, metavar="PORT",
        help="VRChat OSC UDP port (default: 9000)",
    )
    p.add_argument(
        "--osc-mode", default="both", choices=["chatbox", "parameters", "both"],
        help="OSC output mode: chatbox text, avatar parameters, or both (default: both)",
    )
    p.add_argument(
        "--osc-interval", type=float, default=0.25, metavar="SEC",
        help="Seconds between OSC sends (default: 0.25 = 4 Hz)",
    )
    p.add_argument(
        "--osc-regions-setup", action="store_true",
        help="Interactive setup wizard for OSC/LSL channel regions (creates ~/.pieeg/lsl_groups.json)",
    )
    p.add_argument(
        "--lsl", action="store_true",
        help="Enable Lab Streaming Layer outlet on startup (pushes EEG samples via LSL)",
    )
    p.add_argument(
        "--lsl-name", default="PiEEG", metavar="NAME",
        help="LSL stream name (default: PiEEG)",
    )
    p.add_argument(
        "--studio", action="store_true",
        help="Also start PiEEG Studio (offline MNE analysis UI) in a background process",
    )
    p.add_argument(
        "--studio-port", type=int, default=1618,
        help="PiEEG Studio HTTP port when started with --studio (default: 1618)",
    )
    return p.parse_args()


def _is_ble_device(device: str) -> bool:
    """Check if the selected device uses BLE transport (IronBCI 8-ch)."""
    return device == "ironbci8"


def _is_serial_device(device: str) -> bool:
    """Check if the selected device uses USB-serial transport (IronBCI-32)."""
    return device == "ironbci32"


def _num_channels_from_device(device: str) -> int:
    """Map --device flag to channel count."""
    if device == "ironbci32":
        return 32
    if device == "pieeg24":
        return 24
    if device in ("pieeg8", "jneeg", "ironbci8"):
        return 8
    return 16  # pieeg16 default


def _sample_rate_from_device(device: str) -> int:
    """Map --device flag to native sample rate (Hz)."""
    if device == "ironbci32":
        return 500  # firmware-fixed AD7771 rate
    return 250  # PiEEG-8 / PiEEG-16 / PiEEG-24 / JNEEG / IronBCI-8


def _device_label(device: str) -> str:
    """Human-readable label from --device flag, e.g. 'IronBCI-32' or 'PiEEG-16'."""
    if device == "jneeg":
        return "JNEEG"
    num_ch = _num_channels_from_device(device)
    if device.startswith("ironbci"):
        return f"IronBCI-{num_ch}"
    return f"PiEEG-{num_ch}"


def _setup_rich_logging(verbose=False, default_level=logging.INFO):
    """Configure Rich-enhanced logging. Returns the Console instance."""
    from rich.console import Console
    from rich.logging import RichHandler

    console = Console()
    logging.basicConfig(
        level=logging.DEBUG if verbose else default_level,
        format="%(message)s",
        datefmt="[%X]",
        handlers=[RichHandler(
            console=console,
            rich_tracebacks=True,
            show_path=False,
        )],
    )
    logging.getLogger("websockets").setLevel(logging.WARNING)
    return console


_LOGO = r"""[bold cyan]
    ████  █  ████ ████  █████
    █  █     █    █     █
    ████  █  ███  ███   █  ██
    █     █  █    █     █   █
    █     █  ████ ████  █████[/bold cyan]
                [dim]s e r v e r[/dim]"""


def _print_startup_panel(console, args, device_label, num_ch, local_ip, hostname):
    """Print a rich panel with server info and endpoints."""
    from rich.panel import Panel
    from rich.table import Table
    from rich.text import Text

    console.print(_LOGO, highlight=False)

    table = Table(show_header=False, box=None, padding=(0, 1), expand=True)
    table.add_column("label", style="dim", width=12, no_wrap=True)
    table.add_column("value")

    mode = "[yellow]MOCK[/yellow]" if args.mock else "[green]LIVE[/green]"
    sr = _sample_rate_from_device(getattr(args, "device", "pieeg16"))
    table.add_row("Mode", f"{mode} · {num_ch} channels · {sr} Hz")
    if args.filter:
        table.add_row("Filter", f"{args.lowcut}–{args.highcut} Hz bandpass")

    from . import _native
    if _native.HAS_NATIVE:
        table.add_row("Engine", f"[green]pieeg-core {_native.NATIVE_VERSION}[/green] [dim](native)[/dim]")
    else:
        table.add_row("Engine", "python [dim](pip install pieeg-server[fast] for native)[/dim]")

    table.add_row("", "")
    table.add_row("WebSocket", f"[bold]ws://localhost:{args.port}[/bold]")
    if local_ip not in ("127.0.0.1", "localhost"):
        table.add_row("", f"ws://{local_ip}:{args.port}  [dim](LAN)[/dim]")
    table.add_row("", f"ws://{hostname}.local:{args.port}  [dim](mDNS)[/dim]")
    if not args.no_dashboard:
        table.add_row("Dashboard", f"[bold]http://localhost:{args.dashboard_port}[/bold]")
        if local_ip not in ("127.0.0.1", "localhost"):
            table.add_row("", f"http://{local_ip}:{args.dashboard_port}  [dim](LAN)[/dim]")
        table.add_row("", f"http://{hostname}.local:{args.dashboard_port}  [dim](mDNS)[/dim]")
    if getattr(args, "studio", False):
        studio_port = getattr(args, "studio_port", 1618)
        table.add_row("Studio", f"[bold]http://localhost:{studio_port}[/bold]")
        if local_ip not in ("127.0.0.1", "localhost") and args.host in ("0.0.0.0", "::"):
            table.add_row("", f"http://{local_ip}:{studio_port}  [dim](LAN)[/dim]")

    features = []
    if not getattr(args, 'no_webhooks', False):
        features.append("webhooks")
    if getattr(args, 'osc', False):
        features.append("osc")
    if getattr(args, 'lsl', False):
        features.append("lsl")
    if getattr(args, 'studio', False):
        features.append("studio")
    if args.record:
        features.append(f"rec → {args.record}")
    if args.monitor:
        features.append("monitor")
    if args.auth:
        features.append("auth")
    if features:
        table.add_row("", "")
        table.add_row("Features", " · ".join(features))

    console.print()
    console.print(Panel(
        table,
        title=f"[bold cyan]🧠 {device_label}[/bold cyan] [dim]v{__version__}[/dim]",
        border_style="cyan",
        padding=(1, 2),
    ))
    console.print()


def _make_hardware(args, logger, open_device: bool = True):
    """Create the hardware backend (real, BLE, or mock).

    When ``open_device`` is False the device is created but not opened — used
    by native acquisition, which owns the SPI buses and GPIO lines itself.
    """
    device = getattr(args, "device", "pieeg16")
    num_ch = _num_channels_from_device(device)
    if args.mock:
        from .mock import MockHardware
        sr = _sample_rate_from_device(device)
        logger.info("Starting in MOCK mode (%d-channel synthetic EEG @ %d Hz)",
                    num_ch, sr)
        hw = MockHardware(num_channels=num_ch, sample_rate=sr)
    elif _is_ble_device(device):
        from .ironbci import IronBCIHardware, scan_ble_devices
        ble_name = getattr(args, "ble_name", "EAREEG")
        ble_addr = getattr(args, "ble_address", None)

        # Interactive scan if no address provided
        if not ble_addr:
            ble_addr = _ble_interactive_scan(ble_name, logger)

        logger.info(
            "Initializing IronBCI-%d (BLE name=%s, address=%s)...",
            num_ch, ble_name, ble_addr or "auto-scan",
        )
        hw = IronBCIHardware(
            ble_name=ble_name, ble_address=ble_addr, num_channels=num_ch,
        )
    elif _is_serial_device(device):
        from .ironbci_32 import IronBCI32Hardware
        port = getattr(args, "serial_port", None)
        if not port:
            print(
                "\n  ERROR: --serial-port is required for ironbci32 "
                "(e.g. --serial-port COM3 or /dev/ttyACM0)\n",
                file=sys.stderr,
            )
            sys.exit(1)
        logger.info("Initializing IronBCI-32 (serial port=%s)...", port)
        hw = IronBCI32Hardware(serial_port=port, num_channels=num_ch)
    else:
        from .hardware import PiEEGHardware
        profile_name = getattr(args, "profile", "auto")
        # The JNEEG board is a single ADS1299 on a Jetson Nano host; when the
        # user hasn't forced a profile, select the Jetson one for them.
        if device == "jneeg" and profile_name == "auto":
            profile_name = "jetson-nano"
        hw = PiEEGHardware(
            gpio_chip=args.gpio_chip,
            num_channels=num_ch,
            profile=profile_name,
        )
        logger.info("Initializing %s hardware (GPIO chip: %s, profile: %s)...",
                    _device_label(device), hw.gpio_chip, profile_name)
    if not open_device:
        # Native acquisition owns the SPI/GPIO devices; don't open here.
        return hw
    hw.open()
    if not args.mock and not _is_ble_device(device) and not _is_serial_device(device):
        logger.info("Hardware initialized - ADCs configured, LEDs should be ON")
    return hw


def _ble_interactive_scan(ble_name: str, logger) -> str | None:
    """Scan for BLE devices and let the user pick one interactively.

    Returns the selected BLE address, or None to fall back to name-based scan.
    """
    import asyncio as _aio
    from .ironbci import scan_ble_devices

    print(f"\n  Scanning for BLE devices (8 s) ...")
    try:
        devices = _aio.run(scan_ble_devices(timeout=8.0))
    except Exception as e:
        logger.warning("BLE scan failed: %s — falling back to name scan", e)
        return None

    if not devices:
        print("  No BLE devices found. Will try connecting by name...\n")
        return None

    # Highlight matching devices
    matches = [d for d in devices if d["name"] == ble_name]
    others = [d for d in devices if d["name"] != ble_name]

    print(f"\n  Found {len(devices)} BLE device(s):\n")
    print(f"  {'#':<4} {'Name':<24} {'Address':<20} {'RSSI'}")
    print(f"  {'—'*4} {'—'*24} {'—'*20} {'—'*6}")

    idx = 1
    for d in matches + others:
        rssi_str = f"{d['rssi']} dBm" if d["rssi"] is not None else "?"
        marker = " ◀ match" if d["name"] == ble_name else ""
        print(f"  {idx:<4} {d['name']:<24} {d['address']:<20} {rssi_str}{marker}")
        idx += 1

    # Auto-connect if exactly one matching device
    ordered = matches + others
    if len(matches) == 1:
        addr = matches[0]["address"]
        print(f"\n  Auto-selecting '{matches[0]['name']}' ({addr})\n")
        return addr

    # Prompt user to pick
    print()
    while True:
        try:
            choice = input("  Select device # (or Enter to scan by name): ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return None
        if not choice:
            return None
        try:
            num = int(choice)
            if 1 <= num <= len(ordered):
                selected = ordered[num - 1]
                print(f"  → Connecting to '{selected['name']}' ({selected['address']})\n")
                return selected["address"]
        except ValueError:
            pass
        print(f"  Invalid choice. Enter 1-{len(ordered)} or press Enter to skip.")


def _ensure_studio_importable():
    """Ensure pieeg_studio can be imported even from an older editable install."""
    from pathlib import Path
    repo_root = str(Path(__file__).resolve().parent.parent)
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)


def main():
    args = parse_args()
    _check_update()

    # --- OSC/LSL Regions Setup (interactive wizard) ---
    if getattr(args, 'osc_regions_setup', False):
        from . import profiles
        device = getattr(args, 'device', 'pieeg16')
        num_channels = _num_channels_from_device(device)
        profiles.setup_regions_interactive(num_channels)
        # If user also passed --osc or --lsl, continue to server startup
        # Otherwise, exit after setup
        if not getattr(args, 'osc', False) and not getattr(args, 'lsl', False):
            return

    # --- Doctor subcommand (no heavy deps needed) ---
    if args.command == "doctor":
        from .doctor import run_doctor
        sys.exit(run_doctor(
            quiet=args.quiet,
            hardware=args.hardware,
            device=args.device,
            gpio_chip=args.gpio_chip,
            spi_speed_hz=args.spi_speed,
            profile=args.profile,
        ))

    # --- Studio subcommand (standalone offline analysis suite) ---
    if args.command == "studio":
        _ensure_studio_importable()
        from pieeg_studio.__main__ import main as studio_main
        studio_argv = list(args.files) + ["--host", args.host, "--port", str(args.port)]
        if args.sfreq is not None:
            studio_argv += ["--sfreq", str(args.sfreq)]
        if args.no_browser:
            studio_argv.append("--no-browser")
        studio_main(studio_argv)
        return

    # --- Record subcommand (standalone) ---
    if args.command == "record":
        _check_dependencies()
        from .acquisition import AcquisitionLoop
        from .recorder import Recorder

        _setup_rich_logging(verbose=args.verbose)
        logger = logging.getLogger("pieeg")

        # Native acquisition and subprocess SPI acquisition own the SPI/GPIO
        # devices in their own thread/process, so create hw without opening it here.
        _device = getattr(args, "device", "pieeg16")
        native = bool(getattr(args, "native", False)) and not args.mock
        use_proc = (
            not args.mock
            and not native
            and not _is_ble_device(_device)
            and not _is_serial_device(_device)
        )
        hw = _make_hardware(args, logger, open_device=not (native or use_proc))
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        acq = AcquisitionLoop(hw, loop, mock=args.mock,
                              ble=_is_ble_device(_device),
                              serial=_is_serial_device(_device),
                              native=native,
                              process=use_proc,
                              sample_rate=getattr(args, "sample_rate", None),
                              gpio_chip=getattr(hw, "gpio_chip", None)
                              or args.gpio_chip or "/dev/gpiochip4")
        acq.start()
        recorder = Recorder(acq, output=args.output, duration=args.duration,
                            num_channels=acq.num_channels)

        def _rec_shutdown(*_):
            logger.info("Stopping recording...")
            acq.stop()
            hw.close()
            loop.stop()
            sys.exit(0)

        signal.signal(signal.SIGINT, _rec_shutdown)
        signal.signal(signal.SIGTERM, _rec_shutdown)
        loop.run_until_complete(recorder.run())
        acq.stop()
        if native and acq.native_dropped:
            logger.warning(
                "Native acquisition dropped %d frames during recording "
                "(consumer back-pressure)", acq.native_dropped,
            )
        hw.close()
        return

    # --- Monitor subcommand (standalone) ---
    if args.command == "monitor":
        _check_dependencies()
        from .acquisition import AcquisitionLoop
        from .monitor import TerminalMonitor

        _setup_rich_logging(verbose=args.verbose, default_level=logging.WARNING)
        logger = logging.getLogger("pieeg")

        _device = getattr(args, "device", "pieeg16")
        use_proc = (
            not args.mock
            and not _is_ble_device(_device)
            and not _is_serial_device(_device)
        )
        hw = _make_hardware(args, logger, open_device=not use_proc)
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        acq = AcquisitionLoop(hw, loop, mock=args.mock,
                              ble=_is_ble_device(_device),
                              serial=_is_serial_device(_device),
                              process=use_proc,
                              gpio_chip=getattr(hw, "gpio_chip", None)
                              or args.gpio_chip or "/dev/gpiochip4")
        acq.start()
        monitor = TerminalMonitor(acq, num_channels=acq.num_channels)

        def _mon_shutdown(*_):
            acq.stop()
            hw.close()
            loop.stop()
            sys.exit(0)

        signal.signal(signal.SIGINT, _mon_shutdown)
        signal.signal(signal.SIGTERM, _mon_shutdown)
        loop.run_until_complete(monitor.run())
        acq.stop()
        hw.close()
        return

    # --- Serve (default) subcommand ---
    _check_dependencies()
    if getattr(args, "studio", False):
        _ensure_studio_importable()
        from pieeg_studio.__main__ import _check_studio_dependencies
        _check_studio_dependencies()
    from .acquisition import AcquisitionLoop
    from .auth import AuthManager
    from .server import PiEEGServer, DEFAULT_HOST, DEFAULT_PORT
    from .dashboard import DashboardServer, DEFAULT_DASHBOARD_PORT

    console = _setup_rich_logging(verbose=args.verbose)
    logger = logging.getLogger("pieeg")

    # --- DSP engine banner (native accelerator, if installed) ---
    from . import _native
    if _native.HAS_NATIVE:
        logger.info("DSP engine: pieeg-core %s (native)", _native.NATIVE_VERSION)
    else:
        logger.info(
            "DSP engine: python (install 'pieeg-server[fast]' for the "
            "native accelerator)"
        )

    # --- Hardware ---
    _device = getattr(args, "device", "pieeg16")
    native = bool(getattr(args, "native", False)) and not args.mock
    use_proc = (
        not args.mock
        and not native
        and not _is_ble_device(_device)
        and not _is_serial_device(_device)
    )
    hw = _make_hardware(args, logger, open_device=not (native or use_proc))

    # --- Auth ---
    auth = AuthManager() if args.auth else None
    if args.auth:
        logger.info("Authentication ENABLED (--auth flag used)")

    # --- Acquisition ---
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    acq = AcquisitionLoop(hw, loop, mock=args.mock,
                           ble=_is_ble_device(_device),
                           serial=_is_serial_device(_device),
                           native=native,
                           process=use_proc,
                           sample_rate=getattr(args, "sample_rate", None),
                           gpio_chip=getattr(hw, "gpio_chip", None)
                           or args.gpio_chip or "/dev/gpiochip4")
    acq.start()
    num_ch = acq.num_channels
    device_label = _device_label(getattr(args, "device", "pieeg16"))
    logger.info("Acquisition started (250 Hz, %d channels%s)",
                num_ch, " - MOCK" if args.mock else "")

    # --- Server ---
    server = PiEEGServer(acq, host=args.host, port=args.port, auth=auth,
                         num_channels=num_ch)

    # Load LSL channel groups from config file
    from . import profiles
    server._lsl_groups = profiles.load_lsl_groups()
    if server._lsl_groups:
        logger.info("Loaded %d LSL channel groups from config", len(server._lsl_groups))

    if args.filter:
        server.enable_filter(args.lowcut, args.highcut)
        logger.info("Server-side filter: %.1f-%.1f Hz", args.lowcut, args.highcut)

    # --- Webhooks ---
    if not getattr(args, 'no_webhooks', False):
        server.enable_webhooks()

    # --- VRChat OSC bridge (optional, auto-starts with --osc) ---
    if getattr(args, 'osc', False):
        from .osc_vrchat import OSCConfig, VRChatOSCBridge  # noqa: F401
        # Load channel groups from config file (same as LSL groups)
        osc_groups = server._lsl_groups if server._lsl_groups else None
        osc_cfg = OSCConfig(
            host=args.osc_host,
            port=args.osc_port,
            mode=args.osc_mode,
            interval=args.osc_interval,
            groups=osc_groups,
        )
        server.enable_osc(osc_cfg)
        if osc_groups:
            logger.info(
                "VRChat OSC bridge configured: %s:%d  mode=%s  interval=%.2fs  regions=%d",
                args.osc_host, args.osc_port, args.osc_mode, args.osc_interval, len(osc_groups),
            )
        else:
            logger.info(
                "VRChat OSC bridge configured: %s:%d  mode=%s  interval=%.2fs",
                args.osc_host, args.osc_port, args.osc_mode, args.osc_interval,
            )

    # --- LSL outlet (optional, auto-starts with --lsl) ---
    if getattr(args, 'lsl', False):
        from .lsl import LSLConfig
        try:
            import pylsl as _pylsl  # noqa: F401 – verify availability early
        except ImportError:
            logger.error(
                "--lsl flag requires pylsl, which is not installed. "
                "Install it with:  pip install pieeg-server[lsl]"
            )
            raise SystemExit(1)
        lsl_cfg = LSLConfig(stream_name=args.lsl_name)
        server.enable_lsl(lsl_cfg)
        logger.info("LSL outlet configured: stream=%s", args.lsl_name)

    # --- Dashboard ---
    dashboard = None
    if not args.no_dashboard:
        dashboard = DashboardServer(
            host=args.host,
            port=args.dashboard_port,
            auth=auth,
            get_spectrum=server.spectrum_cache,
            studio_port=getattr(args, "studio_port", 1618),
        )
        dashboard.start()

    # --- Studio (optional, separate child process so DSP/SPI is never blocked) ---
    studio_proc = None
    if getattr(args, "studio", False):
        import os as _os
        import subprocess as _subproc
        from pathlib import Path as _Path
        studio_port = getattr(args, "studio_port", 1618)
        studio_cmd = [
            sys.executable, "-m", "pieeg_studio",
            "--host", args.host,
            "--port", str(studio_port),
            "--no-browser",
        ]
        env = _os.environ.copy()
        repo_root = str(_Path(__file__).resolve().parent.parent)
        env["PYTHONPATH"] = repo_root + (_os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        studio_proc = _subproc.Popen(studio_cmd, env=env)
        logger.info("PiEEG Studio running at http://localhost:%d (PID %d)", studio_port, studio_proc.pid)

    # --- Recorder (optional, alongside server) ---
    recorder = None
    recorder_task = None
    if args.record:
        from .recorder import Recorder
        recorder = Recorder(acq, output=args.record, duration=args.record_duration,
                            num_channels=num_ch)
        logger.info("Recording to %s%s",
                    args.record,
                    f" for {args.record_duration}s" if args.record_duration else "")

    # --- Terminal monitor (optional, alongside server) ---
    monitor = None
    monitor_task = None
    if args.monitor:
        from .monitor import TerminalMonitor
        monitor = TerminalMonitor(acq, num_channels=num_ch,
                                  device_label=device_label)

    # --- Graceful shutdown ---
    shutdown_event = None
    
    def shutdown(*_):
        nonlocal shutdown_event
        logger.info("Shutting down...")
        # Safely trigger cleanup through the event loop
        def _cleanup():
            # Cancel running tasks
            for task in asyncio.all_tasks(loop):
                task.cancel()
            # Stop acquisition
            try:
                if studio_proc and studio_proc.poll() is None:
                    studio_proc.terminate()
                if dashboard:
                    dashboard.stop()
                acq.stop()
                hw.close()
            except Exception as e:
                logger.debug(f"Cleanup error: {e}")
        
        loop.call_soon_threadsafe(_cleanup)

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)

    # --- Run ---
    # Show all ways clients can connect
    hostname = socket.gethostname()
    try:
        local_ip = socket.gethostbyname(hostname)
    except socket.gaierror:
        local_ip = "127.0.0.1"

    _print_startup_panel(console, args, device_label, num_ch, local_ip, hostname)

    # --- Show access code ---
    if not args.no_dashboard and auth:
        auth.print_code()

    async def _run_all():
        tasks = [asyncio.create_task(server.run())]
        if recorder:
            nonlocal recorder_task
            recorder_task = asyncio.create_task(recorder.run())
            tasks.append(recorder_task)
        if monitor:
            nonlocal monitor_task
            monitor_task = asyncio.create_task(monitor.run())
            tasks.append(monitor_task)
        await asyncio.gather(*tasks)

    try:
        loop.run_until_complete(_run_all())
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    except Exception as e:
        logger.error(f"Error during main loop: {e}", exc_info=True)
    finally:
        # Final cleanup
        try:
            if studio_proc and studio_proc.poll() is None:
                studio_proc.terminate()
                try:
                    studio_proc.wait(timeout=2)
                except Exception:
                    studio_proc.kill()
            if dashboard:
                dashboard.stop()
            acq.stop()
            hw.close()
        except Exception as e:
            logger.debug(f"Final cleanup error: {e}")
        loop.close()


if __name__ == "__main__":
    main()
