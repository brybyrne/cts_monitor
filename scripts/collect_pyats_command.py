#!/usr/bin/env python3
"""Connect to a Cisco switch, parse command output via PyATS/Genie, and save JSON."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib import parse, request
from urllib.error import HTTPError, URLError

from genie.testbed import load
import yaml


MODEL_COMMANDS = {
    "9300": "show platform hardware fed switch active fwd-asic resource tcam utilization",
    "9400": "show platform hardware fed active fwd-asic resource tcam utilization",
}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Attach to one or more Cisco switches, run a command, parse with "
            "PyATS/Genie, and write structured output to a file."
        )
    )
    parser.add_argument("--command", help="Command to run and parse")
    parser.add_argument(
        "--output",
        help="Output JSON file path (optional when using --influx-write)",
    )
    parser.add_argument(
        "--no-output",
        action="store_true",
        help="Do not write local JSON output file",
    )
    parser.add_argument(
        "--inventory",
        help="Path to YAML inventory file for multi-switch mode",
    )

    parser.add_argument(
        "--testbed",
        help="Path to an existing PyATS testbed YAML file",
    )
    parser.add_argument(
        "--device",
        help="Device name from the testbed, or a label used with direct connection arguments",
    )

    parser.add_argument("--host", help="Switch hostname or IP for direct connection mode")
    parser.add_argument("--username", help="Username for direct connection mode")
    parser.add_argument("--password", help="Password for direct connection mode")
    parser.add_argument(
        "--os",
        default="iosxe",
        help="Cisco OS value for Genie parser selection (default: iosxe)",
    )
    parser.add_argument(
        "--protocol",
        default="ssh",
        help="Connection protocol for direct mode (default: ssh)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=22,
        help="Connection port for direct mode (default: 22)",
    )
    parser.add_argument(
        "--raw-fallback",
        action="store_true",
        help="If parser is unavailable, save raw command output instead of failing",
    )
    parser.add_argument(
        "--influx-write",
        action="store_true",
        help="Write parsed TCAM metrics to InfluxDB (TIG)",
    )
    parser.add_argument(
        "--influx-url",
        default=os.getenv("INFLUX_URL"),
        help="InfluxDB base URL, for example http://localhost:8086",
    )
    parser.add_argument(
        "--influx-org",
        default=os.getenv("INFLUX_ORG"),
        help="InfluxDB v2 org (required for v2 writes)",
    )
    parser.add_argument(
        "--influx-bucket",
        default=os.getenv("INFLUX_BUCKET"),
        help="InfluxDB v2 bucket (required for v2 writes)",
    )
    parser.add_argument(
        "--influx-token",
        default=os.getenv("INFLUX_TOKEN"),
        help="InfluxDB v2 token (required for v2 writes)",
    )
    parser.add_argument(
        "--influx-db",
        default=os.getenv("INFLUX_DB"),
        help="InfluxDB v1 database (required for v1 writes)",
    )
    parser.add_argument(
        "--influx-user",
        default=os.getenv("INFLUX_USER"),
        help="InfluxDB v1 username (optional)",
    )
    parser.add_argument(
        "--influx-password",
        default=os.getenv("INFLUX_PASSWORD"),
        help="InfluxDB v1 password (optional)",
    )
    parser.add_argument(
        "--influx-measurement",
        default="tcam_utilization",
        help="Measurement name for InfluxDB points (default: tcam_utilization)",
    )
    parser.add_argument(
        "--influx-precision",
        default="s",
        choices=["ns", "us", "ms", "s"],
        help="Timestamp precision for InfluxDB writes (default: s)",
    )

    return parser


def validate_args(args: argparse.Namespace) -> None:
    if args.no_output and args.output:
        raise ValueError("Use either --output or --no-output, not both")

    if not args.no_output and not args.output and not args.influx_write:
        raise ValueError("Provide --output, or use --no-output with --influx-write")

    if args.inventory:
        if args.testbed or args.device or args.host or args.username:
            raise ValueError(
                "--inventory cannot be combined with --testbed/--device/--host/--username"
            )
    elif args.testbed:
        if not args.device:
            raise ValueError("--device is required when --testbed is provided")
        if not args.command:
            raise ValueError("--command is required for --testbed mode")
    else:
        if not args.command:
            raise ValueError("--command is required unless --inventory is provided")

        needed = ["host", "username"]
        missing = [field for field in needed if not getattr(args, field)]
        if missing:
            joined = ", ".join(f"--{item}" for item in missing)
            raise ValueError(
                f"Direct connection mode requires {joined} (or use --testbed and --device)"
            )

    if args.influx_write:
        if not args.influx_url:
            raise ValueError("--influx-write requires --influx-url (or INFLUX_URL)")

        using_v2 = bool(args.influx_org or args.influx_bucket or args.influx_token)
        if using_v2:
            missing_v2 = [
                flag
                for flag, value in [
                    ("--influx-org", args.influx_org),
                    ("--influx-bucket", args.influx_bucket),
                    ("--influx-token", args.influx_token),
                ]
                if not value
            ]
            if missing_v2:
                raise ValueError(
                    "InfluxDB v2 write is missing: " + ", ".join(missing_v2)
                )
        else:
            if not args.influx_db:
                raise ValueError(
                    "InfluxDB v1 write requires --influx-db when v2 parameters are not set"
                )


def build_inline_testbed(args: argparse.Namespace) -> dict[str, Any]:
    device_name = args.device or args.host
    return {
        "testbed": {"name": "inline_testbed"},
        "devices": {
            device_name: {
                "os": args.os,
                "type": "switch",
                "credentials": {
                    "default": {
                        "username": args.username,
                        "password": args.password,
                    }
                },
                "connections": {
                    "cli": {
                        "protocol": args.protocol,
                        "ip": args.host,
                        "port": args.port,
                    }
                },
            }
        },
    }


def load_testbed(args: argparse.Namespace):
    if args.testbed:
        return load(args.testbed)
    return load(build_inline_testbed(args))


def ensure_parent_dir(path: Path) -> None:
    if path.parent and not path.parent.exists():
        path.parent.mkdir(parents=True, exist_ok=True)


def filter_tcam_tables(parsed_data: dict[str, Any]) -> dict[str, Any]:
    """Keep only CTS Cell Matrix, Security ACL, and IP Route Table (EM/TCAM) from parsed data."""
    wanted = {"Security ACL"}
    out: dict[str, Any] = {"asic": {}}

    for asic_id, asic_data in parsed_data.get("asic", {}).items():
        tables = asic_data.get("table", {})
        filtered_tables: dict[str, Any] = {}
        for table_name, table_value in tables.items():
            if (
                table_name.startswith("CTS Cell Matrix")
                or table_name in wanted
                or table_name.startswith("IP Route Table")
            ):
                filtered_tables[table_name] = table_value

        if filtered_tables:
            out["asic"][asic_id] = {"table": filtered_tables}

    return out


def parse_numeric(value: Any) -> int | float | None:
    if isinstance(value, (int, float)):
        return value
    if not isinstance(value, str):
        return None

    text = value.strip()
    if not text:
        return None

    if text.endswith("%"):
        try:
            return float(text[:-1])
        except ValueError:
            return None

    try:
        return int(text)
    except ValueError:
        pass

    try:
        return float(text)
    except ValueError:
        return None


def escape_key(text: str) -> str:
    return text.replace("\\", "\\\\").replace(" ", "\\ ").replace(",", "\\,").replace(
        "=", "\\="
    )


def format_field_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return f"{value}i"
    if isinstance(value, float):
        return f"{value}"
    text = str(value).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{text}"'


def to_epoch_precision(iso_ts: str, precision: str) -> int:
    dt = datetime.fromisoformat(iso_ts)
    epoch_ns = int(dt.timestamp() * 1_000_000_000)
    if precision == "ns":
        return epoch_ns
    if precision == "us":
        return epoch_ns // 1_000
    if precision == "ms":
        return epoch_ns // 1_000_000
    return epoch_ns // 1_000_000_000


def payload_results(payload: dict[str, Any]) -> list[dict[str, Any]]:
    if isinstance(payload.get("results"), list):
        return payload["results"]
    return [payload]


def build_influx_lines(
    payload: dict[str, Any], measurement: str, precision: str
) -> list[str]:
    lines: list[str] = []
    for result in payload_results(payload):
        if not result.get("parsed"):
            continue
        data = result.get("data")
        if not isinstance(data, dict):
            continue

        asic_block = data.get("asic", {})
        if not isinstance(asic_block, dict):
            continue

        point_ts = to_epoch_precision(
            result.get("timestamp_utc", datetime.now(timezone.utc).isoformat()),
            precision,
        )
        device = str(result.get("device", "unknown"))
        host = str(result.get("host", "unknown"))

        for asic, asic_data in asic_block.items():
            tables = asic_data.get("table", {}) if isinstance(asic_data, dict) else {}
            if not isinstance(tables, dict):
                continue

            for table_name, table_data in tables.items():
                subtype_block = (
                    table_data.get("subtype", {}) if isinstance(table_data, dict) else {}
                )
                if not isinstance(subtype_block, dict):
                    continue

                for subtype, subtype_data in subtype_block.items():
                    dir_block = (
                        subtype_data.get("dir", {})
                        if isinstance(subtype_data, dict)
                        else {}
                    )
                    if not isinstance(dir_block, dict):
                        continue

                    for direction, counters in dir_block.items():
                        if not isinstance(counters, dict):
                            continue
                        fields: dict[str, Any] = {}
                        for field_name in [
                            "max",
                            "used",
                            "used_percent",
                            "v4",
                            "v6",
                            "mpls",
                            "other",
                        ]:
                            numeric = parse_numeric(counters.get(field_name))
                            if numeric is not None:
                                fields[field_name] = numeric

                        if not fields:
                            continue

                        tag_parts = [
                            f"device={escape_key(device)}",
                            f"host={escape_key(host)}",
                            f"asic={escape_key(str(asic))}",
                            f"table={escape_key(str(table_name))}",
                            f"subtype={escape_key(str(subtype))}",
                            f"direction={escape_key(str(direction))}",
                        ]
                        field_parts = [
                            f"{escape_key(str(key))}={format_field_value(value)}"
                            for key, value in fields.items()
                        ]
                        measurement_name = escape_key(measurement)
                        lines.append(
                            f"{measurement_name},{','.join(tag_parts)} "
                            f"{','.join(field_parts)} {point_ts}"
                        )

    return lines


def write_to_influx(lines: list[str], args: argparse.Namespace) -> int:
    if not lines:
        return 0

    base_url = args.influx_url.rstrip("/")
    using_v2 = bool(args.influx_org and args.influx_bucket and args.influx_token)
    headers = {"Content-Type": "text/plain; charset=utf-8"}
    if using_v2:
        query = parse.urlencode(
            {
                "org": args.influx_org,
                "bucket": args.influx_bucket,
                "precision": args.influx_precision,
            }
        )
        write_url = f"{base_url}/api/v2/write?{query}"
        headers["Authorization"] = f"Token {args.influx_token}"
    else:
        params = {"db": args.influx_db, "precision": args.influx_precision}
        if args.influx_user:
            params["u"] = args.influx_user
        if args.influx_password:
            params["p"] = args.influx_password
        query = parse.urlencode(params)
        write_url = f"{base_url}/write?{query}"

    body = "\n".join(lines).encode("utf-8")
    req = request.Request(write_url, data=body, method="POST", headers=headers)
    try:
        with request.urlopen(req, timeout=15) as resp:
            if resp.status >= 300:
                raise RuntimeError(
                    f"InfluxDB write failed with status {resp.status}"
                )
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"InfluxDB write failed: HTTP {exc.code} {detail}") from exc
    except URLError as exc:
        raise RuntimeError(f"InfluxDB write failed: {exc.reason}") from exc

    return len(lines)


def parse_inventory(path: str) -> dict[str, Any]:
    with Path(path).open("r", encoding="utf-8") as file_obj:
        data = yaml.safe_load(file_obj) or {}

    if not isinstance(data, dict):
        raise ValueError("Inventory YAML root must be a mapping")

    switches = data.get("switches")
    if not isinstance(switches, list) or not switches:
        raise ValueError("Inventory YAML must contain a non-empty 'switches' list")

    for idx, switch in enumerate(switches, start=1):
        if not isinstance(switch, dict):
            raise ValueError(f"Inventory switch item {idx} must be a mapping")
        for required in ["host", "username"]:
            if not switch.get(required):
                raise ValueError(f"Inventory switch item {idx} missing '{required}'")

        switch.setdefault("name", switch["host"])
        switch.setdefault("model", "9300")
        switch.setdefault("os", "iosxe")
        switch.setdefault("protocol", "ssh")
        switch.setdefault("port", 22)

        model = str(switch["model"])
        if model not in MODEL_COMMANDS:
            raise ValueError(
                f"Inventory switch item {idx} has unsupported model '{model}'. "
                "Supported models: 9300, 9400"
            )

    data["switches"] = switches
    return data


def collect_for_device(
    *,
    device_name: str,
    host: str,
    username: str,
    password: str,
    command: str,
    raw_fallback: bool,
    os_name: str = "iosxe",
    protocol: str = "ssh",
    port: int = 22,
) -> dict[str, Any]:
    inline_cfg = {
        "testbed": {"name": "inline_testbed"},
        "devices": {
            device_name: {
                "os": os_name,
                "type": "switch",
                "credentials": {
                    "default": {
                        "username": username,
                        "password": password,
                    }
                },
                "connections": {
                    "cli": {
                        "protocol": protocol,
                        "ip": host,
                        "port": port,
                    }
                },
            }
        },
    }
    testbed = load(inline_cfg)
    device = testbed.devices[device_name]

    payload: dict[str, Any] = {
        "device": device_name,
        "host": host,
        "command": command,
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "parsed": True,
        "data": None,
    }

    try:
        device.connect(log_stdout=False, learn_hostname=True)
        try:
            parsed_data = device.parse(command)
            payload["data"] = filter_tcam_tables(parsed_data)
        except Exception as parse_err:
            if not raw_fallback:
                raise RuntimeError(
                    f"Parser failed for command '{command}'. "
                    "Use --raw-fallback to store raw output."
                ) from parse_err

            payload["parsed"] = False
            payload["parse_error"] = str(parse_err)
            payload["data"] = {"raw_output": device.execute(command)}
    finally:
        try:
            if getattr(device, "connected", False):
                device.disconnect()
        except Exception:
            pass

    return payload


def command_for_switch(switch: dict[str, Any], default_command: str | None) -> str:
    """Return per-device command based on model, unless explicitly overridden."""
    if switch.get("command"):
        return str(switch["command"])

    model = str(switch.get("model", "9300"))
    if model in MODEL_COMMANDS:
        return MODEL_COMMANDS[model]

    if default_command:
        return default_command

    raise ValueError(
        "Unable to determine command for switch. Set switch.model, switch.command, "
        "or provide a top-level command."
    )


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()

    try:
        validate_args(args)
    except ValueError as exc:
        parser.error(str(exc))

    if not args.password and not args.testbed and not args.inventory:
        args.password = getpass.getpass("Device password: ")

    output_path: Path | None = None
    if args.output and not args.no_output:
        output_path = Path(args.output)
        ensure_parent_dir(output_path)

    payload: dict[str, Any]
    failures = 0
    if args.inventory:
        try:
            inventory = parse_inventory(args.inventory)
            inventory_command = inventory.get("command")
            default_command = args.command or inventory_command

            run_timestamp = datetime.now(timezone.utc).isoformat()
            results: list[dict[str, Any]] = []
            for switch in inventory["switches"]:
                password = switch.get("password")
                if not password:
                    password = getpass.getpass(
                        f"Password for {switch['username']}@{switch['host']}: "
                    )

                switch_command = command_for_switch(switch, default_command)

                try:
                    result = collect_for_device(
                        device_name=switch["name"],
                        host=switch["host"],
                        username=switch["username"],
                        password=password,
                        command=switch_command,
                        raw_fallback=args.raw_fallback,
                        os_name=switch["os"],
                        protocol=switch["protocol"],
                        port=int(switch["port"]),
                    )
                    result["status"] = "ok"
                    print(f"Collected: {switch['name']} ({switch['host']})")
                except Exception as exc:
                    failures += 1
                    result = {
                        "device": switch["name"],
                        "host": switch["host"],
                        "command": switch_command,
                        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                        "status": "error",
                        "error": str(exc),
                    }
                    print(
                        f"ERROR collecting {switch['name']} ({switch['host']}): {exc}",
                        file=sys.stderr,
                    )
                results.append(result)

            payload = {
                "command": default_command,
                "timestamp_utc": run_timestamp,
                "result_count": len(results),
                "failure_count": failures,
                "results": results,
            }
        except Exception as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
    else:
        try:
            if args.testbed:
                testbed = load_testbed(args)
                device_name = args.device
                testbed_device = testbed.devices[device_name]
                host = (
                    getattr(getattr(testbed_device, "connections", None), "cli", None)
                    and testbed_device.connections.cli.get("ip")
                ) or args.host or device_name
                username = testbed_device.credentials.default.username
                password = testbed_device.credentials.default.password
                os_name = testbed_device.os or args.os
                protocol = testbed_device.connections.cli.get("protocol", args.protocol)
                port = int(testbed_device.connections.cli.get("port", args.port))
            else:
                device_name = args.device or args.host
                host = args.host
                username = args.username
                password = args.password
                os_name = args.os
                protocol = args.protocol
                port = args.port

            payload = collect_for_device(
                device_name=device_name,
                host=host,
                username=username,
                password=password,
                command=args.command,
                raw_fallback=args.raw_fallback,
                os_name=os_name,
                protocol=protocol,
                port=port,
            )
        except Exception as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1

    if output_path:
        with output_path.open("w", encoding="utf-8") as file_obj:
            json.dump(payload, file_obj, indent=2, sort_keys=True)

    if args.influx_write:
        lines = build_influx_lines(payload, args.influx_measurement, args.influx_precision)
        try:
            written = write_to_influx(lines, args)
            print(f"Wrote {written} points to InfluxDB")
        except Exception as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1

    if output_path:
        print(f"Saved structured output to: {output_path}")
    return 1 if failures > 0 else 0


if __name__ == "__main__":
    raise SystemExit(main())
